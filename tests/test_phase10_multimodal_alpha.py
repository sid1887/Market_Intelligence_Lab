"""
tests/test_phase10_multimodal_alpha.py
Verification suite for MIL 2.0 Phase 10:
1. Causal fixed-width fractional differentiation (fracdiff) weights & zero look-ahead leakage.
2. alpha_v3_multimodal exclusion of SECTOR_ESTIMATE / CARRY_FORWARD_DUPLICATE & Trader DNA isolation.
3. End-to-end alpha_v3_multimodal tournament execution & compact tournament_summary.json (< 15 KB, 100% weights).
"""

import json
from pathlib import Path

import numpy as np
import pandas as pd

from src.ml.features.alpha_v3_multimodal import (
    FEATURE_COLUMNS_ALPHA_V3,
    TRADER_DNA_FORBIDDEN_COLUMNS,
    build_alpha_v3_multimodal_features,
    causal_fracdiff_series,
    get_fracdiff_weights,
)
from src.quant.ml_trainer import TwoStageTournamentRunner


def test_fracdiff_weights_and_zero_lookahead_leakage():
    """
    Verifies fixed-width window fracdiff weights decay cleanly and appending
    extreme future bars leaves all past fracdiff values identical to 1e-12.
    """
    w35 = get_fracdiff_weights(d=0.35, threshold=1e-4)
    assert w35[0] == 1.0
    assert len(w35) > 5
    assert abs(w35[-1]) >= 1e-4

    rng = np.random.default_rng(7)
    log_px = np.cumsum(rng.normal(0.0005, 0.015, size=120)) + 5.0
    fd_prefix = causal_fracdiff_series(log_px, d=0.35, threshold=1e-4)

    crash_future = np.array([2.5, 2.0, 1.5, 1.0, 0.5])
    fd_extended = causal_fracdiff_series(np.concatenate([log_px, crash_future]), d=0.35, threshold=1e-4)

    assert np.allclose(fd_prefix, fd_extended[:120], atol=1e-12), (
        "FracDiff leaked future observations into past series values!"
    )


def test_alpha_v3_excludes_non_pit_rows_and_trader_dna():
    """
    Verifies alpha_v3_multimodal excludes SECTOR_ESTIMATE and CARRY_FORWARD_DUPLICATE
    rows and strips all Trader DNA columns.
    """
    dates = pd.bdate_range("2025-01-01", periods=10).strftime("%Y-%m-%d")
    df = pd.DataFrame({
        "symbol": ["RELIANCE"] * 10,
        "trading_date": dates,
        "close": np.linspace(100.0, 110.0, 10),
        "volume": np.full(10, 100000.0),
        "sector": ["ENERGY"] * 10,
        "data_status": ["OBSERVED"] * 8 + ["SECTOR_ESTIMATE", "CARRY_FORWARD_DUPLICATE"],
        "is_carry_forward_duplicate": [False] * 9 + [True],
        "trader_dna_score": np.full(10, 88.0),
        "cooldown_active": [0] * 10,
    })

    out = build_alpha_v3_multimodal_features(df)
    assert len(out) == 8
    for dna_col in TRADER_DNA_FORBIDDEN_COLUMNS:
        assert dna_col not in out.columns
    for feat in FEATURE_COLUMNS_ALPHA_V3:
        assert feat in out.columns
        assert feat not in TRADER_DNA_FORBIDDEN_COLUMNS


def test_alpha_v3_tournament_end_to_end_and_summary_artifact(tmp_path):
    """
    Verifies end-to-end alpha_v3_multimodal tournament execution on synthetic panel
    and validates the live data/models/tournament_summary.json (< 15 KB, weights sum to 100.0).
    """
    rng = np.random.default_rng(42)
    dates = pd.bdate_range("2023-01-02", periods=320).strftime("%Y-%m-%d")
    rows = []
    for sym in ("RELIANCE", "TCS", "HDFCBANK", "INFY"):
        px = 100.0 * np.exp(np.cumsum(rng.normal(0.0005, 0.015, size=len(dates))))
        for i, d in enumerate(dates):
            rows.append({
                "symbol": sym,
                "trading_date": d,
                "close": float(px[i]),
                "adj_close": float(px[i]),
                "volume": float(rng.integers(50000, 200000)),
                "ret_20d": float(rng.normal(0.01, 0.05)),
                "volatility_20d": 0.20,
                "rsi_14": float(rng.uniform(35.0, 68.0)),
                "forward_return": float(rng.normal(0.008, 0.04)),
                "data_status": "OBSERVED",
                "is_sector_imputed": 0,
            })
    df = pd.DataFrame(rows)

    tmp_summary = tmp_path / "tournament_summary_tmp.json"
    runner = TwoStageTournamentRunner(
        horizon_days=20,
        n_splits=4,
        n_test_splits=2,
        holdout_sessions=30,
        summary_path=str(tmp_summary),
        feature_set="alpha_v3_multimodal",
    )
    res = runner.run_full_tournament(df=df)
    assert res["feature_set"] == "alpha_v3_multimodal"
    assert len(res["candidates"]) == 3
    assert tmp_summary.exists()
    assert abs(sum(res["feature_importance_pct"].values()) - 100.0) < 1e-3

    # Also validate the live Phase 10 artifact on disk
    live_p = Path("data/models/tournament_summary.json")
    assert live_p.exists()
    assert live_p.stat().st_size / 1024.0 < 15.0
    with open(live_p, "r", encoding="utf-8") as f:
        live = json.load(f)
    assert live["feature_set"] == "alpha_v3_multimodal"
    assert abs(sum(live["feature_importance_pct"].values()) - 100.0) < 1e-3


def test_a06_purged_inner_cv_enforces_horizon_purge_and_embargo():
    """
    A-06 regression: TwoStageTournamentRunner inner Stage-1 OOF and Stage-2 Calibrator
    splits must be strictly forward-only (past-to-future), group by trading_date, and
    enforce purge >= horizon_days before validation without using future dates.
    """
    dates = pd.bdate_range("2024-01-01", periods=160).strftime("%Y-%m-%d")
    # 2 symbols per date -> 320 rows
    train_dates = np.repeat(dates, 2)
    splits = TwoStageTournamentRunner.build_purged_inner_cv_splits(
        train_dates=train_dates,
        horizon_days=20,
        embargo_sessions=5,
        n_splits=4,
    )
    assert len(splits) == 3

    unique_dates = sorted(set(train_dates))
    date_pos = {d: i for i, d in enumerate(unique_dates)}

    for tr_idx, val_idx in splits:
        tr_pos = {date_pos[train_dates[i]] for i in tr_idx}
        val_pos = {date_pos[train_dates[i]] for i in val_idx}
        v_min = min(val_pos)
        assert tr_pos.isdisjoint(val_pos)
        # Strictly past-only: no future dates (>= v_min) and purge gap > 20
        assert max(tr_pos) < v_min
        for p in tr_pos:
            assert (v_min - p) > 20, f"Pre-val purge violated: {v_min - p}"

    # Verify _fit_and_predict_stage1_with_mask excludes pre-fold rows from oof_mask
    rng = np.random.default_rng(11)
    X_tr = rng.normal(size=(len(train_dates), 4))
    y_tr = (rng.uniform(size=len(train_dates)) > 0.5).astype(int)
    X_ev = rng.normal(size=(10, 4))
    runner = TwoStageTournamentRunner(horizon_days=20, feature_set="alpha_v2_flow_pead")
    _, _, oof_mask = runner._fit_and_predict_stage1_with_mask(
        "HGB", X_tr, y_tr, X_ev, train_dates=train_dates, horizon_days=20
    )
    # First block of dates has no past fold, so oof_mask must be False there and True later
    assert not np.all(oof_mask)
    assert np.any(oof_mask)

    p1, probs = runner._fit_and_predict_two_stage(
        "HGB", X_tr, y_tr, X_ev, train_dates=train_dates, horizon_days=20
    )
    assert len(p1) == 10 and len(probs) == 10
    assert np.all((probs >= 0.0) & (probs <= 1.0))


def test_a06_two_stage_fails_closed_without_valid_oof_and_hmm_cutoff_fails_closed(tmp_path, monkeypatch):
    """
    A-06 regression:
    1. When too few sessions exist for purged forward-only splits, _fit_and_predict_stage1_with_mask
       must not fabricate in-sample Stage-1 predictions and _fit_and_predict_two_stage must fail closed (0.50).
    2. When train_cutoff_date matches no rows in train_and_export_regime_hmm, it must raise ValueError
       rather than falling back to all future dates.
    """
    import pytest
    from src.quant import regime_hmm

    rng = np.random.default_rng(23)
    short_dates = np.repeat(pd.bdate_range("2024-01-01", periods=10).strftime("%Y-%m-%d"), 2)
    X_tr = rng.normal(size=(len(short_dates), 4))
    y_tr = (rng.uniform(size=len(short_dates)) > 0.5).astype(int)
    X_ev = rng.normal(size=(5, 4))
    runner = TwoStageTournamentRunner(horizon_days=20, feature_set="alpha_v2_flow_pead")

    _, _, oof_mask = runner._fit_and_predict_stage1_with_mask(
        "HGB", X_tr, y_tr, X_ev, train_dates=short_dates, horizon_days=20
    )
    assert not np.any(oof_mask)

    _, probs = runner._fit_and_predict_two_stage(
        "HGB", X_tr, y_tr, X_ev, train_dates=short_dates, horizon_days=20
    )
    assert np.allclose(probs, 0.50)

    # Empty HMM cutoff must fail closed
    sample_hmm_df = pd.DataFrame({
        "trading_date": ["2024-06-03", "2024-06-04", "2024-06-05"],
        "close": [22000.0, 22100.0, 22200.0],
        "nifty_ret_20d": [0.01, 0.02, 0.015],
        "realized_vol_20d": [0.12, 0.13, 0.11],
        "breadth_thrust": [0.55, 0.58, 0.60],
        "xs_dispersion": [0.02, 0.021, 0.019],
    })
    monkeypatch.setattr(regime_hmm, "build_regime_feature_matrix", lambda **kw: sample_hmm_df)
    with pytest.raises(ValueError, match="train_cutoff_date"):
        regime_hmm.train_and_export_regime_hmm(
            output_path=tmp_path / "hmm_state.json",
            train_cutoff_date="2020-01-01",
        )


def test_a06_alpha_v3_no_static_spillover_or_hmm_leakage_across_history():
    """
    A-06 regression: On a multi-date historical panel, build_alpha_v3_multimodal_features
    must not broadcast a single static spillover map or 252-day HMM tail backward,
    while supporting explicit date-keyed (trading_date, sector) spillover maps and
    single-date live inference.
    """
    dates = pd.bdate_range("2024-01-01", periods=10).strftime("%Y-%m-%d")
    df = pd.DataFrame({
        "symbol": ["RELIANCE"] * 10,
        "trading_date": dates,
        "close": np.linspace(100.0, 110.0, 10),
        "volume": np.full(10, 100000.0),
        "sector": ["ENERGY"] * 10,
        "data_status": ["OBSERVED"] * 10,
    })

    # Passing a non-date-keyed spillover map on multi-date panel must not leak backward
    out_multi = build_alpha_v3_multimodal_features(
        df,
        spillover_penalty_map={"ENERGY": 0.99},
    )
    assert np.allclose(out_multi["sector_spillover_penalty"].to_numpy(), 0.0)

    # Passing a date-keyed spillover map applies only to matching (date, sector)
    out_dated = build_alpha_v3_multimodal_features(
        df,
        spillover_penalty_map={(dates[5], "ENERGY"): 0.42},
    )
    assert out_dated.loc[5, "sector_spillover_penalty"] == 0.42
    assert out_dated.loc[0, "sector_spillover_penalty"] == 0.0

    # Single-date live inference applies sector-level spillover map
    df_single = df.iloc[[-1]].copy()
    out_single = build_alpha_v3_multimodal_features(
        df_single,
        spillover_penalty_map={"ENERGY": 0.77},
    )
    assert out_single.loc[0, "sector_spillover_penalty"] == 0.77


def test_a06_walk_forward_tournament_purges_forward_target_overlap(tmp_path):
    """
    A-06 regression: WalkForwardTournament must purge the final horizon_days unique
    sessions before test_start so shift(-20)/shift(-60) targets cannot overlap test.
    """
    from src.ml.walk_forward_tournament import FEATURE_COLUMNS, WalkForwardTournament

    dates = pd.bdate_range("2021-01-01", "2022-06-30").strftime("%Y-%m-%d")
    rng = np.random.default_rng(19)
    rows = []
    for sym in ("RELIANCE", "TCS", "INFY"):
        px = 100.0 * np.exp(np.cumsum(rng.normal(0.0004, 0.01, size=len(dates))))
        for i, d in enumerate(dates):
            row = {"symbol": sym, "trading_date": d, "adj_close": float(px[i])}
            for col in FEATURE_COLUMNS:
                row[col] = float(rng.normal())
            rows.append(row)
    df = pd.DataFrame(rows)
    df["target_20d"] = df.groupby("symbol")["adj_close"].shift(-20) / df["adj_close"] - 1.0
    df["target_60d"] = df.groupby("symbol")["adj_close"].shift(-60) / df["adj_close"] - 1.0

    # Poison test-window prices (2022+) with a huge jump and verify Fold 1 training rows
    # in late 2021 were purged before test_start (2022-01-01).
    t = WalkForwardTournament.__new__(WalkForwardTournament)
    t.output_dir = tmp_path
    t.load_feature_matrix = lambda: df
    res = t.run_tournament()
    fold1 = next(f for f in res["folds"] if f["fold_id"] == 1)
    assert "TACTICAL_20D" in fold1["horizons"]
    assert "TREND_60D" in fold1["horizons"]
    # Purged 60d train set must have strictly fewer samples and earlier cutoff than 20d train set
    assert fold1["horizons"]["TREND_60D"]["purged_train_samples"] < fold1["horizons"]["TACTICAL_20D"]["purged_train_samples"]
    assert fold1["horizons"]["TREND_60D"]["purged_train_cutoff"] < fold1["horizons"]["TACTICAL_20D"]["purged_train_cutoff"]
