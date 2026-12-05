"""
tests/test_phase4_alpha_v3_and_cpcv.py
Hermetic tests for Phase 4 Unified alpha_v3 ML Pipeline:
  - Purged-embargoed CPCV splitter & unbiased block-averaged HAC-DSR
  - Exact TreeSHAP & Linear SHAP additivity (|base + sum(phi) - y_hat| < 1e-5)
  - Causal FracDiff zero-lookahead & NaN preservation
  - Migration 0021 one CHAMPION per target_horizon_days uniqueness
"""
from __future__ import annotations

import sqlite3
import numpy as np
import pandas as pd
import pytest
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.linear_model import Ridge

from src.ml.explainability.treeshap import compute_treeshap_attributions
from src.ml.features.alpha_v3_multimodal import causal_fracdiff_series
from src.ml.validation.purged_cpcv import (
    compute_newey_west_hac_dsr,
    purged_embargoed_cpcv_splits,
)
from src.storage.database import DatabaseManager


def test_purged_embargoed_cpcv_enforces_purge_and_embargo():
    dates = pd.bdate_range("2024-01-01", periods=180).strftime("%Y-%m-%d").tolist()
    splits = list(
        purged_embargoed_cpcv_splits(dates, n_groups=6, n_test_groups=2, horizon_days=20, embargo_sessions=5)
    )
    assert len(splits) == 15  # C(6, 2)
    for _, train_mask, test_mask, _ in splits:
        assert not np.any(train_mask & test_mask)
        test_idx = np.where(test_mask)[0]
        train_idx = np.where(train_mask)[0]
        # No train index within [t - 20, t + 5] of any test index
        for ti in train_idx:
            assert np.all((ti < test_idx - 20) | (ti > test_idx + 5))


def test_newey_west_hac_dsr_block_averaged():
    rng = np.random.default_rng(42)
    dates = pd.bdate_range("2024-01-01", periods=200).strftime("%Y-%m-%d").tolist()
    paths = [pd.Series(rng.normal(0.0015, 0.01, size=200), index=dates) for _ in range(5)]
    res = compute_newey_west_hac_dsr(paths, trial_sharpes=[0.5, 1.0, 1.5, 2.0], n_trials_cumulative=10)
    assert res["t_effective"] == 200.0  # Distinct calendar dates, NOT 5 * 200 = 1000!
    assert 0.0 <= res["dsr"] <= 1.0
    assert res["hac_acf_multiplier"] >= 1.0


def test_treeshap_strict_additivity_histgb_and_ridge():
    rng = np.random.default_rng(123)
    X = rng.normal(size=(120, 5))
    X[0:10, 2] = np.nan
    y = 0.02 * X[:, 0] - 0.015 * X[:, 1] + 0.01 * np.nan_to_num(X[:, 2]) + rng.normal(0, 0.005, size=120)
    fnames = [f"f{i}" for i in range(5)]

    hgb = HistGradientBoostingRegressor(max_iter=15, max_depth=3, min_samples_leaf=5, random_state=42)
    hgb.fit(X, y)
    res_hgb = compute_treeshap_attributions(hgb, X[0], fnames, X_background=X[:30], top_k=3)
    assert res_hgb["additivity_error"] < 1e-5
    assert len(res_hgb["top_drivers"]) == 3

    X_clean = np.nan_to_num(X, nan=0.0)
    ridge = Ridge(alpha=1.0).fit(X_clean, y)
    res_ridge = compute_treeshap_attributions(ridge, X_clean[0], fnames, X_background=X_clean[:30], top_k=5)
    assert res_ridge["additivity_error"] < 1e-5


def test_causal_fracdiff_zero_lookahead_no_bfill():
    rng = np.random.default_rng(9)
    arr1 = np.cumsum(rng.normal(0.1, 1.0, size=60)) + 100.0
    arr2 = arr1.copy()
    arr2[45:] += 500.0  # Massive future shock at t=45

    fd1 = causal_fracdiff_series(arr1, d=0.5, max_window=20)
    fd2 = causal_fracdiff_series(arr2, d=0.5, max_window=20)
    # Leading burn-in must be NaN (not bfill)
    assert np.isnan(fd1[0])
    # All values before t=45 must be bit-for-bit identical despite future shock
    np.testing.assert_allclose(fd1[19:45], fd2[19:45], rtol=0.0, atol=1e-12)


def test_migration_0021_one_champion_per_horizon(tmp_path):
    db_file = tmp_path / "test_mig21.db"
    db = DatabaseManager(str(db_file))
    with db.get_connection() as conn:
        conn.execute(
            """
            INSERT INTO model_registry (
                model_id, model_name, model_version, task_type, status,
                artifact_path, artifact_hash, train_start, train_end,
                metrics_json, created_at, target_horizon_days
            ) VALUES ('m1', 'A', 'v3', 'REG', 'CHAMPION', 'models/a.joblib', 'h1', '2020-01-01', '2026-01-01', '{}', '2026-01-01', 20)
            """
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO model_registry (
                    model_id, model_name, model_version, task_type, status,
                    artifact_path, artifact_hash, train_start, train_end,
                    metrics_json, created_at, target_horizon_days
                ) VALUES ('m2', 'B', 'v3', 'REG', 'CHAMPION', 'models/b.joblib', 'h2', '2020-01-01', '2026-01-01', '{}', '2026-01-02', 20)
                """
            )
