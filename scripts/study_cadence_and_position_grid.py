#!/usr/bin/env python3
"""
scripts/study_cadence_and_position_grid.py

Reproducible fixed cadence/position sensitivity study with a purged outer holdout.
Strictly read-only on the target database and completely separate from the canonical
ADR-0009 promotion path (never writes ml_training_runs or champion_manifest.json).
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

from src.ml.training.tournament import evaluate_executable_portfolio
from src.quant.ml_trainer import FEATURE_COLUMNS_8, WalkForwardMLTrainer
from src.storage.database import DatabaseManager


def _eval_grid_point(
    db: DatabaseManager,
    oos_df: pd.DataFrame,
    horizon_days: int,
    cadence: int,
    k_positions: int,
    base_capital: float = 1_000_000.0,
) -> Dict[str, Any]:
    sig_dates = sorted(oos_df["trading_date"].astype(str).unique().tolist())
    if cadence > 1:
        kept_dates = set(sig_dates[::cadence])
        sig_in = oos_df[oos_df["trading_date"].astype(str).isin(kept_dates)].copy()
        cap = base_capital * float(horizon_days)
        scale = float(horizon_days)
    else:
        sig_in = oos_df
        cap = base_capital
        scale = 1.0

    pe = evaluate_executable_portfolio(
        db,
        sig_in[["symbol", "trading_date", "pred"]],
        horizon_days=horizon_days,
        initial_capital=cap,
        max_positions_per_tranche=k_positions,
    )
    return {
        "cadence_days": int(cadence),
        "max_positions": int(k_positions),
        "portfolio_sharpe": pe.get("portfolio_sharpe", 0.0),
        "hac_dsr": pe.get("hac_dsr", 0.0),
        "net_return_pct": round(float(pe.get("total_return_pct", 0.0)) * scale, 4),
        "gross_return_pct": round(float(pe.get("gross_return_pct", 0.0)) * scale, 4),
        "total_fees_paid": pe.get("total_fees_paid", 0.0),
        "n_trades": int(pe.get("n_trades", 0)),
        "n_unresolved_trades": int(pe.get("n_unresolved_trades", 0)),
        "evaluation_valid": bool(pe.get("evaluation_valid", False)),
    }


def run_cadence_position_study(
    db_path: str = "data/market_lab.db",
    horizons: Optional[List[int]] = None,
    cadences_by_horizon: Optional[Dict[int, List[int]]] = None,
    position_grid: Tuple[int, ...] = (20, 10, 5),
    holdout_fraction: float = 0.25,
    n_inner_folds: int = 4,
    output_json: Optional[str] = None,
) -> Dict[str, Any]:
    horizons = horizons or [5, 20]
    db = DatabaseManager(db_path)
    trainer = WalkForwardMLTrainer(db)
    results: Dict[str, Any] = {
        "promotion_eligible": False,
        "note": "Exploratory fixed cadence/position grid with purged outer holdout; separate from canonical promotion path.",
        "holdout_fraction": holdout_fraction,
        "position_grid": list(position_grid),
        "horizons": {},
    }

    for h in horizons:
        df = trainer.extract_training_dataset(horizon_days=int(h))
        if df.empty:
            results["horizons"][f"{h}D"] = {"status": "EMPTY_DATASET"}
            continue
        unique_dates = sorted(df["trading_date"].astype(str).unique().tolist())
        n_dates = len(unique_dates)
        embargo = max(5, int(h))
        holdout_n = max(10, int(round(n_dates * holdout_fraction)))
        inner_end_idx = n_dates - holdout_n - embargo
        holdout_start_idx = inner_end_idx + embargo
        if inner_end_idx < (n_inner_folds + 1) * 5 or holdout_start_idx >= n_dates - int(h):
            results["horizons"][f"{h}D"] = {"status": "INSUFFICIENT_DATES", "n_dates": n_dates}
            continue

        inner_dates = unique_dates[:inner_end_idx]
        holdout_dates = unique_dates[holdout_start_idx:]

        # Inner purged walk-forward OOS predictions
        fold_size = len(inner_dates) // (n_inner_folds + 1)
        inner_chunks = []
        for fold in range(n_inner_folds):
            te_idx = (fold + 1) * fold_size
            ts_idx = te_idx + embargo
            tend_idx = min(ts_idx + fold_size, len(inner_dates))
            if ts_idx >= len(inner_dates):
                break
            tr = df[df["trading_date"].isin(inner_dates[:te_idx])]
            te = df[df["trading_date"].isin(inner_dates[ts_idx:tend_idx])]
            if len(tr) < 50 or len(te) < 20:
                continue
            m = Ridge(alpha=1.0)
            m.fit(tr[FEATURE_COLUMNS_8].values, tr["forward_return"].values)
            te_c = te[["symbol", "trading_date"]].copy()
            te_c["pred"] = m.predict(te[FEATURE_COLUMNS_8].values)
            inner_chunks.append(te_c)

        if not inner_chunks:
            results["horizons"][f"{h}D"] = {"status": "INSUFFICIENT_INNER_FOLDS"}
            continue

        inner_oos = pd.concat(inner_chunks, ignore_index=True)
        h_cadences = (cadences_by_horizon or {}).get(int(h), [1, int(h)])
        inner_grid: List[Dict[str, Any]] = []
        for cad in h_cadences:
            for k_pos in position_grid:
                inner_grid.append(_eval_grid_point(db, inner_oos, int(h), int(cad), int(k_pos)))

        best_inner = max(inner_grid, key=lambda x: (x["portfolio_sharpe"], x["net_return_pct"]))

        # Untouched outer holdout: fit once on inner_dates, evaluate baseline (1, 20) & selected (best_cad, best_k)
        tr_full = df[df["trading_date"].isin(inner_dates)]
        te_hold = df[df["trading_date"].isin(holdout_dates)]
        m_outer = Ridge(alpha=1.0)
        m_outer.fit(tr_full[FEATURE_COLUMNS_8].values, tr_full["forward_return"].values)
        hold_oos = te_hold[["symbol", "trading_date"]].copy()
        hold_oos["pred"] = m_outer.predict(te_hold[FEATURE_COLUMNS_8].values)

        outer_baseline = _eval_grid_point(db, hold_oos, int(h), 1, 20)
        outer_selected = _eval_grid_point(
            db, hold_oos, int(h), best_inner["cadence_days"], best_inner["max_positions"]
        )

        results["horizons"][f"{h}D"] = {
            "status": "COMPLETED",
            "inner_window": {"start": inner_dates[0], "end": inner_dates[-1], "n_dates": len(inner_dates)},
            "purged_embargo_sessions": embargo,
            "holdout_window": {"start": holdout_dates[0], "end": holdout_dates[-1], "n_dates": len(holdout_dates)},
            "inner_grid": inner_grid,
            "selected_inner_config": {
                "cadence_days": best_inner["cadence_days"],
                "max_positions": best_inner["max_positions"],
                "inner_sharpe": best_inner["portfolio_sharpe"],
            },
            "outer_holdout_baseline": outer_baseline,
            "outer_holdout_selected": outer_selected,
        }

    if output_json:
        out_p = Path(output_json)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(results, indent=2), encoding="utf-8")

    return results


def main() -> None:
    parser = argparse.ArgumentParser(description="Reproducible cadence/position grid sensitivity study.")
    parser.add_argument("--db-path", default="data/market_lab.db")
    parser.add_argument("--horizons", nargs="+", type=int, default=[5, 20])
    parser.add_argument("--holdout-fraction", type=float, default=0.25)
    parser.add_argument("--output-json", default=None)
    args = parser.parse_args()
    res = run_cadence_position_study(
        db_path=args.db_path,
        horizons=args.horizons,
        holdout_fraction=args.holdout_fraction,
        output_json=args.output_json,
    )
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
