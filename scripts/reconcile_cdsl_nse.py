#!/usr/bin/env python3
"""
Reconciles CDSL in data/market_lab.db with authentic NSE historical settlement data
pulled from the official nse-bhavcopy MCP server chunks.
Replaces the offline_multi_regime_generator synthetic sine-wave bars with real prices.
"""

import os
import sys
import json
import sqlite3
import datetime
from pathlib import Path

# Add project root to sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from src.quant.factor_pipeline import FactorPipeline

CHUNK_PATHS = [
    "/home/siddharth/.gemini/antigravity/brain/5991d6e7-21c9-463f-a770-96f847be241e/.system_generated/steps/8567/output.txt",
    "/home/siddharth/.gemini/antigravity/brain/5991d6e7-21c9-463f-a770-96f847be241e/.system_generated/steps/8646/output.txt",
    "/home/siddharth/.gemini/antigravity/brain/5991d6e7-21c9-463f-a770-96f847be241e/.system_generated/steps/8658/output.txt",
    "/home/siddharth/.gemini/antigravity/brain/5991d6e7-21c9-463f-a770-96f847be241e/.system_generated/steps/8662/output.txt",
    "/home/siddharth/.gemini/antigravity/brain/5991d6e7-21c9-463f-a770-96f847be241e/.system_generated/steps/8666/output.txt",
    "/home/siddharth/.gemini/antigravity/brain/5991d6e7-21c9-463f-a770-96f847be241e/.system_generated/steps/8670/output.txt",
    "/home/siddharth/.gemini/antigravity/brain/5991d6e7-21c9-463f-a770-96f847be241e/.system_generated/steps/8674/output.txt",
    "/home/siddharth/.gemini/antigravity/brain/5991d6e7-21c9-463f-a770-96f847be241e/.system_generated/steps/8678/output.txt",
]

def main():
    print("=== Reconciling CDSL with Authentic NSE Settlement Data ===")
    
    # 1. Collect all bars
    all_bars = {}
    for p in CHUNK_PATHS:
        if not os.path.exists(p):
            print(f"Warning: file {p} does not exist")
            continue
        with open(p, "r", encoding="utf-8") as f:
            chunk = json.load(f)
        data = chunk.get("data", [])
        for item in data:
            d = item.get("date")
            if d:
                all_bars[d] = item

    sorted_dates = sorted(all_bars.keys())
    print(f"Loaded {len(sorted_dates)} unique daily sessions from {sorted_dates[0]} to {sorted_dates[-1]}")

    # 2. Validate Candle Invariants
    invalid_count = 0
    clean_records = []
    now_ts = datetime.datetime.now(datetime.timezone.utc).isoformat()
    
    for d in sorted_dates:
        bar = all_bars[d]
        o = float(bar["open"])
        h = float(bar["high"])
        l = float(bar["low"])
        c = float(bar["close"])
        v = int(bar["volume"])
        ltp = float(bar["ltp"]) if bar.get("ltp") is not None else None
        prev_close = float(bar["prevClose"]) if bar.get("prevClose") is not None else None

        clean_records.append({
            "symbol": "CDSL",
            "trading_date": d,
            "series": "EQ",
            "open": o,
            "high": h,
            "low": l,
            "close": c,
            "ltp": ltp,
            "prev_close": prev_close,
            "volume": v,
            "turnover": float(bar["totalTradedValue"]) if bar.get("totalTradedValue") is not None else None,
            "delivery_qty": int(bar["deliveryQty"]) if bar.get("deliveryQty") is not None else None,
            "trades_count": int(bar["totalTrades"]) if bar.get("totalTrades") is not None else None,
            "source": "nse_mcp",
            "retrieval_timestamp": now_ts,
            "auto_adjust": False,
        })

    print(f"Records prepared for policy upsert: {len(clean_records)}")

    # 3. Update Database via canonical policy (quarantines invalid bars, never fabricates or repairs)
    from src.data.price_policy import upsert_ohlcv_records
    db_path = "data/market_lab.db"
    con = sqlite3.connect(db_path)
    cur = con.cursor()
    written = upsert_ohlcv_records(con, clean_records, default_source="nse_mcp", auto_adjust=False)
    con.commit()
    print(f"Upserted {written} authentic NSE records for CDSL into ohlcv_daily.")

    # 4. Check CDSL in securities_master
    cur.execute("SELECT symbol, is_active FROM securities_master WHERE symbol = 'CDSL'")
    row = cur.fetchone()
    if row:
        cur.execute("UPDATE securities_master SET is_active = 1 WHERE symbol = 'CDSL'")
        con.commit()
        print("Ensured CDSL has is_active = 1 in securities_master.")
    else:
        cur.execute("""
            INSERT INTO securities_master (
                symbol, series, isin, company_name, industry, sector, macro_sector, is_active
            ) VALUES (
                'CDSL', 'EQ', 'INE736A01011', 'Central Depository Services (India) Ltd',
                'Capital Markets', 'Financial Services', 'Financial Services', 1
            )
        """)
        con.commit()
        print("Inserted CDSL into securities_master with is_active = 1.")

    # 5. Recompute Factors for CDSL
    print("Recomputing factor metrics for CDSL across historical horizon...")
    from src.storage.database import DatabaseManager
    db_mgr = DatabaseManager(db_path=db_path)
    pipeline = FactorPipeline(db_manager=db_mgr)
    f_count = pipeline.compute_factors_for_symbol("CDSL")
    print(f"Factor calculation complete: {f_count} rows populated in quant_factors_daily for CDSL.")

    # 6. Verify result
    cur.execute("""
        SELECT trading_date, open, high, low, close, volume, source
        FROM ohlcv_daily WHERE symbol = 'CDSL' ORDER BY trading_date DESC LIMIT 5
    """)
    print("\nLatest 5 authentic CDSL bars in database:")
    for r in cur.fetchall():
        print(" ", r)

    con.close()
    print("\nCDSL Reconciled Successfully!")

if __name__ == "__main__":
    main()
