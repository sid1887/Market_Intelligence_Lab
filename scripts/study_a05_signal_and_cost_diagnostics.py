#!/usr/bin/env python3
"""
scripts/study_a05_signal_and_cost_diagnostics.py

Reproducible, read-only A-05 diagnostic across 5D, 20D, and 60D horizons:
- Reproduces canonical Ridge(alpha=1.0) vs deterministic tactical_20d baseline.
- Evaluates L2 regularization (alpha=1/25/100), cross-sectional target demeaning,
  and position sizing (k=20 vs k=5) using purged walk-forward splits and
  load_executable_market_data().
- Reports Rank IC, gross/net return, statutory/DP/slippage fees, concentration
  (unique_traded_symbols, max_single_symbol_notional_share_pct), and unresolved trades.
- Explicitly marked promotion_eligible=False; never mutates DBs or promotion gates.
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
from src.storage.database import DatabaseManager


def run_a05_diagnostic(
    db_path: str = "data/market_lab.db",
    horizons: Tuple[int, ...] = (5, 20, 60),
    alphas: Tuple[float, ...] = (1.0, 25.0, 100.0),
    n_folds: int = 5,
    output_json: Optional[str] = None,
) -> Dict[str, Any]:
    db = DatabaseManager(db_path)
    mkt = load_executable_market_data(db)
    trainer = WalkForwardMLTrainer(db)
    report: Dict[str, Any] = {
        "promotion_eligible": False,
        "db_path": db_path,
        "note": "Read-only A-05 exploratory diagnostic; existing promotion gates unchanged.",
        "horizons": {},
    }

    for h in horizons:
        df = trainer.extract_training_dataset(horizon_days=int(h))
        if df.empty:
            report["horizons"][f"{h}D"] = {"status": "EMPTY_DATASET"}
            continue
        dates = sorted(df["trading_date"].astype(str).unique().tolist())
        embargo = max(5, int(h))
        fold_size = len(dates) // (n_folds + 1)

        variants: List[Dict[str, Any]] = []
        base_oos_for_det: Optional[pd.DataFrame] = None

        for alpha in alphas:
            for demean in (False, True):
                ics: List[float] = []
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
                    y_tr = tr["forward_return"].values
                    if demean:
                        y_tr = (
                            tr["forward_return"]
                            - tr.groupby("trading_date")["forward_return"].transform("mean")
                        ).values
                    m = Ridge(alpha=float(alpha))
                    m.fit(tr[FEATURE_COLUMNS_8].values, y_tr)
                    te["pred"] = m.predict(te[FEATURE_COLUMNS_8].values)
                    for _, g in te.groupby("trading_date"):
                        if len(g) >= 5:
                            c = pd.Series(g["pred"]).corr(pd.Series(g["forward_return"]), method="spearman")
                            if pd.notna(c):
                                ics.append(float(c))
                    oos_chunks.append(te[["symbol", "trading_date", "pred", "tactical_20d"]])

                if not oos_chunks:
                    continue
                oos = pd.concat(oos_chunks, ignore_index=True)
                if base_oos_for_det is None:
                    base_oos_for_det = oos

                for k_pos in (20, 5):
                    pe = evaluate_executable_portfolio(
                        db,
                        oos[["symbol", "trading_date", "pred"]],
                        horizon_days=int(h),
                        max_positions_per_tranche=k_pos,
                        preloaded_market_data=mkt,
                    )
                    variants.append({
                        "alpha": float(alpha),
                        "demean_target": demean,
                        "max_positions": k_pos,
                        "rank_ic_mean": round(float(np.mean(ics)), 4) if ics else None,
                        "net_return_pct": pe["total_return_pct"],
                        "gross_return_pct": pe["gross_return_pct"],
                        "portfolio_sharpe": pe["portfolio_sharpe"],
                        "hac_dsr": pe["hac_dsr"],
                        "total_fees_paid": pe["total_fees_paid"],
                        "annualized_turnover_x": pe["annualized_turnover_x"],
                        "n_trades": pe["n_trades"],
                        "n_unresolved_trades": pe["n_unresolved_trades"],
                        "unique_traded_symbols": pe["unique_traded_symbols"],
                        "max_single_symbol_notional_share_pct": pe["max_single_symbol_notional_share_pct"],
                        "evaluation_valid": pe["evaluation_valid"],
                    })

        det_eval = None
        if base_oos_for_det is not None:
            det_sig = base_oos_for_det[["symbol", "trading_date"]].copy()
            det_sig["pred"] = pd.to_numeric(base_oos_for_det["tactical_20d"], errors="coerce").fillna(0.0)
            det_eval = evaluate_executable_portfolio(
                db, det_sig, horizon_days=int(h), max_positions_per_tranche=20, preloaded_market_data=mkt
            )

        report["horizons"][f"{h}D"] = {
            "deterministic_baseline_k20": (
                {
                    "net_return_pct": det_eval["total_return_pct"],
                    "gross_return_pct": det_eval["gross_return_pct"],
                    "portfolio_sharpe": det_eval["portfolio_sharpe"],
                    "total_fees_paid": det_eval["total_fees_paid"],
                }
                if det_eval
                else None
            ),
            "variants": variants,
        }

    if output_json:
        Path(output_json).write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description="Run read-only A-05 signal & cost diagnostic.")
    parser.add_argument("--db-path", default="data/market_lab.db")
    parser.add_argument("--output-json", default=None)
    args = parser.parse_args()
    res = run_a05_diagnostic(db_path=args.db_path, output_json=args.output_json)
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
