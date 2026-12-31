#!/usr/bin/env python3
"""
scripts/study_hmm_transition_exposure.py

Track 3 & Track 4 Causal Study:
Tests ONE low-complexity transition-aware candidate (`transition_hysteresis`) using
existing `GaussianRegimeHMM` causal forward-filtered probabilities and transition
matrix persistence, without altering stock-ranking features or promotion gates.

Hypothesis:
  Gating tranche entry with a predeclared hysteresis rule on causally forward-filtered
  `LOW_VOL_TREND` posterior probability and expected self-transition persistence
  (enter >= 0.60 & persistence >= 0.80, exit < 0.45) will reduce turnover, fee drag,
  and drawdown vs. Always-Active and Hard-Label HMM baselines.
Primary Metric:
  Out-of-sample executable net Sharpe ratio (`portfolio_sharpe`) from
  `evaluate_executable_portfolio` on an untouched, purged chronological outer window.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
from sklearn.linear_model import Ridge

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.ml.training.tournament import evaluate_executable_portfolio, load_executable_market_data
from src.quant.ml_trainer import FEATURE_COLUMNS_8, WalkForwardMLTrainer
from src.quant.regime_hmm import (
    GaussianRegimeHMM,
    REGIME_NAMES,
    build_regime_feature_matrix,
)
from src.storage.database import DatabaseManager

HMM_FEATURE_COLS = ["nifty_ret_20d", "realized_vol_20d", "breadth_thrust", "xs_dispersion"]


def apply_transition_hysteresis_gate(
    dates: List[str],
    probs: np.ndarray,
    transition_matrix: np.ndarray,
    tau_enter: float = 0.60,
    tau_exit: float = 0.45,
    tau_persist: float = 0.80,
) -> Tuple[Dict[str, bool], Dict[str, str], Dict[str, float]]:
    """
    Causal state-machine gate using forward-filtered HMM state probabilities and
    expected self-transition persistence `sum_k p_{t,k} * A_{k,k}`.
    Returns (active_by_date, hard_regime_by_date, persistence_by_date).
    """
    diag_stay = np.diag(np.asarray(transition_matrix, dtype=np.float64))
    active_by_date: Dict[str, bool] = {}
    hard_regime_by_date: Dict[str, str] = {}
    persistence_by_date: Dict[str, float] = {}

    is_active = False
    for idx, dt in enumerate(dates):
        p = np.asarray(probs[idx], dtype=np.float64)
        p_low = float(p[0])
        persistence = float(np.dot(p, diag_stay))
        hard_regime = REGIME_NAMES[int(np.argmax(p))]

        if not is_active:
            if p_low >= tau_enter and persistence >= tau_persist:
                is_active = True
        else:
            if p_low < tau_exit:
                is_active = False

        active_by_date[str(dt)] = is_active
        hard_regime_by_date[str(dt)] = hard_regime
        persistence_by_date[str(dt)] = round(persistence, 6)

    return active_by_date, hard_regime_by_date, persistence_by_date


def _block_bootstrap_ci(values: List[float], block_len: int = 5, n_boot: int = 500, seed: int = 42) -> List[float]:
    arr = np.asarray(values, dtype=np.float64)
    if len(arr) < 10:
        return [0.0, 0.0]
    rng = np.random.default_rng(seed)
    n = len(arr)
    b = max(1, min(block_len, n))
    means = []
    for _ in range(n_boot):
        sample = []
        while len(sample) < n:
            start = int(rng.integers(0, max(1, n - b + 1)))
            sample.extend(arr[start : start + b])
        means.append(float(np.mean(sample[:n])))
    return [round(float(np.percentile(means, 2.5)), 6), round(float(np.percentile(means, 97.5)), 6)]


def _extract_arm_metrics(pe: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "portfolio_sharpe": pe.get("portfolio_sharpe", 0.0),
        "hac_dsr": pe.get("hac_dsr", 0.0),
        "total_return_pct": pe.get("total_return_pct", 0.0),
        "gross_return_pct": pe.get("gross_return_pct", 0.0),
        "max_drawdown_pct": pe.get("max_drawdown_pct", 0.0),
        "total_fees_paid": pe.get("total_fees_paid", 0.0),
        "total_buy_fees": pe.get("total_buy_fees", 0.0),
        "total_sell_fees": pe.get("total_sell_fees", 0.0),
        "total_slippage_cost": pe.get("total_slippage_cost", 0.0),
        "annualized_turnover_x": pe.get("annualized_turnover_x", 0.0),
        "n_trades": int(pe.get("n_trades", 0)),
        "n_resolved_trades": int(pe.get("n_resolved_trades", 0)),
        "n_unresolved_trades": int(pe.get("n_unresolved_trades", 0)),
        "n_eval_days": int(pe.get("n_eval_days", 0)),
        "n_missing_benchmark_days": int(pe.get("n_missing_benchmark_days", 0)),
        "evaluation_valid": bool(pe.get("evaluation_valid", False)),
        "invalid_reason": pe.get("invalid_reason"),
    }


def run_hmm_transition_study(
    db_path: str = "data/market_lab.db",
    horizons: Optional[List[int]] = None,
    holdout_fraction: float = 0.25,
    min_cal_symbol_sessions: int = 60,
    tau_enter: float = 0.60,
    tau_exit: float = 0.45,
    tau_persist: float = 0.80,
    output_json: Optional[str] = None,
) -> Dict[str, Any]:
    horizons = horizons or [5, 20]
    db = DatabaseManager(db_path)
    trainer = WalkForwardMLTrainer(db)
    mkt = load_executable_market_data(db)
    feat_df = build_regime_feature_matrix(db_path=db_path)
    if feat_df.empty:
        return {"status": "INSUFFICIENT_HMM_FEATURES"}

    feat_df = feat_df.sort_values("trading_date").reset_index(drop=True)
    feat_df["trading_date"] = feat_df["trading_date"].astype(str)

    report: Dict[str, Any] = {
        "promotion_eligible": False,
        "hypothesis": (
            "Causal HMM transition-persistence hysteresis (enter P_low>=0.60 & persistence>=0.80, "
            "exit P_low<0.45) reduces turnover and improves net Sharpe vs Always-Active and Hard-HMM baselines."
        ),
        "primary_metric": "portfolio_sharpe",
        "params": {
            "tau_enter": tau_enter,
            "tau_exit": tau_exit,
            "tau_persist": tau_persist,
            "holdout_fraction": holdout_fraction,
            "min_cal_symbol_sessions": min_cal_symbol_sessions,
        },
        "horizons": {},
    }

    for h in horizons:
        df = trainer.extract_training_dataset(horizon_days=int(h))
        if df.empty:
            report["horizons"][f"{h}D"] = {"status": "EMPTY_DATASET"}
            continue

        unique_dates = sorted(df["trading_date"].astype(str).unique().tolist())
        n_dates = len(unique_dates)
        purge = max(30, int(h))
        holdout_n = max(30, int(round(n_dates * holdout_fraction)))
        cal_end_idx = n_dates - holdout_n - purge
        holdout_start_idx = cal_end_idx + purge
        if cal_end_idx < 60 or holdout_start_idx >= n_dates - int(h):
            report["horizons"][f"{h}D"] = {"status": "INSUFFICIENT_DATES", "n_dates": n_dates}
            continue

        cal_dates = unique_dates[:cal_end_idx]
        cal_end_date = cal_dates[-1]
        holdout_dates = unique_dates[holdout_start_idx:]

        # Freeze universe strictly using calibration-prefix observations (<= cal_end_date)
        cal_df_all = df[df["trading_date"].astype(str) <= cal_end_date]
        sym_counts = cal_df_all.groupby("symbol")["trading_date"].nunique()
        frozen_syms = set(sym_counts[sym_counts >= min_cal_symbol_sessions].index.tolist())
        cal_df = cal_df_all[cal_df_all["symbol"].isin(frozen_syms)].copy()
        hold_df = df[(df["trading_date"].astype(str).isin(holdout_dates)) & (df["symbol"].isin(frozen_syms))].copy()

        # Fit GaussianRegimeHMM strictly on HMM feature rows <= cal_end_date, then forward-filter all
        cal_hmm_df = feat_df[feat_df["trading_date"] <= cal_end_date]
        if len(cal_hmm_df) < 60:
            report["horizons"][f"{h}D"] = {"status": "INSUFFICIENT_HMM_CALIBRATION_ROWS"}
            continue

        hmm = GaussianRegimeHMM(n_states=3, random_state=42).fit(cal_hmm_df[HMM_FEATURE_COLS].to_numpy(dtype=np.float64))
        probs_all = hmm.forward_filter(feat_df[HMM_FEATURE_COLS].to_numpy(dtype=np.float64))
        active_map, hard_regime_map, persist_map = apply_transition_hysteresis_gate(
            feat_df["trading_date"].tolist(),
            probs_all,
            hmm.A,
            tau_enter=tau_enter,
            tau_exit=tau_exit,
            tau_persist=tau_persist,
        )

        # Fit fixed Ridge(alpha=1.0) ranker strictly on calibration prefix
        ranker = Ridge(alpha=1.0)
        ranker.fit(cal_df[FEATURE_COLUMNS_8].values, cal_df["forward_return"].values)

        sig_base = hold_df[["symbol", "trading_date"]].copy()
        sig_base["pred"] = ranker.predict(hold_df[FEATURE_COLUMNS_8].values)

        # Arm 2: Current Hard-Label HMM + ABSTAIN_CASH (active only in LOW_VOL_TREND)
        sig_hard = sig_base.copy()
        hard_mask = sig_hard["trading_date"].astype(str).map(lambda d: hard_regime_map.get(d, "HIGH_VOL_CHOP") == "LOW_VOL_TREND")
        sig_hard.loc[~hard_mask, "pred"] = 0.0

        # Arm 3: Transition-Persistence Hysteresis Candidate
        sig_trans = sig_base.copy()
        trans_mask = sig_trans["trading_date"].astype(str).map(lambda d: bool(active_map.get(d, False)))
        sig_trans.loc[~trans_mask, "pred"] = 0.0

        pe_base = evaluate_executable_portfolio(db, sig_base, horizon_days=int(h), preloaded_market_data=mkt)
        pe_hard = evaluate_executable_portfolio(db, sig_hard, horizon_days=int(h), preloaded_market_data=mkt)
        pe_trans = evaluate_executable_portfolio(db, sig_trans, horizon_days=int(h), preloaded_market_data=mkt)

        # Per-regime session counts and uncertainty on holdout dates
        regime_summary: Dict[str, Any] = {}
        hold_dates_sorted = sorted(hold_df["trading_date"].astype(str).unique().tolist())
        for reg in REGIME_NAMES:
            reg_dates = [d for d in hold_dates_sorted if hard_regime_map.get(d) == reg]
            regime_summary[reg] = {
                "n_sessions": len(reg_dates),
                "evidence_status": "SUFFICIENT" if len(reg_dates) >= 30 else "SPARSE_INSUFFICIENT_EVIDENCE",
            }

        # Always-Active daily excess return stats & block-bootstrap CI
        base_daily = pe_base.get("daily_excess_returns", [])
        hard_daily = pe_hard.get("daily_excess_returns", [])
        trans_daily = pe_trans.get("daily_excess_returns", [])

        report["horizons"][f"{h}D"] = {
            "status": "COMPLETED",
            "windows": {
                "hmm_fit_start": str(cal_hmm_df["trading_date"].iloc[0]),
                "hmm_fit_end": str(cal_hmm_df["trading_date"].iloc[-1]),
                "hmm_fit_sessions": int(len(cal_hmm_df)),
                "cal_start": cal_dates[0],
                "cal_end": cal_end_date,
                "cal_sessions": len(cal_dates),
                "purge_sessions": purge,
                "holdout_start": holdout_dates[0],
                "holdout_end": holdout_dates[-1],
                "holdout_sessions": len(holdout_dates),
            },
            "frozen_universe_symbols": len(frozen_syms),
            "hmm_diag_persistence": {REGIME_NAMES[k]: round(float(hmm.A[k, k]), 4) for k in range(3)},
            "holdout_regime_sessions": regime_summary,
            "holdout_active_days": {
                "always_active": len(hold_dates_sorted),
                "hard_hmm_low_vol": int(sum(1 for d in hold_dates_sorted if hard_regime_map.get(d) == "LOW_VOL_TREND")),
                "transition_hysteresis": int(sum(1 for d in hold_dates_sorted if active_map.get(d, False))),
            },
            "arms": {
                "deterministic_always_active": {
                    **_extract_arm_metrics(pe_base),
                    "daily_excess_mean_ci95": _block_bootstrap_ci(base_daily, block_len=int(h)),
                },
                "hard_hmm_abstain_cash": {
                    **_extract_arm_metrics(pe_hard),
                    "daily_excess_mean_ci95": _block_bootstrap_ci(hard_daily, block_len=int(h)),
                },
                "transition_hysteresis_candidate": {
                    **_extract_arm_metrics(pe_trans),
                    "daily_excess_mean_ci95": _block_bootstrap_ci(trans_daily, block_len=int(h)),
                },
                "no_trade_cash_benchmark": {
                    "portfolio_sharpe": 0.0,
                    "total_return_pct": 0.0,
                    "gross_return_pct": 0.0,
                    "total_fees_paid": 0.0,
                    "n_trades": 0,
                },
            },
        }

    if output_json:
        out_p = Path(output_json)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(report, indent=2), encoding="utf-8")

    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Causal HMM transition-persistence exposure study.")
    parser.add_argument("--db-path", default="data/market_lab.db")
    parser.add_argument("--horizons", nargs="+", type=int, default=[5, 20])
    parser.add_argument("--output-json", default="/tmp/hmm_transition_study.json")
    args = parser.parse_args()
    res = run_hmm_transition_study(
        db_path=args.db_path,
        horizons=args.horizons,
        output_json=args.output_json,
    )
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
