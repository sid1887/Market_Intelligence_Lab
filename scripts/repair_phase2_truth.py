#!/usr/bin/env python3
"""
scripts/repair_phase2_truth.py
Phase 2 Live-DB Truth Repair & Reconciliation:
  1. Fixes KOTAKBANK 2026-01-14 split multiplier (0.1 -> 0.2, 5:1).
  2. Re-tags fabricated nsearchives.nseindia.com URLs honestly as unverified/yfinance.
  3. Removes SECTOR_IMPUTED_MEDIAN dummy financial rows & (20.7, 0.52, 22.82) triplet leakage.
  4. Recomputes quant_factors_daily for symbols with stale split jumps (|ret_1d| > 0.65) or vol > 2.0.
  5. Rebuilds screener_latest_mv, runs comprehensive EOD truth audit, and exports cloud snapshot.
"""
from __future__ import annotations

import os
import sqlite3
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from src.quant.eod_truth_auditor import run_comprehensive_eod_audit
from src.quant.factor_pipeline import FactorPipeline
from src.quant.universe_maintenance import materialize_screener_mv
from src.storage.cloud_snapshot import export_cloud_snapshot
from src.storage.database import DatabaseManager


def main() -> int:
    db = DatabaseManager()
    with db.get_connection() as conn:
        qf_cols = {r[1] for r in conn.execute("PRAGMA table_info(quant_factors_daily)").fetchall()}
        if "is_volume_spike_ratio" not in qf_cols:
            conn.execute("ALTER TABLE quant_factors_daily ADD COLUMN is_volume_spike_ratio INTEGER NOT NULL DEFAULT 0;")
            conn.execute("UPDATE quant_factors_daily SET is_volume_spike_ratio = CASE WHEN COALESCE(volume_ratio_20d, 0) >= 2.5 THEN 1 ELSE 0 END;")
        if "is_volume_spike_zscore" not in qf_cols:
            conn.execute("ALTER TABLE quant_factors_daily ADD COLUMN is_volume_spike_zscore INTEGER NOT NULL DEFAULT 0;")
            conn.execute("UPDATE quant_factors_daily SET is_volume_spike_zscore = CASE WHEN COALESCE(volume_zscore_50d, 0) >= 2.5 THEN 1 ELSE 0 END;")
        conn.commit()

        before = run_comprehensive_eod_audit(conn)
        print("BEFORE AUDIT:", before)

        # 1. Fix KOTAKBANK 2026-01-14 split multiplier (5:1 -> 0.2, not 0.1)
        c_kotak = conn.execute(
            """
            UPDATE corporate_action_adjustments
            SET ratio_from = 5.0, ratio_to = 1.0, split_multiplier = 0.2
            WHERE symbol = 'KOTAKBANK' AND ex_date = '2026-01-14' AND action_type = 'SPLIT'
            """
        ).rowcount
        print(f"1. Fixed KOTAKBANK 2026-01-14 split rows: {c_kotak}")

        # 1b. Quarantine isolated INTERNAL_SYNC corrupt spike on RELIANCE 2026-11-24
        c_rel = conn.execute(
            """
            UPDATE ohlcv_daily
            SET is_eligible_for_live_analytics = 0,
                is_eligible_for_backtest = 0,
                is_eligible_for_training = 0,
                data_status = 'QUARANTINED'
            WHERE symbol = 'RELIANCE' AND trading_date = '2026-11-24' AND source = 'INTERNAL_SYNC'
            """
        ).rowcount
        if c_rel:
            print(f"1b. Quarantined RELIANCE INTERNAL_SYNC spike rows: {c_rel}")

        # 2. Honest provenance for yfinance-derived statements that had fake nsearchives URLs
        c_fsq = conn.execute(
            """
            UPDATE financial_statements_quarterly
            SET source_url = NULL, is_audited = 0
            WHERE source_url LIKE '%nsearchives.nseindia.com%'
            """
        ).rowcount
        c_cfs = conn.execute(
            """
            UPDATE company_financial_statements
            SET source_url = NULL,
                audit_status = 'UNAUDITED',
                source = 'yfinance_fundamentals',
                verification_status = 'UNVERIFIED'
            WHERE source_url LIKE '%nsearchives.nseindia.com%'
            """
        ).rowcount
        print(f"2. Re-tagged fake nsearchives URLs: fsq={c_fsq}, cfs={c_cfs}")

        # 3. Quarantine SECTOR_IMPUTED_MEDIAN financial rows & (20.7, 0.52, 22.82) triplet
        c_fsa_imp = conn.execute(
            "DELETE FROM financial_statements_annual WHERE source_url = 'SECTOR_IMPUTED_MEDIAN'"
        ).rowcount
        c_fsq_imp = conn.execute(
            "DELETE FROM financial_statements_quarterly WHERE source_url = 'SECTOR_IMPUTED_MEDIAN'"
        ).rowcount
        c_qf_imp = conn.execute(
            """
            UPDATE quant_factors_daily
            SET roe_pct = NULL, debt_to_equity = NULL, opm_pct = NULL
            WHERE ROUND(roe_pct, 2) = 20.7
              AND ROUND(debt_to_equity, 2) = 0.52
              AND ROUND(opm_pct, 2) = 22.82
            """
        ).rowcount
        print(f"3. Removed imputed dummy rows: fsa={c_fsa_imp}, fsq={c_fsq_imp}, qf_cleared={c_qf_imp}")

        # 4. Identify symbols with corrupted ret_1d or vol_20d > 2.0
        bad_syms = [
            r[0]
            for r in conn.execute(
                """
                SELECT DISTINCT symbol FROM quant_factors_daily
                WHERE ABS(ret_1d) > 0.65
                   OR COALESCE(vol_20d_annualized, volatility_annualized, 0) > 2.0
                ORDER BY symbol
                """
            ).fetchall()
        ]
        conn.commit()

    print(f"4. Recomputing quant_factors_daily for {len(bad_syms)} symbols with return/vol anomalies...")
    if bad_syms:
        fp = FactorPipeline(db_manager=db)
        fp.preload_benchmark_returns()
        recomputed = []
        for idx, sym in enumerate(bad_syms, 1):
            rows = fp.compute_factors_for_symbol(symbol=sym)
            if rows:
                recomputed.extend(rows)
            if idx % 25 == 0 or idx == len(bad_syms):
                if recomputed:
                    db.upsert_quant_factors(recomputed)
                    recomputed.clear()
                print(f"   Processed {idx}/{len(bad_syms)} symbols...")

    # 5. Rebuild screener_latest_mv cleanly
    mv_res = materialize_screener_mv(db)
    print("5. Rebuilt screener_latest_mv:", mv_res)

    # 6. Post-repair EOD Truth Audit
    with db.get_connection() as conn:
        after = run_comprehensive_eod_audit(conn)
        print("AFTER AUDIT:", after)

    # 7. Export compact cloud snapshot
    snap_path = export_cloud_snapshot(db)
    snap_mb = os.path.getsize(snap_path) / (1024 * 1024)
    print(f"7. Exported cloud snapshot: {snap_path} ({snap_mb:.2f} MB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
