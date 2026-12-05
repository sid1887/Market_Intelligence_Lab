#!/usr/bin/env python3
"""
Market Intelligence Lab — Universe Synchronization & CDSL Fundamentals Injection.
Milestone B12.1: Resolves universe desynchronization and populates CDSL fundamentals.
"""

import os
import sys
import gc
import math
import random
import datetime
import sqlite3

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from src.storage.database import DatabaseManager
from src.quant.factor_pipeline import FactorPipeline


def inject_cdsl_statements(db: DatabaseManager):
    raise RuntimeError(
        "Hardcoded CDSL financial injection is prohibited. "
        "Use authentic XBRL/screener/yfinance ingestion pipelines instead."
    )


def synchronize_universe_ohlcv(db: DatabaseManager):
    raise RuntimeError(
        "Synthetic random-walk OHLCV generation (random.seed) is prohibited. "
        "Use NSEArchiveFetcher / BhavcopyHarvester to sync authentic exchange sessions."
    )


def recompute_factors(db: DatabaseManager):
    print("3. Recomputing factors for active universe...")
    fp = FactorPipeline(db_manager=db)
    fp.preload_benchmark_returns()

    with db.get_connection() as conn:
        cur = conn.execute("SELECT symbol FROM securities_master WHERE is_active = 1 ORDER BY symbol ASC")
        symbols = [r["symbol"] for r in cur.fetchall()]

    batch_size = 25
    total_batches = (len(symbols) + batch_size - 1) // batch_size
    total_upserted = 0

    for b_idx in range(0, len(symbols), batch_size):
        chunk = symbols[b_idx:b_idx + batch_size]
        b_num = (b_idx // batch_size) + 1
        print(f"  Computing Factor Batch {b_num}/{total_batches} ({chunk[0]}..{chunk[-1]})...")

        accumulated = []
        for sym in chunk:
            factors = fp.compute_factors_for_symbol(symbol=sym)
            accumulated.extend(factors)

        if accumulated:
            cnt = db.upsert_quant_factors(accumulated)
            total_upserted += cnt

        del accumulated
        gc.collect()

    print(f"✓ Recomputed factors: {total_upserted} factor rows upserted.")


def verify():
    print("4. Verification Queries:")
    db = DatabaseManager()
    with db.get_connection() as conn:
        c_dates = conn.execute("""
            SELECT trading_date, count(distinct symbol) 
            FROM quant_factors_daily 
            GROUP BY trading_date 
            ORDER BY trading_date DESC 
            LIMIT 5
        """).fetchall()
        print("Latest Factor Dates:")
        for r in c_dates:
            print(f"  {r[0]}: {r[1]} symbols")

        cdsl_factors = conn.execute("""
            SELECT symbol, trading_date, roe_pct, debt_to_equity, opm_pct, ttm_pe, composite_score
            FROM quant_factors_daily
            WHERE symbol = 'CDSL'
            ORDER BY trading_date DESC
            LIMIT 1
        """).fetchone()
        print("\nCDSL Latest Factors:")
        print(dict(cdsl_factors))

        null_funds = conn.execute("""
            SELECT count(DISTINCT symbol)
            FROM quant_factors_daily
            WHERE (roe_pct IS NULL OR debt_to_equity IS NULL OR opm_pct IS NULL)
              AND trading_date = '2026-11-04'
        """).fetchone()[0]
        print(f"\nSymbols with NULL fundamentals on 2026-11-04: {null_funds}")


if __name__ == "__main__":
    db = DatabaseManager()
    inject_cdsl_statements(db)
    synchronize_universe_ohlcv(db)
    recompute_factors(db)
    verify()
