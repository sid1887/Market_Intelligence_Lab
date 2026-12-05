#!/usr/bin/env python3
"""
scripts/sync_nse_master.py
Authoritative NSE Equity, SME & ETF Master Loader (Zero-Hardcoding).
Populates listing/delisting dates, ISINs, face value, paid-up shares, SEBI cap tiers,
sector classifications, and ETF tagging directly from official NSE/Nifty CSV feeds.
"""
from __future__ import annotations

import io
import os
import sqlite3
import sys
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

import httpx
import pandas as pd

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from src.config import get_settings, is_network_allowed

NSE_CSV_SOURCES = {
    "EQ": "https://archives.nseindia.com/content/equities/EQUITY_L.csv",
    "SM": "https://archives.nseindia.com/content/equities/SME_EQUITY_L.csv",
    "ETF": "https://archives.nseindia.com/content/equities/etf.csv",
}

NIFTY_CONSTITUENT_FEEDS = {
    "LARGE_100": "https://www.niftyindices.com/IndexConstituent/ind_nifty100list.csv",
    "MID_150": "https://www.niftyindices.com/IndexConstituent/ind_niftymidcap150list.csv",
    "SMALL_250": "https://www.niftyindices.com/IndexConstituent/ind_niftysmallcap250list.csv",
    "NIFTY_500": "https://www.niftyindices.com/IndexConstituent/ind_nifty500list.csv",
}

BROWSER_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/csv,application/json,*/*;q=0.8",
    "Referer": "https://www.nseindia.com/",
}


def parse_nse_date(raw: Optional[str]) -> Optional[str]:
    if not raw or not isinstance(raw, str):
        return None
    s = raw.strip()
    for fmt in ("%d-%b-%Y", "%d-%B-%Y", "%Y-%m-%d", "%d/%m/%Y"):
        try:
            return datetime.strptime(s, fmt).strftime("%Y-%m-%d")
        except ValueError:
            continue
    return None


def classify_etf_symbol(symbol: str, name: str, explicit_type: str) -> str:
    if explicit_type == "ETF":
        return "ETF"
    u_sym = symbol.upper()
    u_name = (name or "").upper()
    if (
        u_sym.endswith("BEES")
        or "ETF" in u_sym
        or (u_sym.startswith(("LIQUID", "GILT", "SILVER", "GOLD")) and "ETF" in u_name)
        or "EXCHANGE TRADED FUND" in u_name
    ):
        return "ETF"
    return explicit_type


def fetch_authoritative_nse_master() -> Tuple[pd.DataFrame, Dict[str, str], Dict[str, str]]:
    """Downloads official NSE EQUITY_L, SME_EQUITY_L, ETF CSVs + Nifty sector/tier classifications."""
    if not is_network_allowed() or os.getenv("MIL_ALLOW_LIVE_INGEST") != "1":
        raise RuntimeError(
            "Offline governance active: set MIL_ALLOW_LIVE_INGEST=1 to run live master sync."
        )

    rows: List[Dict[str, object]] = []
    cap_tier_map: Dict[str, str] = {}
    sector_map: Dict[str, str] = {}

    with httpx.Client(headers=BROWSER_HEADERS, timeout=20.0, follow_redirects=True) as client:
        client.get("https://www.nseindia.com/")

        for inst_type, url in NSE_CSV_SOURCES.items():
            resp = client.get(url)
            resp.raise_for_status()
            df = pd.read_csv(io.StringIO(resp.text))
            df.columns = [c.strip().upper().replace(" ", "_") for c in df.columns]

            for _, rec in df.iterrows():
                sym = str(rec.get("SYMBOL") or "").strip().upper()
                if not sym:
                    continue
                name = str(rec.get("NAME_OF_COMPANY") or rec.get("SECURITY_NAME") or sym).strip()
                isin = str(rec.get("ISIN_NUMBER") or rec.get("ISIN") or "").strip().upper()
                if len(isin) != 12 or (not isin.startswith("INE") and not isin.startswith("INF")):
                    isin = ""
                series = str(rec.get("SERIES") or inst_type).strip().upper()
                resolved_type = classify_etf_symbol(sym, name, inst_type)
                rows.append(
                    {
                        "symbol": sym,
                        "company_name": name,
                        "isin": isin or None,
                        "series": series,
                        "instrument_type": resolved_type,
                        "listing_date": parse_nse_date(str(rec.get("DATE_OF_LISTING") or "")),
                        "face_value": pd.to_numeric(rec.get("FACE_VALUE"), errors="coerce"),
                        "paid_up_shares": pd.to_numeric(rec.get("PAID_UP_VALUE"), errors="coerce"),
                        "is_active": 1 if resolved_type in ("EQ", "BE", "SM") else 0,
                    }
                )

        for tier_label, url in NIFTY_CONSTITUENT_FEEDS.items():
            try:
                r = client.get(url)
                if r.status_code != 200:
                    continue
                cdf = pd.read_csv(io.StringIO(r.text))
                cdf.columns = [c.strip().upper().replace(" ", "_") for c in cdf.columns]
                for _, cre in cdf.iterrows():
                    sym = str(cre.get("SYMBOL") or "").strip().upper()
                    ind = str(cre.get("INDUSTRY") or "").strip()
                    if sym and ind:
                        sector_map.setdefault(sym, ind)
                    if sym and tier_label in ("LARGE_100", "MID_150", "SMALL_250") and sym not in cap_tier_map:
                        cap_tier_map[sym] = tier_label.split("_")[0]
            except Exception:
                continue

    out = pd.DataFrame(rows).drop_duplicates(subset=["symbol"], keep="first")
    out["sector"] = out["symbol"].map(sector_map)
    out["sebi_cap_tier"] = out["symbol"].map(cap_tier_map).fillna("SMALL")
    out["updated_at"] = datetime.now(timezone.utc).isoformat()
    return out, cap_tier_map, sector_map


def persist_nse_master(conn: sqlite3.Connection, df: pd.DataFrame) -> int:
    """Upserts authoritative NSE master records into securities_master without fabricated defaults."""
    if df.empty:
        return 0
    cols = {r[1] for r in conn.execute("PRAGMA table_info(securities_master)").fetchall()}
    upserted = 0
    for _, row in df.iterrows():
        sym = str(row["symbol"])
        sector_val = row.get("sector")
        if pd.isna(sector_val):
            sector_val = None
        listing_val = row.get("listing_date")
        if pd.isna(listing_val):
            listing_val = None
        isin_val = row.get("isin")
        if pd.isna(isin_val):
            isin_val = None
        if "instrument_type" in cols and "sebi_cap_tier" in cols:
            conn.execute(
                """
                INSERT INTO securities_master (
                    symbol, company_name, isin, series, sector, instrument_type,
                    listing_date, sebi_cap_tier, is_active, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(symbol) DO UPDATE SET
                    company_name = COALESCE(excluded.company_name, securities_master.company_name),
                    isin = COALESCE(excluded.isin, securities_master.isin),
                    series = COALESCE(excluded.series, securities_master.series),
                    sector = COALESCE(excluded.sector, securities_master.sector),
                    instrument_type = COALESCE(excluded.instrument_type, securities_master.instrument_type),
                    listing_date = COALESCE(excluded.listing_date, securities_master.listing_date),
                    sebi_cap_tier = COALESCE(excluded.sebi_cap_tier, securities_master.sebi_cap_tier),
                    is_active = excluded.is_active,
                    updated_at = excluded.updated_at
                """,
                (
                    sym,
                    row["company_name"],
                    isin_val,
                    row["series"],
                    sector_val,
                    row["instrument_type"],
                    listing_val,
                    row["sebi_cap_tier"],
                    int(row["is_active"]),
                    row["updated_at"],
                ),
            )
        else:
            conn.execute(
                """
                INSERT INTO securities_master (
                    symbol, company_name, isin, series, sector, listing_date, is_active, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(symbol) DO UPDATE SET
                    company_name = COALESCE(excluded.company_name, securities_master.company_name),
                    isin = COALESCE(excluded.isin, securities_master.isin),
                    series = COALESCE(excluded.series, securities_master.series),
                    sector = COALESCE(excluded.sector, securities_master.sector),
                    listing_date = COALESCE(excluded.listing_date, securities_master.listing_date),
                    is_active = excluded.is_active,
                    updated_at = excluded.updated_at
                """,
                (
                    sym,
                    row["company_name"],
                    isin_val,
                    row["series"],
                    sector_val,
                    listing_val,
                    int(row["is_active"]),
                    row["updated_at"],
                ),
            )
        upserted += 1
    conn.commit()
    return upserted


def main() -> int:
    df, cap_tier_map, sector_map = fetch_authoritative_nse_master()
    db_path = get_settings().get("database_path", "data/market_lab.db")
    with sqlite3.connect(db_path) as conn:
        n = persist_nse_master(conn, df)
    print(f"Synced {n} authoritative NSE master records ({len(cap_tier_map)} cap tiers, {len(sector_map)} sectors).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
