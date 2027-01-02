"""
src/data/domain_pipeline.py

Idempotent, resumable, rate-limited, and durable domain ingestion pipeline for MIL:
  - Domains: 'ohlcv', 'quarterly', 'factors', 'reference'
  - Per-symbol/domain watermarks (data_domain_watermarks)
  - Non-silent retry queue with exponential backoff (data_backfill_queue)
  - Official NSE Ind-AS XBRL quarterly parser + honest yfinance fallback (never synthetic)
  - Vectorized factor recomputation reusing src/quant/factor_calculator.py
  - Automatic durable Azure delta sync hooks when configured
"""

from __future__ import annotations

import datetime as dt_mod
import hashlib
import logging
import math
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

import httpx
import pandas as pd

from src.config import is_network_allowed
from src.data.price_policy import sql_verified_live_analytics_filter, upsert_ohlcv_records_with_stats
from src.quant.factor_calculator import compute_all_vectorized_factors
from src.storage.database import DatabaseManager
from src.storage.durable_state import DurableStateManager, mark_domain_dirty, mark_state_dirty
from src.storage.hydration import ensure_domain_pipeline_tables

logger = logging.getLogger("MIL.DomainPipeline")

SUPPORTED_DOMAINS: Tuple[str, ...] = ("ohlcv", "quarterly", "factors", "reference")

DOMAIN_SOURCE_CATALOG: Dict[str, Dict[str, Any]] = {
    "ohlcv": {
        "domain": "ohlcv",
        "primary_source": "NSE_BHAVCOPY_ARCHIVE",
        "primary_provenance": "EXCHANGE_OFFICIAL",
        "historical_depth": "2016-present (legacy CM bhavcopy) / 2024-07-08+ (UDIFF); local research DB holds 2024-01-01..2026-12-24",
        "access_limits": "Public NSE archives rate-limited by Akamai WAF (~0.5s/request); cloud datacenter IPs intermittently get HTTP 403/429.",
        "terms_note": "Official raw exchange settlement bars; eligible for research, backtests, and ML training.",
        "fallback_source": "yfinance (auto_adjust=False)",
        "fallback_provenance": "VENDOR_OBSERVED",
        "fallback_limits": "Unofficial Yahoo Finance JSON endpoint; up to 5y-10y daily depth; ineligible for ML training and backtesting.",
    },
    "quarterly": {
        "domain": "quarterly",
        "primary_source": "NSE_INTEGRATED_XBRL + NSE_RESULTS_COMPARISION",
        "primary_provenance": "EXCHANGE_OFFICIAL_FILING",
        "historical_depth": "NSE integrated-filing-results provides 2025-present Ind-AS XBRL XML; results-comparision covers <= 2024-12-31.",
        "access_limits": "NSE API requires browser-like headers + polite pacing (~0.6s); some smallcaps file iXBRL HTML without standalone .xml.",
        "terms_note": "Authoritative exchange filings with exact broadcastDate; zero synthetic fabrication.",
        "fallback_source": "yfinance (quarterly_income_stmt + quarterly_balance_sheet)",
        "fallback_provenance": "VENDOR_YFINANCE",
        "fallback_limits": "Typically 4-5 discrete quarters; banks/NBFCs omit EBITDA (stored as NULL, never 0); conservative 45d/60d PIT lag.",
    },
    "factors": {
        "domain": "factors",
        "primary_source": "INTERNAL_VECTORIZED_FACTOR_CALCULATOR",
        "primary_provenance": "DERIVED_FROM_OHLCV",
        "historical_depth": "Matches verified OHLCV span; SMA-200 / ret_252d require 200-252 sessions warm-up.",
        "access_limits": "Zero external API limits; CPU/SQLite bounded.",
        "terms_note": "Preserves EXCHANGE_OFFICIAL factor completeness; partial dynamic OHLCV never overwrites complete official factor rows.",
        "fallback_source": "None required (derived internally from ohlcv_daily).",
        "fallback_provenance": "DERIVED_FROM_OHLCV",
        "fallback_limits": "Symbols with < 2 OHLCV bars yield 0 factor rows.",
    },
    "reference": {
        "domain": "reference",
        "primary_source": "NSE_CORPORATE_API + NSE_SHAREHOLDING_MASTER + INDEX_CLIENT",
        "primary_provenance": "EXCHANGE_OFFICIAL",
        "historical_depth": "Corporate actions since listing; shareholding quarterly since NSE master coverage.",
        "access_limits": "Akamai WAF rate limits on nseindia.com APIs; polite pacing + cookie re-warm on 401/403.",
        "terms_note": "Strict PIT eligible_from_date based on broadcastDate or retrieval-date floor.",
        "fallback_source": "yfinance_pit (dividends/splits) when NSE corporate API returns 403/empty.",
        "fallback_provenance": "VENDOR_PIT",
        "fallback_limits": "Does not provide exact NSE broadcast timestamps or promoter pledge percentages.",
    },
}

NSE_INTEGRATED_FILINGS_URL = "https://www.nseindia.com/api/integrated-filing-results"
NSE_RESULTS_COMPARISION_URL = "https://www.nseindia.com/api/results-comparision"
NSE_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "en-US,en;q=0.9",
    "Referer": "https://www.nseindia.com/companies-listing/corporate-filings-financial-results",
}


def _now_utc(now_dt: Optional[datetime] = None) -> datetime:
    if now_dt is None:
        return datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        return now_dt.replace(tzinfo=timezone.utc)
    return now_dt.astimezone(timezone.utc)


def _safe_float_or_none(val: Any, decimals: int = 2) -> Optional[float]:
    if val is None or val == "" or str(val).strip() in ("-", "NA", "null", "None"):
        return None
    try:
        num = float(str(val).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num):
        return None
    return round(num, decimals)


def _parse_nse_date_str(raw: Any) -> Optional[str]:
    if not raw or str(raw).strip() in ("-", "", "null", "None"):
        return None
    try:
        dt = pd.to_datetime(str(raw).strip(), dayfirst=True, errors="coerce")
        if pd.isna(dt):
            dt = pd.to_datetime(str(raw).strip(), errors="coerce")
        if pd.isna(dt):
            return None
        return dt.strftime("%Y-%m-%d")
    except Exception:
        return None


def _parse_nse_ist_ts(raw: Any, period_end: str) -> str:
    if raw and str(raw).strip() not in ("-", "", "null", "None"):
        try:
            dt = pd.to_datetime(str(raw).strip(), dayfirst=True, errors="coerce")
            if pd.isna(dt):
                dt = pd.to_datetime(str(raw).strip(), errors="coerce")
            if not pd.isna(dt):
                if dt.hour == 0 and dt.minute == 0 and dt.second == 0:
                    return dt.strftime("%Y-%m-%d 18:00:00")
                return dt.strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            pass
    p_dt = pd.to_datetime(period_end)
    lag = 60 if p_dt.month == 3 else 45
    return (p_dt + timedelta(days=lag)).strftime("%Y-%m-%d 18:00:00")


def _conservative_pit_filing_date(period_end: str) -> str:
    p_dt = pd.to_datetime(period_end)
    lag = 60 if p_dt.month == 3 else 45
    return (p_dt + timedelta(days=lag)).strftime("%Y-%m-%d")


def parse_nse_xbrl_quarterly_xml(
    symbol: str,
    xml_bytes: bytes,
    *,
    source_url: str,
    broadcast_ts_raw: Optional[str] = None,
    audited_flag: int = 0,
    is_financial_sector: bool = False,
) -> Optional[Dict[str, Any]]:
    """
    Parses an official SEBI Ind-AS XBRL XML instance (INTEGRATED_FILING_INDAS_*.xml)
    into one discrete-quarter statement in INR Crores.
    Never fabricates missing fields or coerces missing EBITDA/EPS to 0.0.
    """
    if not xml_bytes:
        return None
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return None

    contexts: Dict[str, Tuple[Optional[str], Optional[str], Optional[str]]] = {}
    for elem in root:
        tag = elem.tag.split("}")[-1]
        if tag != "context":
            continue
        cid = elem.attrib.get("id")
        if not cid:
            continue
        per = elem.find(".//{http://www.xbrl.org/2003/instance}period")
        if per is None:
            continue
        sd = per.findtext("{http://www.xbrl.org/2003/instance}startDate")
        ed = per.findtext("{http://www.xbrl.org/2003/instance}endDate")
        inst = per.findtext("{http://www.xbrl.org/2003/instance}instant")
        contexts[cid] = (sd.strip() if sd else None, ed.strip() if ed else None, inst.strip() if inst else None)

    # Identify discrete quarter context (~60..105 days) vs cumulative YTD
    discrete_ctx_ids: set[str] = set()
    instant_ctx_ids: set[str] = set()
    period_end_candidate: Optional[str] = None
    for cid, (sd, ed, inst) in contexts.items():
        if sd and ed:
            try:
                days = (dt_mod.date.fromisoformat(ed[:10]) - dt_mod.date.fromisoformat(sd[:10])).days
                if 60 <= days <= 105:
                    discrete_ctx_ids.add(cid)
                    if period_end_candidate is None or ed[:10] > period_end_candidate:
                        period_end_candidate = ed[:10]
            except ValueError:
                pass
        elif inst:
            instant_ctx_ids.add(cid)

    values_discrete: Dict[str, str] = {}
    values_instant: Dict[str, str] = {}
    board_meeting_date: Optional[str] = None
    reporting_end: Optional[str] = None

    for elem in root:
        tag = elem.tag.split("}")[-1]
        txt = (elem.text or "").strip()
        if not txt:
            continue
        cref = elem.attrib.get("contextRef", "")
        if tag == "DateOfEndOfReportingPeriod" and (not discrete_ctx_ids or cref in discrete_ctx_ids):
            reporting_end = txt[:10]
        elif tag == "DateOfEndOfBoardMeeting" and board_meeting_date is None:
            board_meeting_date = txt[:10]
        if cref in discrete_ctx_ids and tag not in values_discrete:
            values_discrete[tag] = txt
        elif cref in instant_ctx_ids and tag not in values_instant:
            values_instant[tag] = txt

    period_end = reporting_end or period_end_candidate
    if not period_end:
        return None

    def _cr(tag_names: Tuple[str, ...], from_instant: bool = False) -> Optional[float]:
        src_map = values_instant if from_instant else values_discrete
        for t in tag_names:
            if t in src_map:
                v = _safe_float_or_none(src_map[t], decimals=6)
                if v is not None:
                    return round(v / 1e7, 2)
        return None

    def _raw_num(tag_names: Tuple[str, ...]) -> Optional[float]:
        for t in tag_names:
            if t in values_discrete:
                v = _safe_float_or_none(values_discrete[t], decimals=2)
                if v is not None:
                    return v
        return None

    rev = _cr(("RevenueFromOperations", "TotalIncomeFromOperations", "InterestEarned", "Income"))
    pbt = _cr(("ProfitBeforeTax", "ProfitBeforeExceptionalItemsAndTax"))
    fin_costs = _cr(("FinanceCosts",))
    depr = _cr(("DepreciationDepletionAndAmortisationExpense",))
    pat = _cr((
        "ProfitOrLossAttributableToOwnersOfParent",
        "ProfitLossForPeriod",
        "ProfitLossForPeriodFromContinuingOperations",
    ))
    eps = _raw_num((
        "DilutedEarningsLossPerShareFromContinuingAndDiscontinuedOperations",
        "BasicEarningsLossPerShareFromContinuingAndDiscontinuedOperations",
        "DilutedEarningsLossPerShareFromContinuingOperations",
        "BasicEarningsLossPerShareFromContinuingOperations",
        "DilutedEPS",
        "BasicEPS",
    ))
    ebitda: Optional[float] = None
    if not is_financial_sector and pbt is not None and depr is not None:
        ebitda = round(pbt + (fin_costs or 0.0) + depr, 2)
    elif not is_financial_sector and "EBITDA" in values_discrete:
        ebitda = _cr(("EBITDA",))

    equity = _cr(("OtherEquity", "TotalEquity", "EquityAttributableToOwnersOfParent"), from_instant=True)
    debt = _cr(("Borrowings", "NonCurrentBorrowings"), from_instant=True)

    if rev is None and pat is None and eps is None:
        return None

    pub_ist = _parse_nse_ist_ts(broadcast_ts_raw or board_meeting_date, period_end)
    return {
        "symbol": symbol.strip().upper(),
        "period_end_date": period_end,
        "filing_date": pub_ist[:10],
        "published_at_ist": pub_ist,
        "reporting_basis": "CONSOLIDATED",
        "source_url": source_url,
        "is_audited": int(audited_flag),
        "revenue": rev,
        "ebitda": ebitda,
        "net_profit": pat,
        "eps": eps,
        "total_debt": debt,
        "total_equity": equity,
        "cash_flow_from_ops": None,
    }


def record_domain_watermark(
    db: DatabaseManager,
    symbol: str,
    domain: str,
    *,
    source: Optional[str] = None,
    provenance_class: Optional[str] = None,
    status: str = "UNAVAILABLE",
    rows_count: int = 0,
    official_rows: int = 0,
    vendor_rows: int = 0,
    min_date: Optional[str] = None,
    max_date: Optional[str] = None,
    attempt_at: Optional[str] = None,
    success_at: Optional[str] = None,
    next_retry_at: Optional[str] = None,
    consecutive_failures: int = 0,
    last_error: Optional[str] = None,
    error_code: Optional[str] = None,
    now_iso: Optional[str] = None,
) -> None:
    """Atomically records per-symbol/domain coverage, provenance, and failure telemetry."""
    sym = symbol.strip().upper()
    dom = domain.strip().lower()
    ts = now_iso or _now_utc().isoformat()
    with db.write_transaction() as conn:
        ensure_domain_pipeline_tables(conn)
        conn.execute(
            """
            INSERT INTO data_domain_watermarks (
                symbol, domain, source, provenance_class, status,
                rows_count, official_rows, vendor_rows, min_date, max_date,
                last_attempt_at, last_success_at, next_retry_at,
                consecutive_failures, last_error, error_code, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(symbol, domain) DO UPDATE SET
                source = COALESCE(excluded.source, data_domain_watermarks.source),
                provenance_class = COALESCE(excluded.provenance_class, data_domain_watermarks.provenance_class),
                status = excluded.status,
                rows_count = excluded.rows_count,
                official_rows = excluded.official_rows,
                vendor_rows = excluded.vendor_rows,
                min_date = COALESCE(excluded.min_date, data_domain_watermarks.min_date),
                max_date = COALESCE(excluded.max_date, data_domain_watermarks.max_date),
                last_attempt_at = COALESCE(excluded.last_attempt_at, data_domain_watermarks.last_attempt_at),
                last_success_at = COALESCE(excluded.last_success_at, data_domain_watermarks.last_success_at),
                next_retry_at = excluded.next_retry_at,
                consecutive_failures = excluded.consecutive_failures,
                last_error = excluded.last_error,
                error_code = excluded.error_code,
                updated_at = excluded.updated_at
            """,
            (
                sym, dom, source, provenance_class, status,
                int(rows_count), int(official_rows), int(vendor_rows), min_date, max_date,
                attempt_at or ts, success_at, next_retry_at,
                int(consecutive_failures), last_error, error_code, ts,
            ),
        )
    mark_state_dirty()


def enqueue_backfill_tasks(
    db: DatabaseManager,
    symbols: Iterable[str],
    domains: Iterable[str] = ("ohlcv", "quarterly", "factors"),
    *,
    priority: int = 50,
    max_attempts: int = 5,
    force: bool = False,
    now_dt: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    Idempotently enqueues (symbol, domain) backfill units in data_backfill_queue.
    Never overwrites active IN_PROGRESS, already PENDING/RETRY_WAIT (unless force=True),
    or valid SUCCEEDED tasks unless force=True.
    """
    now_iso = _now_utc(now_dt).isoformat()
    clean_syms = list(dict.fromkeys(s.strip().upper() for s in symbols if s and s.strip()))
    clean_doms = [d.strip().lower() for d in domains if d.strip().lower() in SUPPORTED_DOMAINS]
    enqueued = 0
    skipped = 0

    with db.write_transaction() as conn:
        ensure_domain_pipeline_tables(conn)
        for sym in clean_syms:
            for dom in clean_doms:
                qid = f"bf_{dom}_{hashlib.sha1(f'{sym}:{dom}'.encode('utf-8')).hexdigest()[:12]}"
                existing = conn.execute(
                    "SELECT status FROM data_backfill_queue WHERE symbol = ? AND domain = ?",
                    (sym, dom),
                ).fetchone()
                if existing:
                    st = str(existing[0]).upper()
                    if st == "IN_PROGRESS" or (st in ("PENDING", "RETRY_WAIT", "SUCCEEDED") and not force):
                        skipped += 1
                        continue
                    conn.execute(
                        """
                        UPDATE data_backfill_queue
                        SET status = 'PENDING',
                            priority = MIN(priority, ?),
                            max_attempts = ?,
                            next_retry_at = NULL,
                            last_error = NULL,
                            updated_at = ?
                        WHERE symbol = ? AND domain = ?
                        """,
                        (int(priority), int(max_attempts), now_iso, sym, dom),
                    )
                    enqueued += 1
                else:
                    conn.execute(
                        """
                        INSERT INTO data_backfill_queue (
                            queue_id, symbol, domain, priority, status,
                            attempt_count, max_attempts, next_retry_at,
                            last_attempt_at, last_error, rows_written,
                            source_attempted, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, 'PENDING', 0, ?, NULL, NULL, NULL, 0, NULL, ?, ?)
                        """,
                        (qid, sym, dom, int(priority), int(max_attempts), now_iso, now_iso),
                    )
                    enqueued += 1

    if enqueued > 0:
        mark_state_dirty()
    return {"enqueued": enqueued, "skipped": skipped, "symbols": len(clean_syms), "domains": clean_doms}


def upsert_quarterly_statements_clean(
    conn,
    records: List[Dict[str, Any]],
) -> int:
    """
    Idempotently writes quarterly statements while preserving exchange URLs over vendor
    rows and keeping unavailable fields as SQL NULL (never coercing missing values to 0.0).
    """
    if not records:
        return 0
    existing_cols = {
        r[1] for r in conn.execute("PRAGMA table_info('financial_statements_quarterly')").fetchall()
    }
    cols = [
        c for c in (
            "symbol", "period_end_date", "filing_date", "published_at_ist",
            "reporting_basis", "source_url", "is_audited", "revenue", "ebitda",
            "net_profit", "eps", "total_debt", "total_equity",
            "cash_flow_from_ops", "created_at",
        )
        if c in existing_cols
    ]
    now_iso = _now_utc().isoformat()
    payload_rows = []
    for rec in records:
        row = []
        for c in cols:
            if c == "created_at":
                row.append(rec.get("created_at") or now_iso)
            else:
                row.append(rec.get(c))
        payload_rows.append(tuple(row))

    col_sql = ", ".join(f'"{c}"' for c in cols)
    ph_sql = ", ".join(["?"] * len(cols))
    upd_parts = []
    for c in cols:
        if c in ("symbol", "period_end_date"):
            continue
        if c == "source_url":
            upd_parts.append(
                "source_url = CASE "
                "WHEN LOWER(COALESCE(financial_statements_quarterly.source_url, '')) LIKE 'http%' "
                "AND NOT LOWER(COALESCE(excluded.source_url, '')) LIKE 'http%' "
                "THEN financial_statements_quarterly.source_url "
                "ELSE COALESCE(excluded.source_url, financial_statements_quarterly.source_url) END"
            )
        elif c == "is_audited":
            upd_parts.append(
                "is_audited = MAX(COALESCE(financial_statements_quarterly.is_audited, 0), COALESCE(excluded.is_audited, 0))"
            )
        else:
            upd_parts.append(f'"{c}" = COALESCE(excluded."{c}", financial_statements_quarterly."{c}")')

    before = conn.total_changes
    conn.executemany(
        f'INSERT INTO financial_statements_quarterly ({col_sql}) VALUES ({ph_sql}) '
        f'ON CONFLICT(symbol, period_end_date) DO UPDATE SET {", ".join(upd_parts)}',
        payload_rows,
    )
    return max(0, conn.total_changes - before)


def _fetch_yfinance_ohlcv_bars(symbol: str, period: str = "5y") -> Tuple[List[Dict[str, Any]], Optional[str]]:
    if not is_network_allowed():
        return [], "OFFLINE_MODE_ENABLED"
    try:
        import yfinance as yf
        df = yf.Ticker(f"{symbol}.NS").history(period=period, auto_adjust=False, timeout=10)
        if df is None or df.empty:
            return [], None
        now_iso = _now_utc().isoformat()
        bars: List[Dict[str, Any]] = []
        for idx, row in df.iterrows():
            o = _safe_float_or_none(row.get("Open"), 2)
            h = _safe_float_or_none(row.get("High"), 2)
            l = _safe_float_or_none(row.get("Low"), 2)
            c = _safe_float_or_none(row.get("Close"), 2)
            v_raw = row.get("Volume")
            v = int(v_raw) if v_raw is not None and not pd.isna(v_raw) and float(v_raw) > 0 else 0
            if o is None or h is None or l is None or c is None or v <= 0:
                continue
            if o <= 0 or h <= 0 or l <= 0 or c <= 0 or h < max(o, c) or l > min(o, c):
                continue
            t_date = idx.strftime("%Y-%m-%d") if hasattr(idx, "strftime") else str(idx)[:10]
            bars.append({
                "symbol": symbol,
                "trading_date": t_date,
                "series": "EQ",
                "open": o,
                "high": h,
                "low": l,
                "close": c,
                "ltp": c,
                "volume": v,
                "turnover": round(float(c * v), 2),
                "source": "YFINANCE_DYNAMIC_BACKFILL",
                "retrieval_timestamp": now_iso,
                "auto_adjust": False,
            })
        return bars, None
    except Exception as exc:
        return [], f"YFINANCE_OHLCV_ERROR: {str(exc)[:160]}"


def _fetch_nse_and_yfinance_quarterly(
    symbol: str,
    *,
    is_financial_sector: bool = False,
    http_client: Optional[httpx.Client] = None,
) -> Tuple[List[Dict[str, Any]], str, Optional[str]]:
    """
    Tries official NSE Integrated Filing XBRL first, then supplements with yfinance discrete
    quarterly financials (strictly labeled VENDOR_YFINANCE). Never fabricates numbers.
    """
    if not is_network_allowed() and http_client is None:
        return [], "NONE", "OFFLINE_MODE_ENABLED"

    records_by_period: Dict[str, Dict[str, Any]] = {}
    errors: List[str] = []
    sources_used: List[str] = []

    # 1. Primary: Official NSE Integrated Filing XBRL
    own_client = http_client is None
    client = http_client or httpx.Client(headers=NSE_HEADERS, timeout=12.0, follow_redirects=True)
    try:
        resp = client.get(NSE_INTEGRATED_FILINGS_URL, params={"index": "equities", "symbol": symbol})
        if resp.status_code == 200:
            payload = resp.json()
            items = payload.get("data", []) if isinstance(payload, dict) else (payload if isinstance(payload, list) else [])
            fin_items = [
                it for it in items
                if isinstance(it, dict)
                and "financial" in str(it.get("type") or "").lower()
                and str(it.get("xbrl") or "").startswith("http")
            ]
            # Prefer Consolidated over Standalone per period_end
            fin_items.sort(
                key=lambda x: (
                    _parse_nse_date_str(x.get("qe_Date")) or "",
                    1 if "consolidated" in str(x.get("consolidated") or "").lower() else 0,
                ),
                reverse=True,
            )
            seen_periods: set[str] = set()
            for item in fin_items[:8]:
                ped = _parse_nse_date_str(item.get("qe_Date"))
                if ped and ped in seen_periods:
                    continue
                xbrl_url = str(item.get("xbrl") or "").strip()
                if not xbrl_url.lower().endswith(".xml"):
                    continue
                try:
                    x_resp = client.get(xbrl_url)
                    if x_resp.status_code == 200 and x_resp.content:
                        aud_str = str(item.get("audited") or "").lower()
                        is_aud = 1 if ("audited" in aud_str and "un-audited" not in aud_str) else 0
                        parsed = parse_nse_xbrl_quarterly_xml(
                            symbol,
                            x_resp.content,
                            source_url=xbrl_url,
                            broadcast_ts_raw=item.get("broadcast_Date") or item.get("creation_Date"),
                            audited_flag=is_aud,
                            is_financial_sector=is_financial_sector,
                        )
                        if parsed:
                            records_by_period[parsed["period_end_date"]] = parsed
                            seen_periods.add(parsed["period_end_date"])
                            if "NSE_INTEGRATED_XBRL" not in sources_used:
                                sources_used.append("NSE_INTEGRATED_XBRL")
                except Exception as xe:
                    errors.append(f"NSE_XBRL_PARSE_ERR:{str(xe)[:100]}")
        elif resp.status_code in (401, 403, 429):
            errors.append(f"NSE_HTTP_{resp.status_code}")
    except Exception as nse_err:
        errors.append(f"NSE_REQUEST_ERR:{str(nse_err)[:100]}")
    finally:
        if own_client:
            client.close()

    # 2. Fallback / Supplement: yfinance quarterly_income_stmt + quarterly_balance_sheet
    if len(records_by_period) < 4 and is_network_allowed():
        try:
            import yfinance as yf
            t = yf.Ticker(f"{symbol}.NS")
            inc = t.quarterly_income_stmt
            bal = t.quarterly_balance_sheet
            if inc is not None and not inc.empty:
                now_iso = _now_utc().isoformat()
                for col_dt in inc.columns:
                    ped = pd.to_datetime(col_dt).strftime("%Y-%m-%d")
                    if ped in records_by_period:
                        continue

                    def _pick(df_src: Any, keys: Tuple[str, ...], col: Any) -> Optional[float]:
                        if df_src is None or df_src.empty or col not in df_src.columns:
                            return None
                        for k in keys:
                            if k in df_src.index:
                                val = _safe_float_or_none(df_src.loc[k, col], decimals=6)
                                if val is not None:
                                    return val
                        return None

                    def _to_cr(raw_v: Optional[float]) -> Optional[float]:
                        return round(raw_v / 1e7, 2) if raw_v is not None else None

                    rev = _to_cr(_pick(inc, ("Operating Revenue", "Total Revenue"), col_dt))
                    ebitda = None if is_financial_sector else _to_cr(_pick(inc, ("Normalized EBITDA", "EBITDA"), col_dt))
                    pat = _to_cr(_pick(inc, ("Net Income Common Stockholders", "Net Income", "Normalized Income"), col_dt))
                    eps = _safe_float_or_none(_pick(inc, ("Diluted EPS", "Basic EPS"), col_dt), decimals=2)

                    bal_col = None
                    if bal is not None and not bal.empty:
                        for bc in bal.columns:
                            if pd.to_datetime(bc).strftime("%Y-%m-%d") == ped:
                                bal_col = bc
                                break
                    debt = _to_cr(_pick(bal, ("Total Debt", "Long Term Debt", "Current Debt"), bal_col)) if bal_col is not None else None
                    eq = _to_cr(_pick(bal, ("Stockholders Equity", "Common Stock Equity", "Total Equity Gross Minority Interest"), bal_col)) if bal_col is not None else None
                    if eps is None and pat is not None and bal_col is not None:
                        shares = _pick(bal, ("Ordinary Shares Number", "Share Issued"), bal_col)
                        if shares and shares > 0:
                            eps = round((pat * 1e7) / shares, 2)

                    if rev is None and pat is None and eps is None:
                        continue

                    f_dt = _conservative_pit_filing_date(ped)
                    records_by_period[ped] = {
                        "symbol": symbol,
                        "period_end_date": ped,
                        "filing_date": f_dt,
                        "published_at_ist": f"{f_dt} 18:00:00",
                        "reporting_basis": "CONSOLIDATED",
                        "source_url": "yfinance_quarterly_cr_normalized",
                        "is_audited": 0,
                        "revenue": rev,
                        "ebitda": ebitda,
                        "net_profit": pat,
                        "eps": eps,
                        "total_debt": debt,
                        "total_equity": eq,
                        "cash_flow_from_ops": None,
                        "created_at": now_iso,
                    }
                    if "yfinance_quarterly" not in sources_used:
                        sources_used.append("yfinance_quarterly")
        except Exception as yf_err:
            errors.append(f"YFINANCE_QUARTERLY_ERR:{str(yf_err)[:100]}")

    out = [records_by_period[k] for k in sorted(records_by_period.keys(), reverse=True)]
    src_label = "+".join(sources_used) if sources_used else "NONE"
    err_msg = "; ".join(errors[:3]) if errors and not out else ("; ".join(errors[:2]) if errors else None)
    return out, src_label, err_msg


def recompute_symbol_factors_from_db(
    db: DatabaseManager,
    symbol: str,
    *,
    now_iso: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Computes complete vectorized technical factors (returns, SMAs, RSI-14, 20D/60D vol,
    volume ratios) for a single symbol from verified ohlcv_daily rows, preserving any
    complete EXCHANGE_OFFICIAL rows while keeping NULLs honest during warm-up.
    """
    sym = symbol.strip().upper()
    ts = now_iso or _now_utc().isoformat()
    verified_filter = sql_verified_live_analytics_filter()

    with db.get_connection() as conn:
        rows = conn.execute(
            f"""
            SELECT trading_date, open, high, low, close,
                   COALESCE(NULLIF(adj_close, 0), close) AS adj_close,
                   volume, COALESCE(provenance_class, 'EXCHANGE_OFFICIAL') AS provenance_class
            FROM ohlcv_daily
            WHERE symbol = ? AND {verified_filter} AND close > 0
            ORDER BY trading_date ASC
            """,
            (sym,),
        ).fetchall()

    if len(rows) < 2:
        return {"rows_written": 0, "total_rows": 0, "min_date": None, "max_date": None, "status": "UNAVAILABLE"}

    df = pd.DataFrame(
        [
            {
                "trading_date": r[0],
                "open": float(r[1]),
                "high": float(r[2]),
                "low": float(r[3]),
                "close": float(r[5]),
                "raw_close": float(r[4]),
                "volume": float(r[6] or 0),
                "provenance_class": r[7],
            }
            for r in rows
        ]
    )
    fac_df = compute_all_vectorized_factors(df)

    existing_cols: set[str] = set()
    with db.get_connection() as conn:
        existing_cols = {r[1] for r in conn.execute("PRAGMA table_info('quant_factors_daily')").fetchall()}

    candidate_cols = [
        "symbol", "trading_date", "close_cache", "adj_close_cache",
        "ret_1d", "ret_5d", "ret_20d", "ret_60d", "ret_120d", "ret_252d",
        "sma_20", "sma_50", "sma_100", "sma_200", "ema_9", "ema_21",
        "vol_20d_annualized", "vol_60d_annualized", "volatility_annualized",
        "rsi_14", "macd_line", "macd_signal", "macd_hist",
        "bb_upper", "bb_lower", "bb_pct_b", "bb_bandwidth", "atr_14",
        "volume_ratio_20d", "volume_zscore_50d",
        "sessions_available", "burn_in_complete", "is_orphaned", "updated_at",
    ]
    use_cols = [c for c in candidate_cols if c in existing_cols]

    def _fval(v: Any) -> Optional[float]:
        if v is None or pd.isna(v):
            return None
        num = float(v)
        return round(num, 6) if math.isfinite(num) else None

    tuples = []
    official_tail = 0
    for idx, row in fac_df.iterrows():
        if row["provenance_class"] == "EXCHANGE_OFFICIAL":
            official_tail += 1
        else:
            official_tail = 0
        row_map = {
            "symbol": sym,
            "trading_date": str(row["trading_date"]),
            "close_cache": _fval(row["raw_close"]),
            "adj_close_cache": _fval(row["close"]),
            "ret_1d": _fval(row["ret_1d"]),
            "ret_5d": _fval(row["ret_5d"]),
            "ret_20d": _fval(row["ret_20d"]),
            "ret_60d": _fval(row["ret_60d"]),
            "ret_120d": _fval(row["ret_120d"]),
            "ret_252d": _fval(row["ret_252d"]),
            "sma_20": _fval(row["sma_20"]),
            "sma_50": _fval(row["sma_50"]),
            "sma_100": _fval(row["sma_100"]),
            "sma_200": _fval(row["sma_200"]),
            "ema_9": _fval(row["ema_9"]),
            "ema_21": _fval(row["ema_21"]),
            "vol_20d_annualized": _fval(row["vol_20d_annualized"]),
            "vol_60d_annualized": _fval(row["vol_60d_annualized"]),
            "volatility_annualized": _fval(row["vol_20d_annualized"]),
            "rsi_14": _fval(row["rsi_14"]),
            "macd_line": _fval(row["macd_line"]),
            "macd_signal": _fval(row["macd_signal"]),
            "macd_hist": _fval(row["macd_hist"]),
            "bb_upper": _fval(row["bb_upper"]),
            "bb_lower": _fval(row["bb_lower"]),
            "bb_pct_b": _fval(row["bb_pct_b"]),
            "bb_bandwidth": _fval(row["bb_bandwidth"]),
            "atr_14": _fval(row["atr_14"]),
            "volume_ratio_20d": _fval(row["volume_ratio_20d"]),
            "volume_zscore_50d": _fval(row["volume_zscore_50d"]),
            "sessions_available": int(idx) + 1,
            "burn_in_complete": 1 if official_tail >= 200 else 0,
            "is_orphaned": 0,
            "updated_at": ts,
        }
        tuples.append(tuple(row_map[c] for c in use_cols))

    col_sql = ", ".join(f'"{c}"' for c in use_cols)
    ph_sql = ", ".join(["?"] * len(use_cols))
    upd_sql = ", ".join(
        f'"{c}" = COALESCE(excluded."{c}", quant_factors_daily."{c}")'
        for c in use_cols
        if c not in ("symbol", "trading_date")
    )
    with db.write_transaction() as conn:
        before = conn.total_changes
        conn.executemany(
            f'INSERT INTO quant_factors_daily ({col_sql}) VALUES ({ph_sql}) '
            f'ON CONFLICT(symbol, trading_date) DO UPDATE SET {upd_sql}',
            tuples,
        )
        written = max(0, conn.total_changes - before)

    min_d = str(fac_df["trading_date"].iloc[0])
    max_d = str(fac_df["trading_date"].iloc[-1])
    status = "CURRENT" if len(fac_df) >= 200 else "PARTIAL"
    return {
        "rows_written": written,
        "total_rows": len(fac_df),
        "min_date": min_d,
        "max_date": max_d,
        "status": status,
    }


class DomainDataPipeline:
    """
    Coordinates idempotent domain-by-domain ingestion with persistent watermarks,
    non-silent backfill queue transitions, rate limiting, and durable Azure delta sync.
    """

    def __init__(
        self,
        db: DatabaseManager,
        *,
        ohlcv_fetcher: Optional[Callable[[str], Tuple[List[Dict[str, Any]], Optional[str]]]] = None,
        quarterly_fetcher: Optional[Callable[[str, bool], Tuple[List[Dict[str, Any]], str, Optional[str]]]] = None,
        reference_fetcher: Optional[Callable[[str], Dict[str, Any]]] = None,
    ):
        self.db = db
        self._ohlcv_fetcher = ohlcv_fetcher or (lambda s: _fetch_yfinance_ohlcv_bars(s, period="5y"))
        self._quarterly_fetcher = quarterly_fetcher or (
            lambda s, is_fin: _fetch_nse_and_yfinance_quarterly(s, is_financial_sector=is_fin)
        )
        self._reference_fetcher = reference_fetcher or self._default_reference_fetcher

    def _default_reference_fetcher(self, symbol: str) -> Dict[str, Any]:
        if not is_network_allowed():
            return {"rows_written": 0, "source": "NONE", "provenance": "NONE", "error": "OFFLINE_MODE_ENABLED"}
        written = 0
        sources: List[str] = []
        errors: List[str] = []
        now_iso = _now_utc().isoformat()
        try:
            from src.data.shareholding_harvester import NSEShareholdingHarvester
            sh_res = NSEShareholdingHarvester(db=self.db).harvest_symbol(symbol)
            n_sh = int(sh_res.get("records_persisted") or 0)
            if n_sh > 0:
                written += n_sh
                sources.append("NSE_SHAREHOLDING_OFFICIAL")
        except Exception as exc:
            errors.append(f"NSE_SHAREHOLDING_ERR:{str(exc)[:100]}")

        try:
            import yfinance as yf
            t = yf.Ticker(f"{symbol}.NS")
            ca_rows = []
            divs = t.dividends
            if divs is not None and not divs.empty:
                for idx_dt, amt in divs.items():
                    if pd.notna(amt) and float(amt) > 0:
                        ex_d = pd.to_datetime(idx_dt).strftime("%Y-%m-%d")
                        ca_rows.append((symbol, "DIVIDEND", ex_d, ex_d, f"Cash Dividend Rs {float(amt):.2f}", 1.0, float(amt), "yfinance_pit", now_iso))
            splits = t.splits
            if splits is not None and not splits.empty:
                for idx_dt, ratio in splits.items():
                    if pd.notna(ratio) and float(ratio) > 0 and float(ratio) != 1.0:
                        ex_d = pd.to_datetime(idx_dt).strftime("%Y-%m-%d")
                        ca_rows.append((symbol, "SPLIT", ex_d, ex_d, f"Stock Split {float(ratio):.2f}:1", float(ratio), float(ratio), "yfinance_pit", now_iso))
            if ca_rows:
                with self.db.write_transaction() as conn:
                    before = conn.total_changes
                    conn.executemany(
                        """
                        INSERT OR IGNORE INTO corporate_actions (
                            symbol, action_type, ex_date, effective_date, purpose,
                            adjustment_factor, adjustment_ratio, source, retrieval_timestamp
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        ca_rows,
                    )
                    written += max(0, conn.total_changes - before)
                sources.append("yfinance_pit")
        except Exception as exc:
            errors.append(f"YF_CA_ERR:{str(exc)[:100]}")

        return {
            "rows_written": written,
            "source": "+".join(sources) if sources else "NONE",
            "provenance": "EXCHANGE_OFFICIAL" if "NSE_SHAREHOLDING_OFFICIAL" in sources else ("VENDOR_PIT" if sources else "NONE"),
            "error": "; ".join(errors[:2]) if errors and written == 0 else None,
        }

    def run_symbol_domain(self, symbol: str, domain: str, *, now_dt: Optional[datetime] = None) -> Dict[str, Any]:
        sym = symbol.strip().upper()
        dom = domain.strip().lower()
        now_utc = _now_utc(now_dt)
        now_iso = now_utc.isoformat()

        if dom == "ohlcv":
            bars, fetch_err = self._ohlcv_fetcher(sym)
            rows_written = 0
            if bars:
                with self.db.write_transaction() as conn:
                    st = upsert_ohlcv_records_with_stats(
                        conn, bars, default_source="YFINANCE_DYNAMIC_BACKFILL", auto_adjust=False
                    )
                    rows_written = int(st.get("inserted_or_updated", 0))
            with self.db.get_connection() as conn:
                r = conn.execute(
                    f"""
                    SELECT COUNT(*),
                           SUM(CASE WHEN COALESCE(provenance_class,'')='EXCHANGE_OFFICIAL' THEN 1 ELSE 0 END),
                           SUM(CASE WHEN COALESCE(provenance_class,'') IN ('VENDOR_OBSERVED','VENDOR_ADJUSTED') THEN 1 ELSE 0 END),
                           MIN(trading_date),
                           MAX(trading_date)
                    FROM ohlcv_daily WHERE symbol = ? AND {sql_verified_live_analytics_filter()}
                    """,
                    (sym,),
                ).fetchone()
                tot = int(r[0] or 0)
                off = int(r[1] or 0)
                vend = int(r[2] or 0)
                min_d, max_d = r[3], r[4]

            if fetch_err and not bars:
                return {
                    "ok": False, "retryable": True, "domain": dom, "symbol": sym,
                    "rows_written": 0, "total_rows": tot, "official_rows": off, "vendor_rows": vend,
                    "min_date": min_d, "max_date": max_d,
                    "source": "yfinance", "provenance_class": "NONE",
                    "domain_status": "FAILED" if tot == 0 else ("PARTIAL" if tot < 240 else "STALE"),
                    "error": fetch_err, "error_code": "PROVIDER_ERROR",
                }
            if tot == 0:
                return {
                    "ok": False, "retryable": False, "domain": dom, "symbol": sym,
                    "rows_written": 0, "total_rows": 0, "official_rows": 0, "vendor_rows": 0,
                    "min_date": None, "max_date": None,
                    "source": "yfinance", "provenance_class": "NONE",
                    "domain_status": "UNAVAILABLE", "error": "UPSTREAM_EMPTY_SERIES", "error_code": "UPSTREAM_EMPTY",
                }
            prov = "EXCHANGE_OFFICIAL" if off > 0 and vend == 0 else ("MIXED_OFFICIAL_VENDOR" if off > 0 else "VENDOR_OBSERVED")
            dom_status = "CURRENT" if tot >= 240 else "PARTIAL"
            return {
                "ok": True, "retryable": False, "domain": dom, "symbol": sym,
                "rows_written": max(rows_written, len(bars)), "total_rows": tot, "official_rows": off, "vendor_rows": vend,
                "min_date": min_d, "max_date": max_d,
                "source": "yfinance_5y" if vend > 0 else "NSE_BHAVCOPY_ARCHIVE",
                "provenance_class": prov,
                "domain_status": dom_status, "error": None, "error_code": None,
            }

        if dom == "quarterly":
            with self.db.get_connection() as conn:
                sec = conn.execute("SELECT sector FROM securities_master WHERE symbol = ?", (sym,)).fetchone()
                is_fin = bool(sec and sec[0] and "financial" in str(sec[0]).lower())
            records, src_label, fetch_err = self._quarterly_fetcher(sym, is_fin)
            rows_written = 0
            if records:
                with self.db.write_transaction() as conn:
                    rows_written = upsert_quarterly_statements_clean(conn, records)
            with self.db.get_connection() as conn:
                qr = conn.execute(
                    """
                    SELECT COUNT(*),
                           SUM(CASE WHEN LOWER(COALESCE(source_url,'')) LIKE 'http%' THEN 1 ELSE 0 END),
                           MIN(period_end_date), MAX(period_end_date)
                    FROM financial_statements_quarterly WHERE symbol = ?
                    """,
                    (sym,),
                ).fetchone()
                tot = int(qr[0] or 0)
                off_q = int(qr[1] or 0)
                vend_q = max(0, tot - off_q)
                min_d, max_d = qr[2], qr[3]

            if fetch_err and not records:
                return {
                    "ok": False, "retryable": True, "domain": dom, "symbol": sym,
                    "rows_written": 0, "total_rows": tot, "official_rows": off_q, "vendor_rows": vend_q,
                    "min_date": min_d, "max_date": max_d,
                    "source": src_label, "provenance_class": "NONE",
                    "domain_status": "FAILED" if tot == 0 else "PARTIAL",
                    "error": fetch_err, "error_code": "QUARTERLY_FETCH_ERROR",
                }
            if tot == 0:
                return {
                    "ok": False, "retryable": False, "domain": dom, "symbol": sym,
                    "rows_written": 0, "total_rows": 0, "official_rows": 0, "vendor_rows": 0,
                    "min_date": None, "max_date": None,
                    "source": src_label, "provenance_class": "NONE",
                    "domain_status": "UNAVAILABLE", "error": "NO_QUARTERLY_FILINGS_RETURNED", "error_code": "UPSTREAM_EMPTY",
                }
            prov = "EXCHANGE_OFFICIAL_XBRL" if off_q > 0 and vend_q == 0 else ("MIXED_OFFICIAL_VENDOR" if off_q > 0 else "VENDOR_YFINANCE")
            dom_status = "CURRENT" if tot >= 4 else "PARTIAL"
            return {
                "ok": True, "retryable": False, "domain": dom, "symbol": sym,
                "rows_written": max(rows_written, len(records)), "total_rows": tot, "official_rows": off_q, "vendor_rows": vend_q,
                "min_date": min_d, "max_date": max_d,
                "source": src_label, "provenance_class": prov,
                "domain_status": dom_status, "error": fetch_err, "error_code": None,
            }

        if dom == "factors":
            res = recompute_symbol_factors_from_db(self.db, sym, now_iso=now_iso)
            if res["total_rows"] == 0:
                return {
                    "ok": False, "retryable": False, "domain": dom, "symbol": sym,
                    "rows_written": 0, "total_rows": 0, "official_rows": 0, "vendor_rows": 0,
                    "min_date": None, "max_date": None,
                    "source": "vectorized_factor_calculator", "provenance_class": "NONE",
                    "domain_status": "UNAVAILABLE", "error": "INSUFFICIENT_OHLCV_BARS", "error_code": "INSUFFICIENT_OHLCV",
                }
            return {
                "ok": True, "retryable": False, "domain": dom, "symbol": sym,
                "rows_written": max(res["rows_written"], res["total_rows"]), "total_rows": res["total_rows"],
                "official_rows": res["total_rows"], "vendor_rows": 0,
                "min_date": res["min_date"], "max_date": res["max_date"],
                "source": "vectorized_factor_calculator", "provenance_class": "DERIVED_FROM_OHLCV",
                "domain_status": res["status"], "error": None, "error_code": None,
            }

        if dom == "reference":
            ref_res = self._reference_fetcher(sym)
            with self.db.get_connection() as conn:
                ca_cnt = conn.execute("SELECT COUNT(*) FROM corporate_actions WHERE symbol = ?", (sym,)).fetchone()[0]
                sh_cnt = conn.execute("SELECT COUNT(*) FROM shareholding_patterns WHERE symbol = ?", (sym,)).fetchone()[0]
                tot = int(ca_cnt or 0) + int(sh_cnt or 0)
            if ref_res.get("error") and ref_res.get("rows_written", 0) == 0:
                return {
                    "ok": False, "retryable": True, "domain": dom, "symbol": sym,
                    "rows_written": 0, "total_rows": tot, "official_rows": int(sh_cnt or 0), "vendor_rows": int(ca_cnt or 0),
                    "min_date": None, "max_date": None,
                    "source": ref_res.get("source"), "provenance_class": ref_res.get("provenance"),
                    "domain_status": "FAILED" if tot == 0 else "PARTIAL",
                    "error": ref_res["error"], "error_code": "REFERENCE_FETCH_ERROR",
                }
            if tot == 0:
                return {
                    "ok": False, "retryable": False, "domain": dom, "symbol": sym,
                    "rows_written": 0, "total_rows": 0, "official_rows": 0, "vendor_rows": 0,
                    "min_date": None, "max_date": None,
                    "source": ref_res.get("source"), "provenance_class": "NONE",
                    "domain_status": "UNAVAILABLE", "error": "NO_REFERENCE_RECORDS", "error_code": "UPSTREAM_EMPTY",
                }
            return {
                "ok": True, "retryable": False, "domain": dom, "symbol": sym,
                "rows_written": int(ref_res.get("rows_written") or tot), "total_rows": tot,
                "official_rows": int(sh_cnt or 0), "vendor_rows": int(ca_cnt or 0),
                "min_date": None, "max_date": None,
                "source": ref_res.get("source"), "provenance_class": ref_res.get("provenance"),
                "domain_status": "CURRENT" if sh_cnt > 0 else "PARTIAL",
                "error": None, "error_code": None,
            }

        raise ValueError(f"Unsupported domain: {domain!r}")

    def process_queue(
        self,
        *,
        max_items: int = 25,
        domains: Optional[Iterable[str]] = None,
        rate_limit_delay: float = 0.25,
        now_dt: Optional[datetime] = None,
        respect_retry_after: bool = True,
        persist_durable: bool = True,
    ) -> Dict[str, Any]:
        """
        Executes due backfill queue units with bounded batch size, polite pacing,
        exponential backoff on transient errors, and strict non-silent completion rules.
        """
        now_utc = _now_utc(now_dt)
        now_iso = now_utc.isoformat()
        dom_filter = [d.strip().lower() for d in (domains or SUPPORTED_DOMAINS) if d.strip().lower() in SUPPORTED_DOMAINS]
        if not dom_filter:
            dom_filter = list(SUPPORTED_DOMAINS)
        ph = ",".join("?" for _ in dom_filter)
        due_clause = "AND (next_retry_at IS NULL OR next_retry_at <= ?)" if respect_retry_after else ""
        params: List[Any] = list(dom_filter)
        if respect_retry_after:
            params.append(now_iso)
        params.append(int(max_items))

        with self.db.write_transaction() as conn:
            ensure_domain_pipeline_tables(conn)
            due_rows = conn.execute(
                f"""
                SELECT queue_id, symbol, domain, attempt_count, max_attempts
                FROM data_backfill_queue
                WHERE status IN ('PENDING', 'RETRY_WAIT')
                  AND domain IN ({ph})
                  {due_clause}
                ORDER BY priority ASC,
                         CASE domain WHEN 'ohlcv' THEN 1 WHEN 'quarterly' THEN 2 WHEN 'reference' THEN 3 ELSE 4 END ASC,
                         created_at ASC
                LIMIT ?
                """,
                tuple(params),
            ).fetchall()
            for r in due_rows:
                conn.execute(
                    "UPDATE data_backfill_queue SET status = 'IN_PROGRESS', last_attempt_at = ?, updated_at = ? WHERE queue_id = ?",
                    (now_iso, now_iso, r[0]),
                )

        summary: Dict[str, Any] = {
            "processed": 0,
            "succeeded": 0,
            "partial": 0,
            "retry_wait": 0,
            "unavailable_upstream": 0,
            "failed_permanent": 0,
            "touched_domains": [],
            "items": [],
        }
        touched_domains: set[str] = set()

        for idx, r in enumerate(due_rows):
            qid, sym, dom, prev_attempts, max_attempts = r[0], r[1], r[2], int(r[3] or 0), int(r[4] or 5)
            if idx > 0 and rate_limit_delay > 0:
                time.sleep(rate_limit_delay)

            attempt_n = prev_attempts + 1
            try:
                res = self.run_symbol_domain(sym, dom, now_dt=now_utc)
            except Exception as exc:
                res = {
                    "ok": False, "retryable": True, "domain": dom, "symbol": sym,
                    "rows_written": 0, "total_rows": 0, "official_rows": 0, "vendor_rows": 0,
                    "min_date": None, "max_date": None,
                    "source": None, "provenance_class": "NONE",
                    "domain_status": "FAILED", "error": str(exc)[:180], "error_code": "EXCEPTION",
                }

            next_retry_iso: Optional[str] = None
            with self.db.get_connection() as conn:
                prev_wm = conn.execute(
                    "SELECT consecutive_failures FROM data_domain_watermarks WHERE symbol = ? AND domain = ?",
                    (sym, dom),
                ).fetchone()
                prev_fail = int(prev_wm[0] or 0) if prev_wm else 0

            if res["ok"] and res["rows_written"] > 0:
                q_status = "SUCCEEDED" if res["domain_status"] == "CURRENT" else "PARTIAL"
                consec_fail = 0
                success_at = now_iso
                touched_domains.add(dom)
                if dom == "ohlcv":
                    # Wake or schedule factor recomputation whenever new OHLCV bars arrive
                    enqueue_backfill_tasks(
                        self.db, [sym], domains=["factors"], priority=30, force=True, now_dt=now_utc
                    )
                if q_status == "SUCCEEDED":
                    summary["succeeded"] += 1
                else:
                    summary["partial"] += 1
            elif res.get("retryable"):
                consec_fail = prev_fail + 1
                success_at = None
                if attempt_n < max_attempts:
                    backoff_sec = min(3600, 30 * (2 ** (attempt_n - 1)))
                    next_retry_iso = (now_utc + timedelta(seconds=backoff_sec)).isoformat()
                    q_status = "RETRY_WAIT"
                    summary["retry_wait"] += 1
                else:
                    q_status = "FAILED_PERMANENT"
                    summary["failed_permanent"] += 1
            else:
                consec_fail = prev_fail
                success_at = None
                q_status = "UNAVAILABLE_UPSTREAM"
                summary["unavailable_upstream"] += 1

            with self.db.write_transaction() as conn:
                conn.execute(
                    """
                    UPDATE data_backfill_queue
                    SET status = ?,
                        attempt_count = ?,
                        next_retry_at = ?,
                        last_attempt_at = ?,
                        last_error = ?,
                        rows_written = ?,
                        source_attempted = ?,
                        updated_at = ?
                    WHERE queue_id = ?
                    """,
                    (
                        q_status, attempt_n, next_retry_iso, now_iso,
                        res.get("error"), int(res.get("rows_written") or 0),
                        res.get("source"), now_iso, qid,
                    ),
                )

            record_domain_watermark(
                self.db,
                sym,
                dom,
                source=res.get("source"),
                provenance_class=res.get("provenance_class"),
                status=res.get("domain_status") or "UNAVAILABLE",
                rows_count=int(res.get("total_rows") or 0),
                official_rows=int(res.get("official_rows") or 0),
                vendor_rows=int(res.get("vendor_rows") or 0),
                min_date=res.get("min_date"),
                max_date=res.get("max_date"),
                attempt_at=now_iso,
                success_at=success_at,
                next_retry_at=next_retry_iso,
                consecutive_failures=consec_fail,
                last_error=res.get("error"),
                error_code=res.get("error_code"),
                now_iso=now_iso,
            )

            summary["processed"] += 1
            summary["items"].append({
                "queue_id": qid,
                "symbol": sym,
                "domain": dom,
                "queue_status": q_status,
                "domain_status": res.get("domain_status"),
                "rows_written": int(res.get("rows_written") or 0),
                "total_rows": int(res.get("total_rows") or 0),
                "error": res.get("error"),
                "next_retry_at": next_retry_iso,
            })

        summary["touched_domains"] = sorted(touched_domains)
        if touched_domains:
            mark_domain_dirty(touched_domains)
        if persist_durable and summary["processed"] > 0:
            dsm = DurableStateManager.get_instance(db=self.db)
            if dsm.has_any_backend:
                dsm.flush_sync()
                if touched_domains and dsm.client.is_configured:
                    summary["durable_flush"] = dsm.flush_domain_deltas(domains=touched_domains)
        return summary
