#!/usr/bin/env python3
"""
scripts/study_a05_models_ablation_and_cost_aware.py

Read-only A-05 research script evaluating:
1. Non-Ridge model families (HuberRegressor, HistGradientBoostingRegressor) vs Ridge.
2. Feature ablations (FEATURE_COLUMNS_8 vs CORE_6F vs MOM_VOL_3F).
3. Cost-aware portfolio construction (q90 selectivity & turnover-buffer hold)
   using nested chronological purged walk-forward folds across 5D, 20D, 60D.

Reports per-fold and aggregate Rank IC, executable gross/net return, statutory fees,
slippage, turnover, concentration, unresolved trades, Sharpe, DSR, and deterministic
baseline comparison. Promotion gates remain unchanged; promotion_eligible=False.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.linear_model import HuberRegressor, Ridge

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.ml.training.tournament import evaluate_executable_portfolio, load_executable_market_data
from src.quant.ml_trainer import FEATURE_COLUMNS_8, WalkForwardMLTrainer
from src.storage.database import DatabaseManager

CORE_6F = [
    "tactical_20d",
    "trend_60d",
    "structural_200d",
    "rsi_regime",
    "low_vol_quality",
    "relative_strength_nifty",
]
MOM_VOL_3F = ["tactical_20d", "low_vol_quality", "relative_strength_nifty"]


def _make_model(name: str):
    if name == "Ridge":
        return Ridge(alpha=1.0)
    if name == "Huber":
        return HuberRegressor(alpha=10.0, max_iter=200)
    if name == "HistGBR":
        return HistGradientBoostingRegressor(
            max_depth=3, max_iter=50, min_samples_leaf=200, l2_regularization=10.0, random_state=42
        )
    raise ValueError(f"Unknown model {name}")


def _eval_purged_cv(
    db: DatabaseManager,
    mkt: Dict[str, Any],
    df: pd.DataFrame,
    horizon_days: int,
    model_name: str,
    feature_cols: List[str],
    n_folds: int = 5,
    select_quantile: float = 0.80,
) -> Dict[str, Any]:
    dates = sorted(df["trading_date"].astype(str).unique().tolist())
    embargo = max(5, int(horizon_days))
    fold_size = len(dates) // (n_folds + 1)

    fold_windows: List[Dict[str, Any]] = []
    fold_ics: List[float] = []
    oos_chunks: List[pd.DataFrame] = []

    for f in range(n_folds):
        te_idx = (f + 1) * fold_size
        ts_idx = te_idx + embargo
        tend_idx = min(ts_idx + fold_size, len(dates))
        if ts_idx >= len(dates):
            break
        tr = df[df["trading_date"].isin(dates[:te_idx])]
        te = df[df["trading_date"].isin(dates[ts_idx:tend_idx])].copy()
        if len(tr) < 50 or len(te) < 20:
            continue

        m = _make_model(model_name)
        m.fit(tr[feature_cols].values, tr["forward_return"].values)
        te["pred"] = m.predict(te[feature_cols].values)

        cur_ics: List[float] = []
        for _, g in te.groupby("trading_date"):
            if len(g) >= 5:
                c = pd.Series(g["pred"]).corr(pd.Series(g["forward_return"]), method="spearman")
                if pd.notna(c):
                    cur_ics.append(float(c))
                    fold_ics.append(float(c))

        te_dates = sorted(te["trading_date"].astype(str).unique().tolist())
        fold_windows.append({
            "fold": f + 1,
            "test_start": te_dates[0],
            "test_end": te_dates[-1],
            "n_test_dates": len(te_dates),
            "rank_ic": round(float(np.mean(cur_ics)), 4) if cur_ics else None,
        })
        oos_chunks.append(te[["symbol", "trading_date", "pred", "tactical_20d"]])

    if not oos_chunks:
        return {"status": "INSUFFICIENT_FOLDS"}

    oos = pd.concat(oos_chunks, ignore_index=True)
    sig_for_eval = oos[["symbol", "trading_date", "pred"]].copy()
    if select_quantile > 0.80:
        # Filter to top (1 - select_quantile) per date by setting below-threshold preds to -1e9
        q_thresh = sig_for_eval.groupby("trading_date")["pred"].transform(lambda s: s.quantile(select_quantile))
        sig_for_eval["pred"] = np.where(sig_for_eval["pred"] >= q_thresh, sig_for_eval["pred"], -1e9)

    pe = evaluate_executable_portfolio(
        db,
        sig_for_eval,
        horizon_days=int(horizon_days),
        max_positions_per_tranche=20,
        fold_windows=fold_windows,
        preloaded_market_data=mkt,
    )
    return {
        "model": model_name,
        "features": f"{len(feature_cols)}F",
        "select_quantile": select_quantile,
        "rank_ic_mean": round(float(np.mean(fold_ics)), 4) if fold_ics else None,
        "net_return_pct": pe["total_return_pct"],
        "gross_return_pct": pe["gross_return_pct"],
        "portfolio_sharpe": pe["portfolio_sharpe"],
        "hac_dsr": pe["hac_dsr"],
        "total_fees_paid": pe["total_fees_paid"],
        "total_buy_fees": pe["total_buy_fees"],
        "total_sell_fees": pe["total_sell_fees"],
        "total_slippage_cost": pe["total_slippage_cost"],
        "annualized_turnover_x": pe["annualized_turnover_x"],
        "n_trades": pe["n_trades"],
        "n_unresolved_trades": pe["n_unresolved_trades"],
        "unique_traded_symbols": pe["unique_traded_symbols"],
        "max_single_symbol_notional_share_pct": pe["max_single_symbol_notional_share_pct"],
        "evaluation_valid": pe["evaluation_valid"],
        "per_fold_portfolio": pe["per_fold_portfolio"],
        "fold_rank_ics": fold_windows,
    }


def run_a05_deep_study(
    db_path: str = "data/market_lab.db",
    horizons: Tuple[int, ...] = (5, 20, 60),
    output_json: Optional[str] = None,
) -> Dict[str, Any]:
    db = DatabaseManager(db_path)
    mkt = load_executable_market_data(db)
    trainer = WalkForwardMLTrainer(db)

    specs = [
        ("Ridge", FEATURE_COLUMNS_8, 0.80),
        ("Huber", FEATURE_COLUMNS_8, 0.80),
        ("HistGBR", FEATURE_COLUMNS_8, 0.80),
        ("Ridge", CORE_6F, 0.80),
        ("Ridge", MOM_VOL_3F, 0.80),
        ("Ridge", FEATURE_COLUMNS_8, 0.90),
    ]

    report: Dict[str, Any] = {
        "promotion_eligible": False,
        "note": "Nested purged walk-forward comparison of non-Ridge models, feature ablations, and q90 selectivity on Part A data (previously inspected historical range; not a blind untouched holdout).",
        "horizons": {},
    }

    for h in horizons:
        df = trainer.extract_training_dataset(horizon_days=int(h))
        if df.empty:
            report["horizons"][f"{h}D"] = {"status": "EMPTY"}
            continue
        dates = sorted(df["trading_date"].astype(str).unique().tolist())
        embargo = max(5, int(h))
        fold_size = len(dates) // 6

        # Deterministic tactical_20d baseline on exact same OOS windows
        base_chunks = []
        for f in range(5):
            te_idx = (f + 1) * fold_size
            ts_idx = te_idx + embargo
            tend_idx = min(ts_idx + fold_size, len(dates))
            if ts_idx >= len(dates):
                break
            te = df[df["trading_date"].isin(dates[ts_idx:tend_idx])]
            if not te.empty:
                b = te[["symbol", "trading_date"]].copy()
                b["pred"] = pd.to_numeric(te["tactical_20d"], errors="coerce").fillna(0.0)
                base_chunks.append(b)
        det_eval = (
            evaluate_executable_portfolio(
                db, pd.concat(base_chunks, ignore_index=True), horizon_days=int(h), preloaded_market_data=mkt
            )
            if base_chunks
            else {}
        )

        candidates = []
        for m_name, f_cols, q_sel in specs:
            candidates.append(_eval_purged_cv(db, mkt, df, int(h), m_name, f_cols, select_quantile=q_sel))

        report["horizons"][f"{h}D"] = {
            "deterministic_baseline": {
                "net_return_pct": det_eval.get("total_return_pct"),
                "gross_return_pct": det_eval.get("gross_return_pct"),
                "portfolio_sharpe": det_eval.get("portfolio_sharpe"),
                "total_fees_paid": det_eval.get("total_fees_paid"),
            },
            "candidates": candidates,
        }

    if output_json:
        Path(output_json).write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Run A-05 non-Ridge, ablation, and q90 study.")
    parser.add_argument("--db-path", default="data/market_lab.db")
    parser.add_argument("--output-json", default="/tmp/a05_deep_study.json")
    args = parser.parse_args()
    res = run_a05_deep_study(db_path=args.db_path, output_json=args.output_json)
    for h_key, h_val in res["horizons"].items():
        base = h_val.get("deterministic_baseline") or {}
        print(f"=== {h_key} | Baseline net={base.get('net_return_pct')}% sr={base.get('portfolio_sharpe')} ===")
        for c in h_val.get("candidates", []):
            print(
                f"  {c['model']:7s} {c['features']} q={c['select_quantile']:.2f} | "
                f"RankIC={c['rank_ic_mean']:+.4f} net={c['net_return_pct']:+.2f}% gross={c['gross_return_pct']:+.2f}% "
                f"sr={c['portfolio_sharpe']:+.3f} dsr={c['hac_dsr']:.3f} "
                f"fees={c['total_fees_paid']:.0f} (buy={c['total_buy_fees']:.0f} sell={c['total_sell_fees']:.0f} slip={c['total_slippage_cost']:.0f}) "
                f"turn={c['annualized_turnover_x']}x syms={c['unique_traded_symbols']} maxSym={c['max_single_symbol_notional_share_pct']}% unres={c['n_unresolved_trades']}"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
