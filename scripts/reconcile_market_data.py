#!/usr/bin/env python3
"""
Read-Only Market Data Reconciliation & Provenance Audit Command (Phase 1).
Safe to run against production data/market_lab.db: opens SQLite strictly with ?mode=ro.
Reports counts by source, price_basis, data_status, eligibility, date range, and policy conflicts.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any, Dict, List

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


def reconcile_database(db_path: Path) -> Dict[str, Any]:
    """Runs a strictly read-only reconciliation report on ohlcv_daily."""
    if not db_path.exists():
        raise FileNotFoundError(f"Database not found: {db_path}")

    conn = sqlite3.connect(f"file:{db_path.resolve()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        total_row = conn.execute(
            "SELECT COUNT(*) AS cnt, MIN(trading_date) AS min_dt, MAX(trading_date) AS max_dt FROM ohlcv_daily"
        ).fetchone()

        dist_rows = conn.execute(
            """
            SELECT
                COALESCE(source, '<NULL>') AS source,
                COALESCE(provenance_class, '<NULL>') AS provenance_class,
                COALESCE(price_basis, '<NULL>') AS price_basis,
                COALESCE(data_status, '<NULL>') AS data_status,
                COALESCE(is_synthetic, -1) AS is_synthetic,
                COALESCE(is_eligible_for_live_analytics, -1) AS is_eligible_for_live_analytics,
                COALESCE(is_eligible_for_backtest, -1) AS is_eligible_for_backtest,
                COALESCE(is_eligible_for_training, -1) AS is_eligible_for_training,
                COUNT(*) AS count,
                MIN(trading_date) AS min_date,
                MAX(trading_date) AS max_date
            FROM ohlcv_daily
            GROUP BY 1, 2, 3, 4, 5, 6, 7, 8
            ORDER BY count DESC
            """
        ).fetchall()

        series_rows = conn.execute(
            "SELECT COALESCE(series, '<NULL>') AS series, COUNT(*) AS count FROM ohlcv_daily GROUP BY 1 ORDER BY 2 DESC"
        ).fetchall()

        # Policy conflict checks (read-only)
        conflicts: Dict[str, int] = {
            "vendor_labeled_final_settled": conn.execute(
                """
                SELECT COUNT(*) FROM ohlcv_daily
                WHERE LOWER(COALESCE(source, '')) LIKE '%yfinance%'
                  AND data_status = 'final_settled'
                """
            ).fetchone()[0],
            "vendor_eligible_for_backtest_or_training": conn.execute(
                """
                SELECT COUNT(*) FROM ohlcv_daily
                WHERE (LOWER(COALESCE(source, '')) LIKE '%yfinance%' OR source = 'exchange_eod')
                  AND (COALESCE(is_eligible_for_backtest, 0) = 1 OR COALESCE(is_eligible_for_training, 0) = 1)
                """
            ).fetchone()[0],
            "exchange_eod_mislabeled_official": conn.execute(
                """
                SELECT COUNT(*) FROM ohlcv_daily
                WHERE source = 'exchange_eod'
                  AND provenance_class = 'EXCHANGE_OFFICIAL'
                """
            ).fetchone()[0],
            "vendor_adjusted_eligible_for_analytics": conn.execute(
                """
                SELECT COUNT(*) FROM ohlcv_daily
                WHERE price_basis = 'VENDOR_ADJUSTED'
                  AND (COALESCE(is_eligible_for_live_analytics, 0) = 1
                       OR COALESCE(is_eligible_for_backtest, 0) = 1
                       OR COALESCE(is_eligible_for_training, 0) = 1)
                """
            ).fetchone()[0],
            "synthetic_marked_eligible": conn.execute(
                """
                SELECT COUNT(*) FROM ohlcv_daily
                WHERE COALESCE(is_synthetic, 0) = 1
                  AND (COALESCE(is_eligible_for_live_analytics, 0) = 1
                       OR COALESCE(is_eligible_for_backtest, 0) = 1
                       OR COALESCE(is_eligible_for_training, 0) = 1)
                """
            ).fetchone()[0],
            "invalid_ohlc_bars_not_quarantined": conn.execute(
                """
                SELECT COUNT(*) FROM ohlcv_daily
                WHERE (open <= 0 OR high <= 0 OR low <= 0 OR close <= 0
                       OR high < MAX(open, close) OR low > MIN(open, close))
                  AND COALESCE(data_status, '') != 'QUARANTINED'
                """
            ).fetchone()[0],
            "non_eq_series_rows": conn.execute(
                "SELECT COUNT(*) FROM ohlcv_daily WHERE COALESCE(series, '') != 'EQ'"
            ).fetchone()[0],
        }

        return {
            "mode": "read_only_dry_run",
            "database": str(db_path),
            "total_rows": total_row["cnt"],
            "date_range": {"min": total_row["min_dt"], "max": total_row["max_dt"]},
            "series_counts": {r["series"]: r["count"] for r in series_rows},
            "distribution": [dict(r) for r in dist_rows],
            "conflicts": conflicts,
            "total_conflict_flags": sum(conflicts.values()),
        }
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Read-only market data reconciliation report (ADR-0002/0003/0012).")
    parser.add_argument("--db", default="data/market_lab.db", help="Path to SQLite DB (opened read-only).")
    parser.add_argument("--dry-run", action="store_true", default=True, help="Report-only mode (always read-only).")
    parser.add_argument("--json", action="store_true", help="Output JSON instead of human-readable summary.")
    args = parser.parse_args()

    report = reconcile_database(Path(args.db))
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"[RECONCILE DRY-RUN] DB={report['database']} rows={report['total_rows']} range={report['date_range']}")
        print(f"Series: {report['series_counts']}")
        print("\nConflicts:")
        for k, v in report["conflicts"].items():
            print(f"  - {k}: {v}")
        print("\nTop Distributions:")
        for r in report["distribution"][:12]:
            print(
                f"  {r['source']} | {r['provenance_class']} | {r['price_basis']} | "
                f"{r['data_status']} | synth={r['is_synthetic']} | "
                f"elig=({r['is_eligible_for_live_analytics']},{r['is_eligible_for_backtest']},{r['is_eligible_for_training']}) | "
                f"cnt={r['count']} ({r['min_date']}..{r['max_date']})"
            )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
