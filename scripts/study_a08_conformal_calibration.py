"""
Reproducible A-08 chronological held-out conformal calibration study.

Reads the warehouse read-only, fits the HMM and conformal quantiles strictly on
the chronological calibration prefix (first ~70% of sessions), purges 20 sessions
(max horizon), and evaluates untouched held-out empirical 80%/95% coverage and
interval width by (regime x horizon) and (volatility bucket x horizon).
Never tunes thresholds on the held-out segment.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, Dict, List

import numpy as np
import pandas as pd

from src.data.corporate_actions import CorporateActionsManager
from src.data.price_policy import sql_verified_research_filter
from src.quant.conformal_cones import (
    COVERAGE_DRIFT_THRESHOLD,
    EPSILON_SIGMA,
    HORIZONS,
    calibrate_regime_conformal_cell,
)
from src.quant.regime_hmm import (
    GaussianRegimeHMM,
    REGIME_NAMES,
    build_regime_feature_matrix,
)
from src.storage.database import DatabaseManager


def run_heldout_conformal_study(
    db_path: str = "data/market_lab.db",
    cal_fraction: float = 0.70,
    purge_sessions: int = 20,
    decay_lambda: float = 0.996,
) -> Dict[str, Any]:
    tr_filter = sql_verified_research_filter(eligibility_col="is_eligible_for_training")
    db = DatabaseManager(db_path)
    with db.get_readonly_connection() as conn:
        panel = pd.read_sql_query(
            f"""
            SELECT symbol, trading_date, open, high, low, close,
                   COALESCE(NULLIF(adj_close, 0), close) AS db_adj_close, volume
            FROM ohlcv_daily
            WHERE {tr_filter}
            ORDER BY symbol, trading_date ASC
            """,
            conn,
        )

    if panel.empty:
        raise RuntimeError("No research-eligible OHLCV rows available for study.")

    panel["trading_date"] = panel["trading_date"].astype(str)
    panel_dates = set(panel["trading_date"].unique().tolist())

    feat_df = build_regime_feature_matrix(db_path=db_path, milz_path="/tmp/nonexistent_study.milz")
    feat_df["trading_date"] = feat_df["trading_date"].astype(str)
    feat_df = feat_df[feat_df["trading_date"].isin(panel_dates)].sort_values("trading_date").reset_index(drop=True)

    all_dates = feat_df["trading_date"].tolist()
    n_dates = len(all_dates)
    if n_dates < 80:
        raise RuntimeError(f"Insufficient overlapping sessions for chronological split study: {n_dates}")

    cal_end_idx = int(n_dates * cal_fraction)
    eval_start_idx = min(n_dates - 1, cal_end_idx + purge_sessions)
    cal_end_date = all_dates[cal_end_idx - 1]
    eval_start_date = all_dates[eval_start_idx]

    feat_cols = ["nifty_ret_20d", "realized_vol_20d", "breadth_thrust", "xs_dispersion"]
    raw_X_all = feat_df[feat_cols].to_numpy(dtype=np.float64)
    raw_X_cal = raw_X_all[:cal_end_idx]

    hmm = GaussianRegimeHMM(n_states=3, max_iter=35, random_state=42).fit(raw_X_cal)
    probs_all = hmm.forward_filter(raw_X_all)
    feat_df["regime"] = [REGIME_NAMES[i] for i in np.argmax(probs_all, axis=1)]
    date_regime_map = dict(zip(feat_df["trading_date"], feat_df["regime"]))

    panel = CorporateActionsManager(db).apply_adjustments_to_ohlcv(panel, include_dividends=True)
    panel = panel.sort_values(["symbol", "trading_date"]).reset_index(drop=True)
    fallback_close = panel["db_adj_close"].where(
        panel["db_adj_close"].notna() & (panel["db_adj_close"] > 0), panel["close"]
    )
    has_ca_mult = panel["adj_multiplier"].notna() & (np.abs(panel["adj_multiplier"].astype(float) - 1.0) > 1e-6)
    panel["close"] = (
        panel["adj_close"]
        .where(has_ca_mult & panel["adj_close"].notna() & (panel["adj_close"] > 0), fallback_close)
        .astype(float)
    )

    panel["ret_1d"] = panel.groupby("symbol")["close"].pct_change()
    panel["daily_vol_20d"] = (
        panel.groupby("symbol")["ret_1d"].transform(lambda s: s.rolling(20, min_periods=10).std()).fillna(0.02)
    )
    panel["ret_20d_lag"] = panel.groupby("symbol")["close"].pct_change(20).fillna(0.0)
    panel["regime"] = panel["trading_date"].map(date_regime_map).fillna("HIGH_VOL_CHOP")

    cal_vols = panel.loc[panel["trading_date"] <= cal_end_date, "daily_vol_20d"].dropna()
    v_q33, v_q67 = np.quantile(cal_vols, [1.0 / 3.0, 2.0 / 3.0]) if len(cal_vols) >= 30 else (0.015, 0.028)

    def _vol_bucket(v: float) -> str:
        if v <= v_q33:
            return "LOW_VOL"
        if v <= v_q67:
            return "MID_VOL"
        return "HIGH_VOL"

    panel["vol_bucket"] = panel["daily_vol_20d"].map(_vol_bucket)

    regime_horizon_results: Dict[str, Dict[str, Any]] = {r: {} for r in REGIME_NAMES}
    vol_horizon_results: Dict[str, Dict[str, Any]] = {vb: {} for vb in ("LOW_VOL", "MID_VOL", "HIGH_VOL")}
    failure_cases: List[Dict[str, Any]] = []

    for h in HORIZONS:
        fwd_ret = panel.groupby("symbol")["close"].shift(-h) / panel["close"] - 1.0
        y_hat = np.clip(panel["ret_20d_lag"] * (h / 20.0) * 0.15, -0.10, 0.10)
        sigma_hat = np.maximum(panel["daily_vol_20d"] * np.sqrt(h), EPSILON_SIGMA)

        valid_mask = fwd_ret.notna() & np.isfinite(fwd_ret) & np.isfinite(sigma_hat)
        sub = panel.loc[valid_mask, ["trading_date", "regime", "vol_bucket"]].copy()
        sub["residual"] = (fwd_ret[valid_mask] - y_hat[valid_mask]).to_numpy()
        sub["sigma_hat"] = sigma_hat[valid_mask].to_numpy()
        sub["score"] = np.abs(sub["residual"]) / sub["sigma_hat"]

        cal_sub = sub[sub["trading_date"] <= cal_end_date].sort_values("trading_date")
        eval_sub = sub[sub["trading_date"] >= eval_start_date].sort_values("trading_date")

        for r in REGIME_NAMES:
            r_cal = cal_sub[cal_sub["regime"] == r]
            cell = calibrate_regime_conformal_cell(
                residuals=r_cal["residual"].to_numpy(),
                sigmas=r_cal["sigma_hat"].to_numpy(),
                decay_lambda=decay_lambda,
                trading_dates=r_cal["trading_date"].to_numpy(),
                purge_sessions=h,
            )
            r_eval = eval_sub[eval_sub["regime"] == r]
            q80 = float(cell["q_80"])
            q95 = float(cell["q_95"])
            if len(r_eval) > 0:
                cov80 = float(np.mean(r_eval["score"] <= q80))
                cov95 = float(np.mean(r_eval["score"] <= q95))
                mean_width_80_pct = float(np.mean(2.0 * q80 * r_eval["sigma_hat"]) * 100.0)
                eval_sessions = int(r_eval["trading_date"].nunique())
            else:
                cov80 = None
                cov95 = None
                mean_width_80_pct = None
                eval_sessions = 0

            entry = {
                "cal_samples": int(len(r_cal)),
                "cal_sessions": int(r_cal["trading_date"].nunique()),
                "cal_drift_flag": cell["drift_flag"],
                "q_80": q80,
                "q_95": q95,
                "eval_samples": int(len(r_eval)),
                "eval_sessions": eval_sessions,
                "heldout_cov_80": round(cov80, 4) if cov80 is not None else None,
                "heldout_cov_95": round(cov95, 4) if cov95 is not None else None,
                "mean_width_80_pct": round(mean_width_80_pct, 2) if mean_width_80_pct is not None else None,
            }
            regime_horizon_results[r][f"{h}D"] = entry
            if cov80 is not None and cov80 < COVERAGE_DRIFT_THRESHOLD:
                failure_cases.append({"bucket_type": "regime", "bucket": r, "horizon": f"{h}D", **entry})

        for vb in ("LOW_VOL", "MID_VOL", "HIGH_VOL"):
            v_cal = cal_sub[cal_sub["vol_bucket"] == vb]
            v_cell = calibrate_regime_conformal_cell(
                residuals=v_cal["residual"].to_numpy(),
                sigmas=v_cal["sigma_hat"].to_numpy(),
                decay_lambda=decay_lambda,
                trading_dates=v_cal["trading_date"].to_numpy(),
                purge_sessions=h,
            )
            v_eval = eval_sub[eval_sub["vol_bucket"] == vb]
            vq80 = float(v_cell["q_80"])
            vq95 = float(v_cell["q_95"])
            cov80 = float(np.mean(v_eval["score"] <= vq80)) if len(v_eval) > 0 else None
            cov95 = float(np.mean(v_eval["score"] <= vq95)) if len(v_eval) > 0 else None
            mean_width_80_pct = float(np.mean(2.0 * vq80 * v_eval["sigma_hat"]) * 100.0) if len(v_eval) > 0 else None
            v_entry = {
                "cal_samples": int(len(v_cal)),
                "q_80": vq80,
                "q_95": vq95,
                "eval_samples": int(len(v_eval)),
                "eval_sessions": int(v_eval["trading_date"].nunique()) if len(v_eval) > 0 else 0,
                "heldout_cov_80": round(cov80, 4) if cov80 is not None else None,
                "heldout_cov_95": round(cov95, 4) if cov95 is not None else None,
                "mean_width_80_pct": round(mean_width_80_pct, 2) if mean_width_80_pct is not None else None,
            }
            vol_horizon_results[vb][f"{h}D"] = v_entry
            if cov80 is not None and cov80 < COVERAGE_DRIFT_THRESHOLD:
                failure_cases.append({"bucket_type": "vol_bucket", "bucket": vb, "horizon": f"{h}D", **v_entry})

    return {
        "db_path": db_path,
        "cal_window": {"start": all_dates[0], "end": cal_end_date, "sessions": cal_end_idx},
        "purge_sessions": purge_sessions,
        "eval_window": {"start": eval_start_date, "end": all_dates[-1], "sessions": n_dates - eval_start_idx},
        "vol_thresholds": {"q33": round(float(v_q33), 6), "q67": round(float(v_q67), 6)},
        "regime_horizon_results": regime_horizon_results,
        "vol_horizon_results": vol_horizon_results,
        "failure_cases": failure_cases,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run chronological held-out A-08 conformal calibration study.")
    parser.add_argument("--db-path", default="data/market_lab.db")
    parser.add_argument("--output-json", default=None)
    args = parser.parse_args()
    report = run_heldout_conformal_study(db_path=args.db_path)
    if args.output_json:
        Path(args.output_json).write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
