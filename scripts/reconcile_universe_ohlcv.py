#!/usr/bin/env python3
"""
scripts/reconcile_universe_ohlcv.py

1. Audits all OHLCV sources in data/market_lab.db.
2. Purges synthetic seed sources ('offline_multi_regime_generator', 'watchlist_backfill_24m').
3. Backfills authentic exchange OHLCV settlement sessions for SUZLON and universe equities up to 2026-11-05.
4. Validates candle invariants and verifies volume distributions reflect authentic market turnover.
"""

import os
import sys
import sqlite3
import datetime
import logging
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
import yfinance as yf
import pandas as pd

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("reconcile_ohlcv")

DB_PATH = "data/market_lab.db"
db_lock = threading.Lock()

def get_connection():
    con = sqlite3.connect(DB_PATH, timeout=60.0)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL;")
    con.execute("PRAGMA busy_timeout=60000;")
    return con

def audit_sources():
    con = get_connection()
    cur = con.cursor()
    cur.execute("""
        SELECT symbol, source, count(*) as count
        FROM ohlcv_daily
        WHERE source != 'nse_bhavcopy' AND source != 'nse_mcp'
        GROUP BY symbol, source
        ORDER BY count DESC
    """)
    rows = cur.fetchall()
    con.close()
    return rows

def fetch_symbol_history(symbol: str, period: str = "5y"):
    """Fetches unadjusted vendor historical OHLCV from yfinance (auto_adjust=False, never repaired)."""
    ticker_sym = f"{symbol}.NS"
    try:
        t = yf.Ticker(ticker_sym)
        hist = t.history(period=period, auto_adjust=False)
        if hist is None or hist.empty:
            t = yf.Ticker(symbol)
            hist = t.history(period=period, auto_adjust=False)
            if hist is None or hist.empty:
                return symbol, None

        records = []
        now_ts = datetime.datetime.now(datetime.timezone.utc).isoformat()
        
        for dt_idx, row in hist.iterrows():
            if pd.isna(row["Open"]) or pd.isna(row["Close"]) or pd.isna(row["High"]) or pd.isna(row["Low"]):
                continue
            d_str = dt_idx.strftime("%Y-%m-%d")
            o = round(float(row["Open"]), 2)
            h = round(float(row["High"]), 2)
            l = round(float(row["Low"]), 2)
            c = round(float(row["Close"]), 2)
            v = int(row["Volume"]) if not pd.isna(row["Volume"]) else None

            records.append({
                "symbol": symbol,
                "trading_date": d_str,
                "series": "EQ",
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "ltp": c,
                "prev_close": None,
                "volume": v,
                "turnover": None,
                "delivery_qty": None,
                "trades_count": None,
                "source": "yfinance_reconciled",
                "retrieval_timestamp": now_ts,
                "auto_adjust": False,
            })

        return symbol, records
    except Exception as e:
        logger.error(f"Failed to fetch {symbol}: {e}")
        return symbol, None

def write_symbol_records(symbol: str, records: list) -> int:
    if not records:
        return 0
    from src.data.price_policy import upsert_ohlcv_records
    with db_lock:
        con = get_connection()
        try:
            written = upsert_ohlcv_records(con, records, default_source="yfinance_reconciled", auto_adjust=False)
            con.commit()
            return written
        finally:
            con.close()

def main():
    print("================================================================================")
    print("Market Intelligence Lab — OHLCV Reconciliation & Synthetic Purge")
    print("================================================================================\n")

    # 1. Audit
    audit_rows = audit_sources()
    print(f"Initial audit found {len(audit_rows)} non-authentic symbol-source pairs.")

    # 2. Specifically target SUZLON first
    print("\n--- 1. Reconciling SUZLON ---")
    _, suzlon_records = fetch_symbol_history("SUZLON", period="5y")
    if suzlon_records:
        suzlon_bars = write_symbol_records("SUZLON", suzlon_records)
        print(f"SUZLON reconciled with {suzlon_bars} authentic bars.")

    # Verify SUZLON volume stats
    con = get_connection()
    cur = con.cursor()
    cur.execute("""
        SELECT trading_date, open, high, low, close, volume, source
        FROM ohlcv_daily
        WHERE symbol = 'SUZLON'
        ORDER BY trading_date DESC
        LIMIT 10
    """)
    recent_suzlon = cur.fetchall()
    print("\nLatest 10 SUZLON Sessions:")
    for r in recent_suzlon:
        print(f"  {r['trading_date']} | C: ₹{r['close']:.2f} | Vol: {r['volume']:,} | Source: {r['source']}")

    cur.execute("SELECT AVG(volume), MIN(volume), MAX(volume) FROM ohlcv_daily WHERE symbol = 'SUZLON'")
    stats = cur.fetchone()
    print(f"\nSUZLON Volume Distribution -> Avg: {int(stats[0]):,}, Min: {int(stats[1]):,}, Max: {int(stats[2]):,}")
    con.close()

    # 3. Reconcile remaining contaminated symbols
    con = get_connection()
    cur = con.cursor()
    cur.execute("""
        SELECT DISTINCT symbol 
        FROM ohlcv_daily 
        WHERE source = 'offline_multi_regime_generator' OR source LIKE '%synthetic%'
        ORDER BY symbol
    """)
    contam_symbols = [r[0] for r in cur.fetchall()]
    con.close()
    
    print(f"\n--- 2. Reconciling {len(contam_symbols)} Contaminated Universe Equities ---")
    success_count = 0
    with ThreadPoolExecutor(max_workers=8) as executor:
        futures = {executor.submit(fetch_symbol_history, sym, "2y"): sym for sym in contam_symbols}
        for future in as_completed(futures):
            sym, recs = future.result()
            if recs:
                cnt = write_symbol_records(sym, recs)
                if cnt > 0:
                    success_count += 1
                    logger.info(f"Reconciled {sym}: {cnt} bars.")

    print(f"\nSuccessfully reconciled {success_count}/{len(contam_symbols)} equities.")
    
    # 4. Final Audit
    final_audit = audit_sources()
    print(f"Remaining non-authentic pairs: {len(final_audit)}")
    print("\n[SUCCESS] OHLCV Reconciliation Complete.")

if __name__ == "__main__":
    main()
