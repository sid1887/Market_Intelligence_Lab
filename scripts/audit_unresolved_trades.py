#!/usr/bin/env python3
"""
scripts/audit_unresolved_trades.py

Read-only auditable diagnostic for unresolved selected trades in
evaluate_executable_portfolio across 5D/20D/60D horizons.
Never mutates data/market_lab.db or substitutes vendor-adjusted rows.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

import pandas as pd
from sklearn.linear_model import Ridge

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from src.data.corporate_actions import CorporateActionsManager
from src.data.price_policy import sql_verified_research_filter
from src.quant.ml_trainer import FEATURE_COLUMNS_8, WalkForwardMLTrainer
from src.storage.database import DatabaseManager


def audit_unresolved_trades(
    db_path: str = "data/market_lab.db",
    horizons: List[int] = (5, 20, 60),
    output_json: str | None = None,
) -> Dict[str, Any]:
    db = DatabaseManager(db_path)
    trainer = WalkForwardMLTrainer(db)
    tr_filter = sql_verified_research_filter(eligibility_col="is_eligible_for_training")

    with db.get_readonly_connection() as conn:
        ohlcv_rows = conn.execute(
            f"SELECT symbol, trading_date, open, high, low, close, volume, adj_close "
            f"FROM ohlcv_daily WHERE {tr_filter} ORDER BY symbol ASC, trading_date ASC"
        ).fetchall()
        sm_rows = conn.execute("SELECT symbol, delisting_date, is_active FROM securities_master").fetchall()
        ca_rows = conn.execute("SELECT symbol, ex_date, action_type FROM corporate_actions").fetchall()

    delisting_map = {
        str(r["symbol"]): (str(r["delisting_date"]).strip() or None) if r["delisting_date"] else None
        for r in sm_rows
    }
    active_map = {str(r["symbol"]): r["is_active"] for r in sm_rows}
    ca_by_sym: Dict[str, List[Dict[str, Any]]] = {}
    for r in ca_rows:
        ca_by_sym.setdefault(str(r["symbol"]), []).append(dict(r))

    px_df = pd.DataFrame([dict(r) for r in ohlcv_rows])
    px_df = CorporateActionsManager(db).apply_adjustments_to_ohlcv(px_df, include_dividends=True)
    px_df["eval_open"] = px_df["adj_open"].where(px_df["adj_open"].notna() & (px_df["adj_open"] > 0), px_df["open"])
    px_df["eval_close"] = px_df["adj_close"].where(px_df["adj_close"].notna() & (px_df["adj_close"] > 0), px_df["close"])
    calendar = sorted(px_df["trading_date"].astype(str).unique().tolist())
    date_to_idx = {d: i for i, d in enumerate(calendar)}

    open_map = {}
    close_map = {}
    for _, r in px_df.iterrows():
        k = (str(r["symbol"]), str(r["trading_date"]))
        if pd.notna(r["eval_open"]) and float(r["eval_open"]) > 0:
            open_map[k] = float(r["eval_open"])
        if pd.notna(r["eval_close"]) and float(r["eval_close"]) > 0:
            close_map[k] = float(r["eval_close"])

    report: Dict[str, Any] = {"db_path": db_path, "horizons": {}}

    for h in horizons:
        df = trainer.extract_training_dataset(horizon_days=int(h))
        unique_dates = sorted(df["trading_date"].unique())
        n_dates = len(unique_dates)
        fold_size = n_dates // 6
        purged_embargo = max(5, int(h))
        oos_chunks = []
        for fold in range(5):
            te_idx = (fold + 1) * fold_size
            ts_idx = te_idx + purged_embargo
            tend_idx = min(ts_idx + fold_size, n_dates)
            if ts_idx >= n_dates:
                break
            tr = df[df["trading_date"].isin(unique_dates[:te_idx])]
            te = df[df["trading_date"].isin(unique_dates[ts_idx:tend_idx])]
            if len(tr) < 50 or len(te) < 20:
                continue
            m = Ridge(alpha=1.0)
            m.fit(tr[FEATURE_COLUMNS_8].values, tr["forward_return"].values)
            te_c = te[["symbol", "trading_date"]].copy()
            te_c["pred"] = m.predict(te[FEATURE_COLUMNS_8].values)
            oos_chunks.append(te_c)

        sig_clean = pd.concat(oos_chunks, ignore_index=True)
        sig_clean["trading_date"] = sig_clean["trading_date"].astype(str)
        sig_dates = sorted(sig_clean["trading_date"].unique().tolist())

        records: List[Dict[str, Any]] = []
        for td in sig_dates:
            idx = date_to_idx.get(td)
            if idx is None or idx + 1 >= len(calendar) or idx + int(h) >= len(calendar):
                continue
            entry_idx = idx + 1
            exit_idx = idx + int(h)
            entry_date = calendar[entry_idx]
            grp = sig_clean[sig_clean["trading_date"] == td]
            q80 = grp["pred"].quantile(0.8)
            sel = grp[grp["pred"] >= q80].sort_values("pred", ascending=False).head(20)
            for _, sr in sel.iterrows():
                sym = str(sr["symbol"])
                ep = open_map.get((sym, entry_date))
                if ep is None or ep <= 0:
                    continue
                bars = [(d_i, close_map.get((sym, calendar[d_i]))) for d_i in range(entry_idx, exit_idx + 1)]
                if all(c is not None for _, c in bars):
                    continue
                missing_dates = [calendar[d_i] for d_i, c in bars if c is None]
                first_miss = next(pos for pos, (_, c) in enumerate(bars) if c is None)
                all_missing_after = all(c is None for _, c in bars[first_miss:])
                delisted_at = delisting_map.get(sym)
                has_explicit = bool(
                    delisted_at and calendar[bars[first_miss - 1][0]] <= delisted_at <= calendar[exit_idx]
                ) if first_miss > 0 else False
                if not (first_miss > 0 and all_missing_after and has_explicit):
                    with db.get_readonly_connection() as conn:
                        raw_rows = conn.execute(
                            f"SELECT trading_date, provenance_class, data_status, is_eligible_for_training, close "
                            f"FROM ohlcv_daily WHERE symbol=? AND trading_date IN ({','.join(['?'] * len(missing_dates))})",
                            [sym] + missing_dates,
                        ).fetchall()
                    ca_near = [
                        c for c in ca_by_sym.get(sym, [])
                        if entry_date <= str(c.get("ex_date", "")) <= calendar[exit_idx]
                    ]
                    gap_kind = "NO_ROW_GAP" if not raw_rows else "NON_OFFICIAL_OR_INELIGIBLE_PROVENANCE"
                    records.append({
                        "symbol": sym,
                        "signal_date": td,
                        "entry_date": entry_date,
                        "expected_exit_date": calendar[exit_idx],
                        "missing_dates": missing_dates,
                        "gap_classification": gap_kind,
                        "raw_rows_on_missing": [dict(r) for r in raw_rows],
                        "is_active": active_map.get(sym),
                        "delisting_date": delisted_at,
                        "corporate_actions_in_window": ca_near,
                    })
        report["horizons"][f"{h}D"] = {"n_unresolved": len(records), "trades": records}

    if output_json:
        out_p = Path(output_json)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description="Read-only unresolved-trade audit.")
    parser.add_argument("--db-path", default="data/market_lab.db")
    parser.add_argument("--horizons", nargs="+", type=int, default=[5, 20, 60])
    parser.add_argument("--output-json", default=None)
    args = parser.parse_args()
    res = audit_unresolved_trades(db_path=args.db_path, horizons=args.horizons, output_json=args.output_json)
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
