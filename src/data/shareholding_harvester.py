"""
src/data/shareholding_harvester.py
A-13 Exchange-Official NSE Shareholding Pattern Harvester & PIT Persistence.

Fetches quarterly shareholding disclosures from NSE India's corporate filings API:
  https://www.nseindia.com/api/corporate-share-holdings-master?index=equities&symbol=<SYM>
with session-cookie warm-up, exponential backoff, strict offline guard,
point-in-time `eligible_from_date` derivation (exact NSE `broadcastDate` / submission date,
or conservative retrieval-date floor when publication date is absent — never fabricating
a 21-day deadline for late/undated filings), percentage range validation [0, 100], and
atomic `write_transaction()` persistence into `shareholding_patterns`.
"""

from __future__ import annotations

import logging
import random
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx
import pandas as pd

from src.api.utils import DATABASE_PATH, get_database_manager
from src.config import is_network_allowed
from src.storage.database import DatabaseManager

logger = logging.getLogger("MIL.ShareholdingHarvester")

NSE_HOME_URL = "https://www.nseindia.com"
NSE_SHAREHOLDING_URL = "https://www.nseindia.com/api/corporate-share-holdings-master"

NSE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nseindia.com/companies-listing/corporate-filings-shareholding-pattern",
}


def _safe_pct(val: Any) -> Optional[float]:
    """Parses percentage string/float and validates [0.0, 100.0]."""
    if val is None or val == "" or str(val).strip() in ("-", "NA", "null", "None"):
        return None
    try:
        num = float(str(val).replace("%", "").replace(",", "").strip())
    except (ValueError, TypeError):
        return None
    if not (0.0 <= num <= 100.0):
        return None
    return round(num, 2)


def _parse_iso_date(raw_dt: Any) -> Optional[str]:
    if not raw_dt or str(raw_dt).strip() in ("-", "", "null", "None"):
        return None
    try:
        dt = pd.to_datetime(str(raw_dt).strip(), dayfirst=True, errors="coerce")
        if pd.isna(dt):
            dt = pd.to_datetime(str(raw_dt).strip(), errors="coerce")
        if pd.isna(dt):
            return None
        return dt.strftime("%Y-%m-%d")
    except Exception:
        return None


def parse_nse_shareholding_payload(
    symbol: str,
    payload: Any,
    retrieval_timestamp: Optional[str] = None,
    require_publication_date: bool = False,
) -> List[Dict[str, Any]]:
    """
    Normalizes NSE `corporate-share-holdings-master` JSON payload into canonical
    `shareholding_patterns` records. Rejects malformed dates or out-of-range percentages.

    PIT Safety Rule:
    - Uses NSE's explicit `broadcastDate` (or `broadcast_Date` / `submissionDate` /
      `filing_date` / `creation_Date`) whenever present and >= `period_end_date`.
    - When publication/broadcast date is missing or earlier than `period_end_date`:
      * If `require_publication_date=True`, the record is rejected (fail-closed).
      * Otherwise, `eligible_from_date` is floored at `max(retrieval_date, period_end_date)`
        so late or undated filings never back-date into historical backtests.
    """
    if not isinstance(payload, list):
        return []

    sym = str(symbol).strip().upper()
    now_iso = retrieval_timestamp or datetime.now(timezone.utc).isoformat()
    retrieval_date = now_iso[:10]
    by_period: Dict[str, Dict[str, Any]] = {}

    for item in payload:
        if not isinstance(item, dict):
            continue

        period_end = _parse_iso_date(
            item.get("date") or item.get("period_end_date") or item.get("toDate")
        )
        if not period_end:
            continue

        # Prefer NSE's actual `broadcastDate` field (plus legacy aliases); never fabricate 21d lag.
        publication_date = _parse_iso_date(
            item.get("broadcastDate")
            or item.get("broadcast_Date")
            or item.get("submissionDate")
            or item.get("filing_date")
            or item.get("creation_Date")
        )
        if publication_date and publication_date >= period_end:
            eligible_from = publication_date
        elif require_publication_date:
            continue
        else:
            eligible_from = max(retrieval_date, period_end)

        promoter_pct = _safe_pct(
            item.get("pr_and_prgrp") if item.get("pr_and_prgrp") is not None else item.get("promoter_pct")
        )
        fii_pct = _safe_pct(
            item.get("fii")
            if item.get("fii") is not None
            else (item.get("fpi") if item.get("fpi") is not None else item.get("fii_pct"))
        )
        dii_pct = _safe_pct(
            item.get("dii")
            if item.get("dii") is not None
            else (item.get("mf") if item.get("mf") is not None else item.get("dii_pct"))
        )
        pledge_pct = _safe_pct(
            item.get("pledged_pr")
            if item.get("pledged_pr") is not None
            else (item.get("encum_per") if item.get("encum_per") is not None else item.get("promoter_pledge_pct"))
        )

        # At least promoter or institutional ownership must be validly reported
        if promoter_pct is None and fii_pct is None and dii_pct is None:
            continue

        by_period[period_end] = {
            "symbol": sym,
            "period_end_date": period_end,
            "eligible_from_date": eligible_from,
            "promoter_pct": promoter_pct if promoter_pct is not None else 0.0,
            "fii_pct": fii_pct if fii_pct is not None else 0.0,
            "dii_pct": dii_pct if dii_pct is not None else 0.0,
            "promoter_pledge_pct": pledge_pct if pledge_pct is not None else 0.0,
            "source": "NSE_SHAREHOLDING_OFFICIAL",
            "retrieval_timestamp": now_iso,
        }

    return [by_period[k] for k in sorted(by_period.keys())]


class NSEShareholdingHarvester:
    """
    Exchange-official NSE Shareholding Pattern harvester with session cookie warm-up,
    exponential backoff, offline fail-closed guard, and atomic SQLite persistence.
    """

    def __init__(self, db: Optional[DatabaseManager] = None, timeout: float = 15.0):
        self.db = db or get_database_manager(DATABASE_PATH)
        self.timeout = timeout

    def fetch_symbol_shareholding(
        self,
        symbol: str,
        client: Optional[httpx.Client] = None,
        max_retries: int = 3,
        require_publication_date: bool = False,
    ) -> List[Dict[str, Any]]:
        if not is_network_allowed():
            raise RuntimeError("Network access disabled: offline_mode is enabled in settings.json.")

        sym = str(symbol).strip().upper()
        owns_client = client is None
        http = client or httpx.Client(headers=NSE_HEADERS, timeout=self.timeout, follow_redirects=True)
        try:
            if owns_client:
                try:
                    http.get(NSE_HOME_URL)
                except Exception as warm_err:
                    logger.debug(f"[{sym}] NSE warm-up notice: {warm_err}")

            last_err: Optional[Exception] = None
            for attempt in range(max_retries):
                try:
                    resp = http.get(
                        NSE_SHAREHOLDING_URL,
                        params={"index": "equities", "symbol": sym},
                    )
                    if resp.status_code == 200:
                        data = resp.json()
                        return parse_nse_shareholding_payload(
                            sym,
                            data,
                            require_publication_date=require_publication_date,
                        )
                    if resp.status_code in (401, 403, 429, 500, 502, 503):
                        last_err = RuntimeError(f"NSE Shareholding HTTP {resp.status_code} for {sym}")
                        if attempt < max_retries - 1:
                            if owns_client and resp.status_code in (401, 403):
                                try:
                                    http.get(NSE_HOME_URL)
                                except Exception:
                                    pass
                            time.sleep(0.5 * (2 ** attempt) + random.uniform(0.0, 0.2))
                            continue
                    else:
                        raise RuntimeError(f"Unexpected HTTP {resp.status_code} for {sym}")
                except ValueError as json_err:
                    raise RuntimeError(f"Malformed NSE Shareholding JSON for {sym}: {json_err}") from json_err
                except httpx.HTTPError as net_err:
                    last_err = net_err
                    if attempt < max_retries - 1:
                        time.sleep(0.5 * (2 ** attempt))
                        continue
            if last_err is not None:
                raise RuntimeError(str(last_err))
            return []
        finally:
            if owns_client:
                http.close()

    def persist_records(self, records: List[Dict[str, Any]]) -> int:
        """Atomically upserts canonical shareholding records into `shareholding_patterns`."""
        if not records:
            return 0
        sql = """
            INSERT INTO shareholding_patterns (
                symbol, period_end_date, eligible_from_date,
                promoter_pct, fii_pct, dii_pct, promoter_pledge_pct,
                source, retrieval_timestamp
            ) VALUES (
                :symbol, :period_end_date, :eligible_from_date,
                :promoter_pct, :fii_pct, :dii_pct, :promoter_pledge_pct,
                :source, :retrieval_timestamp
            )
            ON CONFLICT(symbol, period_end_date) DO UPDATE SET
                eligible_from_date = excluded.eligible_from_date,
                promoter_pct = excluded.promoter_pct,
                fii_pct = excluded.fii_pct,
                dii_pct = excluded.dii_pct,
                promoter_pledge_pct = excluded.promoter_pledge_pct,
                source = excluded.source,
                retrieval_timestamp = excluded.retrieval_timestamp
            WHERE COALESCE(shareholding_patterns.source, '') != 'NSE_SHAREHOLDING_OFFICIAL'
               OR excluded.source = 'NSE_SHAREHOLDING_OFFICIAL';
        """
        with self.db.write_transaction() as conn:
            conn.executemany(sql, records)
        return len(records)

    def harvest_symbol(
        self,
        symbol: str,
        client: Optional[httpx.Client] = None,
        require_publication_date: bool = False,
    ) -> Dict[str, Any]:
        records = self.fetch_symbol_shareholding(
            symbol,
            client=client,
            require_publication_date=require_publication_date,
        )
        persisted = self.persist_records(records)
        return {
            "symbol": str(symbol).strip().upper(),
            "records_parsed": len(records),
            "records_persisted": persisted,
            "source": "NSE_SHAREHOLDING_OFFICIAL",
        }

    def harvest_batch(
        self,
        symbols: List[str],
        client: Optional[httpx.Client] = None,
        require_publication_date: bool = False,
    ) -> Dict[str, Any]:
        """Harvests shareholding patterns for a symbol list with per-symbol gap/error reporting."""
        if not is_network_allowed():
            raise RuntimeError("Network access disabled: offline_mode is enabled in settings.json.")

        total_persisted = 0
        succeeded: List[str] = []
        empty_gaps: List[str] = []
        failed: Dict[str, str] = {}

        owns_client = client is None
        http = client or httpx.Client(headers=NSE_HEADERS, timeout=self.timeout, follow_redirects=True)
        try:
            if owns_client:
                try:
                    http.get(NSE_HOME_URL)
                except Exception:
                    pass
            for raw_sym in symbols:
                sym = str(raw_sym).strip().upper()
                if not sym:
                    continue
                try:
                    res = self.harvest_symbol(
                        sym,
                        client=http,
                        require_publication_date=require_publication_date,
                    )
                    total_persisted += int(res["records_persisted"])
                    if res["records_parsed"] == 0:
                        empty_gaps.append(sym)
                    else:
                        succeeded.append(sym)
                except Exception as exc:
                    failed[sym] = str(exc)
        finally:
            if owns_client:
                http.close()

        return {
            "requested": len([s for s in symbols if str(s).strip()]),
            "succeeded": len(succeeded),
            "empty_gaps": empty_gaps,
            "failed": failed,
            "total_persisted": total_persisted,
        }

    def audit_shareholding_coverage(self, reference_date: Optional[str] = None) -> Dict[str, Any]:
        """Read-only gap audit comparing active `securities_master` equities vs `shareholding_patterns`."""
        ref_dt = reference_date or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        with self.db.get_readonly_connection() as conn:
            active_syms = [
                r[0]
                for r in conn.execute(
                    "SELECT symbol FROM securities_master WHERE COALESCE(is_active, 1) = 1 ORDER BY symbol"
                ).fetchall()
            ]
            latest_rows = conn.execute(
                """
                SELECT symbol, MAX(period_end_date) AS max_period, COUNT(*) AS cnt
                FROM shareholding_patterns
                GROUP BY symbol
                """
            ).fetchall()

        by_sym = {str(r[0]): (str(r[1]), int(r[2])) for r in latest_rows}
        missing_symbols = [s for s in active_syms if s not in by_sym]
        stale_symbols = []
        ref_ts = pd.Timestamp(ref_dt)
        for s in active_syms:
            if s in by_sym:
                age_days = int((ref_ts - pd.Timestamp(by_sym[s][0])).days)
                if age_days > 120:
                    stale_symbols.append({"symbol": s, "latest_period": by_sym[s][0], "age_days": age_days})

        return {
            "reference_date": ref_dt,
            "active_symbols": len(active_syms),
            "covered_symbols": len(active_syms) - len(missing_symbols),
            "missing_count": len(missing_symbols),
            "missing_symbols_sample": missing_symbols[:20],
            "stale_count": len(stale_symbols),
            "stale_symbols_sample": stale_symbols[:20],
        }
