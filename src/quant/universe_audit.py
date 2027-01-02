"""
Universe-wide read-only data quality inventory and financial statement semantic classifier.

Covers active equities across OHLCV provenance, factor coverage, quarterly statement
completeness, field-level missing vs. reported semantics, and truthful active job status.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Dict, List, Mapping, Optional, Tuple

from src.data.price_policy import sql_verified_live_analytics_filter, sql_verified_research_filter
from src.quant.screener import resolve_screener_date_coverage
from src.storage.database import DatabaseManager

# ₹10,000,000 Cr (₹100 lakh Cr/quarter) exceeds India's annual GDP, so any
# source_url IS NULL monetary value > 1e7 is unambiguously a legacy raw-Rupee
# row (1e7x Crores) rather than INR Crores.
RAW_RUPEE_UNIT_THRESHOLD_CR = 10_000_000.0


def _safe_float(val: Any, decimals: int = 2) -> Optional[float]:
    if val is None:
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if num != num or num in (float("inf"), float("-inf")):
        return None
    return round(num, decimals)


def classify_filing_source(source_url: Optional[str]) -> Dict[str, str]:
    """Classifies statement provenance into an explicit source label and kind."""
    if source_url is None:
        return {
            "filing_source_kind": "VENDOR_YFINANCE",
            "filing_source": "Vendor (yfinance / unattributed)",
        }
    raw = str(source_url).strip()
    if not raw:
        return {
            "filing_source_kind": "UNKNOWN",
            "filing_source": "Unattributed Import",
        }
    low = raw.lower()
    if low.startswith("http://") or low.startswith("https://"):
        host = low.split("//", 1)[1].split("/", 1)[0].removeprefix("www.")
        return {
            "filing_source_kind": "EXCHANGE_OR_IR",
            "filing_source": f"Company IR / Exchange ({host})",
        }
    if "yfinance" in low:
        return {
            "filing_source_kind": "VENDOR_YFINANCE",
            "filing_source": "Vendor (yfinance normalized)",
        }
    return {
        "filing_source_kind": "CUSTOM_PIPELINE",
        "filing_source": raw,
    }


def normalize_quarterly_statement_row(
    qr: Mapping[str, Any],
    sector: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Normalizes unit scale and assigns explicit field-level missing/corrupted vs. reported
    semantics for a single financial_statements_quarterly row.

    Distinguishes:
      - REPORTED: non-null numeric value (including genuine 0.0 when not in an unattributed/corrupted pattern)
      - FIELD_UNAVAILABLE: NULL in storage, all-zero NO_PNL_DATA, or Financial Services EBITDA=0 -> None
      - UNVERIFIED_ZERO_LEGACY: non-financial legacy 0.0 alongside nonzero revenue/profit where
        NOT NULL storage cannot distinguish breakeven 0.0 from an omitted line -> preserves 0.0
      - CORRUPTED_OR_UNAVAILABLE: revenue=0 & ebitda=0 & net_profit=0 while eps!=0 -> None
    """
    source_url = qr["source_url"] if "source_url" in qr.keys() else qr.get("source_url")
    src_info = classify_filing_source(source_url)
    is_financial_sector = bool(sector and "financial" in sector.lower())

    monetary_keys = (
        "revenue",
        "ebitda",
        "net_profit",
        "total_debt",
        "total_equity",
        "cash_flow_from_ops",
    )
    raw_monetary: Dict[str, Optional[float]] = {k: _safe_float(qr[k], 2) for k in monetary_keys}
    is_raw_rupee_row = source_url is None and any(
        v is not None and abs(v) > RAW_RUPEE_UNIT_THRESHOLD_CR for v in raw_monetary.values()
    )
    scale = 1e-7 if is_raw_rupee_row else 1.0

    def _scaled(key: str) -> Optional[float]:
        val = raw_monetary[key]
        if val is None:
            return None
        return round(val * scale, 2) if scale != 1.0 else val

    revenue = _scaled("revenue")
    ebitda = _scaled("ebitda")
    net_profit = _scaled("net_profit")
    eps = _safe_float(qr["eps"], 2)
    total_debt = _scaled("total_debt")
    total_equity = _scaled("total_equity")
    cash_flow_from_ops = _scaled("cash_flow_from_ops")

    pnl_vals = {"revenue": revenue, "ebitda": ebitda, "net_profit": net_profit, "eps": eps}
    field_statuses: Dict[str, str] = {
        k: ("REPORTED" if v is not None else "FIELD_UNAVAILABLE")
        for k, v in {**pnl_vals, "total_debt": total_debt, "total_equity": total_equity, "cash_flow_from_ops": cash_flow_from_ops}.items()
    }

    rev_z = revenue == 0.0
    eb_z = ebitda == 0.0
    pat_z = net_profit == 0.0
    eps_z = eps == 0.0

    if rev_z and eb_z and pat_z and eps_z:
        statement_status = "NO_PNL_DATA"
        for f in ("revenue", "ebitda", "net_profit", "eps"):
            field_statuses[f] = "FIELD_UNAVAILABLE"
        revenue = ebitda = net_profit = eps = None
    elif rev_z and eb_z and pat_z and eps is not None and eps != 0.0:
        statement_status = "CORRUPTED_OR_MISSING_PNL"
        for f in ("revenue", "ebitda", "net_profit"):
            field_statuses[f] = "CORRUPTED_OR_UNAVAILABLE"
        revenue = ebitda = net_profit = None
    else:
        unavailable_count = 0
        unverified_zero_count = 0
        if rev_z and ((net_profit is not None and net_profit != 0.0) or (eps is not None and eps != 0.0)):
            revenue = None
            field_statuses["revenue"] = "FIELD_UNAVAILABLE"
            unavailable_count += 1
        if eb_z and ((revenue is not None and revenue > 0.0) or (net_profit is not None and net_profit != 0.0)):
            if is_financial_sector:
                ebitda = None
                field_statuses["ebitda"] = "FIELD_UNAVAILABLE"
                unavailable_count += 1
            else:
                # Non-financials can legitimately report breakeven ₹0 Cr EBITDA; preserve numeric 0.0
                # while flagging that legacy NOT NULL storage cannot prove reported-zero vs omitted.
                field_statuses["ebitda"] = "UNVERIFIED_ZERO_LEGACY"
                unverified_zero_count += 1
        if eps_z and ((net_profit is not None and net_profit != 0.0) or (revenue is not None and revenue > 0.0 and ebitda is not None and ebitda != 0.0)):
            if is_financial_sector or src_info["filing_source_kind"] == "EXCHANGE_OR_IR":
                eps = None
                field_statuses["eps"] = "FIELD_UNAVAILABLE"
                unavailable_count += 1
            else:
                field_statuses["eps"] = "UNVERIFIED_ZERO_LEGACY"
                unverified_zero_count += 1
        if any(v is None for v in (revenue, ebitda, net_profit, eps)) or unavailable_count > 0:
            statement_status = "PARTIAL_FIELDS"
        elif unverified_zero_count > 0:
            statement_status = "UNVERIFIED_ZERO_FIELDS"
        else:
            statement_status = "COMPLETE"

    # Legacy imports with missing equity alongside missing P&L should also surface unavailable rather than 0
    if total_equity == 0.0 and statement_status in ("NO_PNL_DATA", "CORRUPTED_OR_MISSING_PNL"):
        total_equity = None
        field_statuses["total_equity"] = "FIELD_UNAVAILABLE"

    return {
        "period_end_date": qr["period_end_date"],
        "filing_date": qr["filing_date"],
        "is_audited": bool(qr["is_audited"]),
        "source_url": source_url,
        "filing_source": src_info["filing_source"],
        "filing_source_kind": src_info["filing_source_kind"],
        "statement_status": statement_status,
        "field_statuses": field_statuses,
        "revenue": revenue,
        "ebitda": ebitda,
        "net_profit": net_profit,
        "eps": eps,
        "total_debt": total_debt,
        "total_equity": total_equity,
        "cash_flow_from_ops": cash_flow_from_ops,
    }


def _find_active_job_for_symbol(conn: sqlite3.Connection, sym: str) -> Optional[Dict[str, str]]:
    """Checks durable job tables for a live QUEUED/RUNNING/PENDING job targeting sym."""
    norm_sym = sym.upper().strip()
    try:
        rows = conn.execute(
            """
            SELECT job_id, job_type, status, payload_json
            FROM job_runs
            WHERE UPPER(status) IN ('QUEUED', 'RUNNING', 'PENDING')
            ORDER BY created_at DESC
            LIMIT 50
            """
        ).fetchall()
        for r in rows:
            payload_str = str(r["payload_json"] or "").upper()
            if f'"{norm_sym}"' in payload_str or f":{norm_sym}" in payload_str:
                return {
                    "job_id": str(r["job_id"]),
                    "job_type": str(r["job_type"]),
                    "job_status": str(r["status"]),
                }
    except Exception:
        pass
    try:
        rows = conn.execute(
            """
            SELECT job_id, action_type, status, payload_json
            FROM supervisor_jobs
            WHERE UPPER(status) IN ('QUEUED', 'RUNNING', 'PENDING')
            ORDER BY created_at DESC
            LIMIT 50
            """
        ).fetchall()
        for r in rows:
            payload_str = str(r["payload_json"] or "").upper()
            if f'"{norm_sym}"' in payload_str or f":{norm_sym}" in payload_str:
                return {
                    "job_id": str(r["job_id"]),
                    "job_type": str(r["action_type"]),
                    "job_status": str(r["status"]),
                }
    except Exception:
        pass
    return None


def get_symbol_quarterly_status(
    conn: sqlite3.Connection,
    symbol: str,
    statements: Optional[List[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """
    Produces truthful, non-misleading quarterly ingestion status for /stocks/{symbol}/tearsheet.
    Never claims a symbol is queued unless a live job exists in job_runs or supervisor_jobs.
    """
    sym = symbol.upper().strip()
    sec = conn.execute(
        "SELECT is_active, sector FROM securities_master WHERE symbol = ?",
        (sym,),
    ).fetchone()
    in_universe = bool(sec and int(sec["is_active"] or 0) == 1)
    active_job = _find_active_job_for_symbol(conn, sym)

    wm_row = None
    bq_row = None
    try:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='data_domain_watermarks'").fetchone():
            wm_row = conn.execute(
                """
                SELECT status, source, provenance_class, last_attempt_at, last_success_at, next_retry_at, last_error, error_code
                FROM data_domain_watermarks WHERE symbol = ? AND domain = 'quarterly'
                """,
                (sym,),
            ).fetchone()
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='data_backfill_queue'").fetchone():
            bq_row = conn.execute(
                """
                SELECT queue_id, status, attempt_count, next_retry_at, last_attempt_at, last_error
                FROM data_backfill_queue WHERE symbol = ? AND domain = 'quarterly'
                """,
                (sym,),
            ).fetchone()
    except Exception:
        pass

    try:
        from src.storage.durable_state import DurableStateManager
        survives_redeploy = bool(DurableStateManager.get_instance().client.is_configured)
    except Exception:
        survives_redeploy = False

    q_id = active_job["job_id"] if active_job else (str(bq_row["queue_id"]) if bq_row and str(bq_row["status"]).upper() in ("PENDING", "IN_PROGRESS", "RETRY_WAIT") else None)
    q_st = active_job["job_status"] if active_job else (str(bq_row["status"]) if bq_row else None)
    next_retry = (wm_row["next_retry_at"] if wm_row and wm_row["next_retry_at"] else (bq_row["next_retry_at"] if bq_row else None))
    last_err = (wm_row["last_error"] if wm_row and wm_row["last_error"] else (bq_row["last_error"] if bq_row else None))
    last_success = wm_row["last_success_at"] if wm_row else None
    last_attempt = wm_row["last_attempt_at"] if wm_row and wm_row["last_attempt_at"] else (bq_row["last_attempt_at"] if bq_row else None)

    if statements:
        latest = statements[0]
        partial_statuses = [
            s.get("statement_status")
            for s in statements
            if s.get("statement_status") in ("PARTIAL_FIELDS", "CORRUPTED_OR_MISSING_PNL", "NO_PNL_DATA")
        ]
        if any(st == "CORRUPTED_OR_MISSING_PNL" for st in partial_statuses):
            status = "PARTIAL_CORRUPTED"
            msg = f"Quarterly records for {sym} contain missing or unscaled P&L fields in one or more quarters; unavailable fields are shown as —."
        elif partial_statuses:
            status = "AVAILABLE_PARTIAL"
            msg = f"{len(statements)} quarterly periods loaded for {sym}; missing line items are marked unavailable instead of ₹0."
        else:
            status = "AVAILABLE"
            msg = f"{len(statements)} quarterly periods loaded for {sym} from {latest.get('filing_source', 'warehouse')}."
        return {
            "status": status,
            "symbol_in_universe": in_universe,
            "rows_count": len(statements),
            "latest_period": latest.get("period_end_date"),
            "latest_source": latest.get("filing_source"),
            "active_job_id": q_id,
            "active_job_status": q_st,
            "queue_status": q_st,
            "last_success_at": last_success,
            "last_attempt_at": last_attempt,
            "next_retry_at": next_retry,
            "last_error": last_err,
            "survives_redeploy": survives_redeploy,
            "message": msg,
        }

    if active_job or (bq_row and str(bq_row["status"]).upper() in ("PENDING", "IN_PROGRESS", "RETRY_WAIT")):
        is_retry_wait = bool(bq_row and str(bq_row["status"]).upper() == "RETRY_WAIT")
        msg = (
            f"Quarterly statement backfill waiting to retry for {sym} (next retry: {next_retry or 'scheduled'}; error: {last_err or 'transient failure'})."
            if is_retry_wait
            else f"Quarterly statement ingestion is active (Job {q_id}, status={q_st})."
        )
        return {
            "status": "QUEUED",
            "symbol_in_universe": in_universe,
            "rows_count": 0,
            "latest_period": None,
            "latest_source": None,
            "active_job_id": q_id,
            "active_job_status": q_st,
            "queue_status": q_st,
            "last_success_at": last_success,
            "last_attempt_at": last_attempt,
            "next_retry_at": next_retry,
            "last_error": last_err,
            "survives_redeploy": survives_redeploy,
            "message": msg,
        }

    if not in_universe:
        return {
            "status": "NOT_IN_UNIVERSE",
            "symbol_in_universe": False,
            "rows_count": 0,
            "latest_period": None,
            "latest_source": None,
            "active_job_id": None,
            "active_job_status": None,
            "queue_status": q_st,
            "last_success_at": last_success,
            "last_attempt_at": last_attempt,
            "next_retry_at": next_retry,
            "last_error": last_err,
            "survives_redeploy": survives_redeploy,
            "message": f"{sym} is not registered in the active equity universe (securities_master); no quarterly filings are stored or queued.",
        }

    if (bq_row and str(bq_row["status"]).upper() == "FAILED_PERMANENT") or (wm_row and str(wm_row["status"]).upper() == "FAILED"):
        return {
            "status": "FAILED",
            "symbol_in_universe": True,
            "rows_count": 0,
            "latest_period": None,
            "latest_source": wm_row["source"] if wm_row else None,
            "active_job_id": None,
            "active_job_status": None,
            "queue_status": q_st,
            "last_success_at": last_success,
            "last_attempt_at": last_attempt,
            "next_retry_at": next_retry,
            "last_error": last_err or "Quarterly ingestion failed after retries.",
            "survives_redeploy": survives_redeploy,
            "message": f"Quarterly ingestion failed for {sym}: {last_err or 'provider error'}.",
        }

    if (bq_row and str(bq_row["status"]).upper() == "UNAVAILABLE_UPSTREAM") or (wm_row and str(wm_row["status"]).upper() in ("UNAVAILABLE", "NOT_SOURCED")):
        return {
            "status": "UNAVAILABLE",
            "symbol_in_universe": True,
            "rows_count": 0,
            "latest_period": None,
            "latest_source": wm_row["source"] if wm_row else None,
            "active_job_id": None,
            "active_job_status": None,
            "queue_status": q_st,
            "last_success_at": last_success,
            "last_attempt_at": last_attempt,
            "next_retry_at": next_retry,
            "last_error": last_err,
            "survives_redeploy": survives_redeploy,
            "message": f"No structured quarterly statements returned upstream for {sym} ({last_err or 'unavailable from exchange/vendor'}).",
        }

    return {
        "status": "NOT_INGESTED",
        "symbol_in_universe": True,
        "rows_count": 0,
        "latest_period": None,
        "latest_source": None,
        "active_job_id": None,
        "active_job_status": None,
        "queue_status": q_st,
        "last_success_at": last_success,
        "last_attempt_at": last_attempt,
        "next_retry_at": next_retry,
        "last_error": last_err,
        "survives_redeploy": survives_redeploy,
        "message": f"Discrete quarterly statements for {sym} have not yet been ingested from exchange filings; no background hydration job is currently queued.",
    }


def _summarize_symbol_quarterly(
    q_rows: List[sqlite3.Row],
    sector: Optional[str] = None,
) -> Tuple[str, Optional[str], List[str], List[str]]:
    if not q_rows:
        return "NOT_INGESTED", None, [], []
    normalized = [normalize_quarterly_statement_row(r, sector=sector) for r in q_rows]
    latest = normalized[0]
    sources = sorted({str(n.get("filing_source") or "Unknown") for n in normalized})
    missing_fields = sorted({
        f
        for n in normalized
        for f, st in (n.get("field_statuses") or {}).items()
        if st in ("FIELD_UNAVAILABLE", "CORRUPTED_OR_UNAVAILABLE") and f in ("revenue", "ebitda", "net_profit", "eps")
    })
    statuses = [n["statement_status"] for n in normalized]
    if any(s == "CORRUPTED_OR_MISSING_PNL" for s in statuses):
        q_class = "CORRUPTED_OR_MISSING_PNL"
    elif all(s == "NO_PNL_DATA" for s in statuses):
        q_class = "NO_PNL_DATA"
    elif all(s == "COMPLETE" for s in statuses):
        q_class = "COMPLETE"
    else:
        q_class = "PARTIAL_FIELDS"
    return q_class, latest.get("period_end_date"), sources, missing_fields


def build_universe_data_audit(
    db_path: str,
    symbol: Optional[str] = None,
    issue_only: bool = False,
    limit: Optional[int] = 100,
    offset: int = 0,
    include_symbol_scan: bool = True,
) -> Dict[str, Any]:
    """
    Produces a complete read-only data-quality inventory across the active universe (and an
    optional specific symbol), recording OHLCV provenance, factor coverage, quarterly statement
    anomalies, missing fields, latest dates, and live job status.
    """
    tr_filter = sql_verified_research_filter(eligibility_col="is_eligible_for_training")
    live_filter = sql_verified_live_analytics_filter()

    with DatabaseManager(db_path).get_readonly_connection() as conn:
        cov = resolve_screener_date_coverage(conn)
        sec_rows = conn.execute(
            "SELECT symbol, isin, company_name, sector FROM securities_master WHERE is_active = 1 ORDER BY symbol"
        ).fetchall()
        active_map: Dict[str, Dict[str, Any]] = {
            r["symbol"]: {
                "symbol": r["symbol"],
                "in_universe": True,
                "isin": r["isin"],
                "company_name": r["company_name"],
                "sector": r["sector"],
            }
            for r in sec_rows
        }

        single_sym = symbol.upper().strip() if symbol else None
        run_full_ohlcv_scan = include_symbol_scan and (single_sym is None or (limit is None or limit > 0))
        ohlcv_agg: Dict[str, Tuple[int, int, int, int, Optional[str], Optional[str]]] = {}
        factor_agg: Dict[str, Tuple[int, Optional[str]]] = {}
        if single_sym is not None and (not include_symbol_scan or limit == 1):
            for r in conn.execute(
                f"""
                SELECT symbol,
                       COUNT(*) AS total_rows,
                       SUM(CASE WHEN {tr_filter} THEN 1 ELSE 0 END) AS official_rows,
                       SUM(CASE WHEN provenance_class = 'VENDOR_OBSERVED' AND {live_filter} THEN 1 ELSE 0 END) AS vendor_obs_rows,
                       SUM(CASE WHEN provenance_class = 'VENDOR_ADJUSTED' THEN 1 ELSE 0 END) AS vendor_adj_rows,
                       MIN(trading_date) AS min_dt,
                       MAX(trading_date) AS max_dt
                FROM ohlcv_daily
                WHERE symbol = ?
                GROUP BY symbol
                """,
                (single_sym,),
            ).fetchall():
                ohlcv_agg[r["symbol"]] = (
                    int(r["total_rows"] or 0),
                    int(r["official_rows"] or 0),
                    int(r["vendor_obs_rows"] or 0),
                    int(r["vendor_adj_rows"] or 0),
                    r["min_dt"],
                    r["max_dt"],
                )
            for r in conn.execute(
                "SELECT symbol, COUNT(*) AS cnt, MAX(trading_date) AS max_dt FROM quant_factors_daily WHERE symbol = ? AND COALESCE(is_orphaned, 0) = 0 GROUP BY symbol",
                (single_sym,),
            ).fetchall():
                factor_agg[r["symbol"]] = (int(r["cnt"] or 0), r["max_dt"])
        elif run_full_ohlcv_scan:
            for r in conn.execute(
                f"""
                SELECT symbol,
                       COUNT(*) AS total_rows,
                       SUM(CASE WHEN {tr_filter} THEN 1 ELSE 0 END) AS official_rows,
                       SUM(CASE WHEN provenance_class = 'VENDOR_OBSERVED' AND {live_filter} THEN 1 ELSE 0 END) AS vendor_obs_rows,
                       SUM(CASE WHEN provenance_class = 'VENDOR_ADJUSTED' THEN 1 ELSE 0 END) AS vendor_adj_rows,
                       MIN(trading_date) AS min_dt,
                       MAX(trading_date) AS max_dt
                FROM ohlcv_daily
                GROUP BY symbol
                """
            ).fetchall():
                ohlcv_agg[r["symbol"]] = (
                    int(r["total_rows"] or 0),
                    int(r["official_rows"] or 0),
                    int(r["vendor_obs_rows"] or 0),
                    int(r["vendor_adj_rows"] or 0),
                    r["min_dt"],
                    r["max_dt"],
                )
            factor_agg = {
                r["symbol"]: (int(r["cnt"] or 0), r["max_dt"])
                for r in conn.execute(
                    "SELECT symbol, COUNT(*) AS cnt, MAX(trading_date) AS max_dt FROM quant_factors_daily WHERE COALESCE(is_orphaned, 0) = 0 GROUP BY symbol"
                ).fetchall()
            }

        q_by_sym: Dict[str, List[sqlite3.Row]] = {}
        for r in conn.execute(
            """
            SELECT symbol, period_end_date, filing_date, source_url, is_audited,
                   revenue, ebitda, net_profit, eps, total_debt, total_equity, cash_flow_from_ops
            FROM financial_statements_quarterly
            ORDER BY symbol, period_end_date DESC
            """
        ).fetchall():
            q_by_sym.setdefault(r["symbol"], []).append(r)

        q_anom_row = conn.execute(
            """
            SELECT
                COUNT(*) AS total_rows,
                COUNT(DISTINCT CASE WHEN symbol IN (SELECT symbol FROM securities_master WHERE is_active = 1) THEN symbol END) AS covered_syms,
                SUM(CASE WHEN COALESCE(revenue, 0) = 0 AND COALESCE(eps, 0) != 0 THEN 1 ELSE 0 END) AS rev_zero_eps_nz,
                SUM(CASE WHEN COALESCE(revenue, 0) > 0 AND COALESCE(ebitda, 0) = 0 THEN 1 ELSE 0 END) AS rev_pos_ebitda_zero,
                SUM(CASE WHEN COALESCE(revenue, 0) > 0 AND COALESCE(net_profit, 0) = 0 THEN 1 ELSE 0 END) AS rev_pos_pat_zero,
                SUM(CASE WHEN COALESCE(revenue, 0) = 0 AND COALESCE(ebitda, 0) = 0 AND COALESCE(net_profit, 0) = 0 AND COALESCE(eps, 0) = 0 THEN 1 ELSE 0 END) AS all_pnl_zero,
                SUM(CASE WHEN revenue IS NULL OR ebitda IS NULL OR net_profit IS NULL OR eps IS NULL THEN 1 ELSE 0 END) AS null_pnl_rows
            FROM financial_statements_quarterly
            WHERE symbol IN (SELECT symbol FROM securities_master WHERE is_active = 1)
            """
        ).fetchone()

        target_syms = sorted(active_map.keys())
        if symbol:
            norm_target = symbol.upper().strip()
            target_syms = [norm_target]

        records: List[Dict[str, Any]] = []
        ohlcv_covered = 0
        ohlcv_lt60 = 0
        official_covered = 0
        vendor_only_syms = 0
        factor_covered = 0
        q_status_counts: Dict[str, int] = {}

        # Compute global summary over all active symbols first
        for sym in active_map:
            if ohlcv_agg:
                o_tot, o_off, o_vo, o_va, _, _ = ohlcv_agg.get(sym, (0, 0, 0, 0, None, None))
                if o_tot > 0:
                    ohlcv_covered += 1
                if o_tot < 60:
                    ohlcv_lt60 += 1
                if o_off > 0:
                    official_covered += 1
                elif (o_vo + o_va) > 0:
                    vendor_only_syms += 1
            if factor_agg:
                f_cnt, _ = factor_agg.get(sym, (0, None))
                if f_cnt > 0:
                    factor_covered += 1
            q_cls, _, _, _ = _summarize_symbol_quarterly(q_by_sym.get(sym, []), sector=active_map[sym].get("sector"))
            q_status_counts[q_cls] = q_status_counts.get(q_cls, 0) + 1

        if limit == 0 and single_sym is None:
            target_syms = []

        for sym in target_syms:
            meta = active_map.get(sym, {
                "symbol": sym,
                "in_universe": False,
                "isin": None,
                "company_name": None,
                "sector": None,
            })
            o_tot, o_off, o_vo, o_va, o_min, o_max = ohlcv_agg.get(sym, (0, 0, 0, 0, None, None))
            f_cnt, f_max = factor_agg.get(sym, (0, None))
            q_rows = q_by_sym.get(sym, [])
            q_cls, q_latest_period, q_sources, missing_fields = _summarize_symbol_quarterly(q_rows, sector=meta.get("sector"))
            if not meta["in_universe"] and not q_rows:
                q_cls = "NOT_IN_UNIVERSE"

            latest_prov = (
                "EXCHANGE_OFFICIAL" if o_off > 0 and (o_vo + o_va) == 0
                else "MIXED_OFFICIAL_VENDOR" if o_off > 0 and (o_vo + o_va) > 0
                else "VENDOR_ONLY" if (o_vo + o_va) > 0
                else "NONE"
            )
            has_issue = (
                not meta["in_universe"]
                or o_tot < 60
                or f_cnt == 0
                or q_cls != "COMPLETE"
            )
            if issue_only and not has_issue:
                continue

            active_job = _find_active_job_for_symbol(conn, sym) if len(target_syms) <= 50 else None
            filing_status = (
                "QUEUED" if active_job
                else "NOT_IN_UNIVERSE" if not meta["in_universe"]
                else "AVAILABLE" if q_rows
                else "NOT_INGESTED"
            )
            records.append({
                "symbol": sym,
                "in_universe": meta["in_universe"],
                "isin": meta["isin"],
                "sector": meta["sector"],
                "ohlcv": {
                    "total_rows": o_tot,
                    "official_rows": o_off,
                    "vendor_observed_rows": o_vo,
                    "vendor_adjusted_rows": o_va,
                    "min_date": o_min,
                    "max_date": o_max,
                    "provenance_mix": latest_prov,
                },
                "factors": {
                    "rows": f_cnt,
                    "max_date": f_max,
                },
                "quarterly": {
                    "rows": len(q_rows),
                    "latest_period": q_latest_period,
                    "sources": q_sources,
                    "completeness": q_cls,
                    "missing_fields": missing_fields,
                },
                "filing_status": filing_status,
                "active_job_id": active_job["job_id"] if active_job else None,
            })

    total_matched = len(records)
    if limit is not None:
        if limit <= 0:
            sliced_records: List[Dict[str, Any]] = []
        else:
            sliced_records = records[max(0, offset): max(0, offset) + limit]
    else:
        sliced_records = records[max(0, offset):]

    active_total = len(active_map)
    q_covered = int(q_anom_row["covered_syms"] or 0) if q_anom_row else 0
    if not ohlcv_agg or single_sym is not None:
        # Compute accurate universe-wide aggregate coverage via fast SQL without per-symbol scan
        tr_filter_o = sql_verified_research_filter(alias="o", eligibility_col="is_eligible_for_training")
        with DatabaseManager(db_path).get_readonly_connection() as conn:
            agg_row = conn.execute(
                f"""
                WITH active AS (SELECT symbol FROM securities_master WHERE is_active = 1),
                sym_o AS (
                    SELECT o.symbol,
                           COUNT(*) AS tot,
                           SUM(CASE WHEN {tr_filter_o} THEN 1 ELSE 0 END) AS off_cnt,
                           SUM(CASE WHEN o.provenance_class IN ('VENDOR_OBSERVED', 'VENDOR_ADJUSTED') THEN 1 ELSE 0 END) AS vend_cnt
                    FROM ohlcv_daily o
                    JOIN active a ON a.symbol = o.symbol
                    GROUP BY o.symbol
                )
                SELECT
                    COUNT(*) AS covered,
                    SUM(CASE WHEN tot < 60 THEN 1 ELSE 0 END) AS lt60,
                    SUM(CASE WHEN off_cnt > 0 THEN 1 ELSE 0 END) AS off_cov,
                    SUM(CASE WHEN off_cnt = 0 AND vend_cnt > 0 THEN 1 ELSE 0 END) AS vend_only
                FROM sym_o
                """
            ).fetchone()
            fac_row = conn.execute(
                """
                SELECT COUNT(DISTINCT q.symbol)
                FROM quant_factors_daily q
                JOIN securities_master s ON s.symbol = q.symbol AND s.is_active = 1
                WHERE COALESCE(q.is_orphaned, 0) = 0
                """
            ).fetchone()
        ohlcv_covered_out = int(agg_row[0] or 0) if agg_row else 0
        ohlcv_lt60_out = (active_total - ohlcv_covered_out) + int(agg_row[1] or 0) if agg_row else active_total
        official_covered_out = int(agg_row[2] or 0) if agg_row else 0
        vendor_only_out = int(agg_row[3] or 0) if agg_row else 0
        factor_covered_out = int(fac_row[0] or 0) if fac_row else 0
    else:
        ohlcv_covered_out = ohlcv_covered
        ohlcv_lt60_out = ohlcv_lt60
        official_covered_out = official_covered
        vendor_only_out = vendor_only_syms
        factor_covered_out = factor_covered

    return {
        "summary": {
            "active_universe_count": active_total,
            "common_verified_session_date": cov.get("common_session_date"),
            "common_verified_session_symbols": int(cov.get("same_session_verified_count") or 0),
            "latest_ohlcv_date": cov.get("latest_date"),
            "ohlcv_covered_symbols": ohlcv_covered_out,
            "ohlcv_missing_symbols": active_total - ohlcv_covered_out,
            "ohlcv_lt60_symbols": ohlcv_lt60_out,
            "official_covered_symbols": official_covered_out,
            "vendor_only_symbols": vendor_only_out,
            "factor_covered_symbols": factor_covered_out,
            "factor_missing_symbols": active_total - factor_covered_out,
            "quarterly_covered_symbols": q_covered,
            "quarterly_missing_symbols": active_total - q_covered,
            "quarterly_rows_total": int(q_anom_row["total_rows"] or 0) if q_anom_row else 0,
            "quarterly_status_breakdown": q_status_counts,
            "quarterly_anomalies": {
                "rev_zero_eps_nonzero": int(q_anom_row["rev_zero_eps_nz"] or 0) if q_anom_row else 0,
                "ebitda_zero_with_revenue": int(q_anom_row["rev_pos_ebitda_zero"] or 0) if q_anom_row else 0,
                "net_profit_zero_with_revenue": int(q_anom_row["rev_pos_pat_zero"] or 0) if q_anom_row else 0,
                "all_pnl_zero": int(q_anom_row["all_pnl_zero"] or 0) if q_anom_row else 0,
                "null_pnl_rows": int(q_anom_row["null_pnl_rows"] or 0) if q_anom_row else 0,
            },
        },
        "total_matched": total_matched,
        "offset": max(0, offset),
        "limit": limit,
        "symbols": sliced_records,
    }


def build_domain_coverage_report(
    db_path: str,
    *,
    symbol: Optional[str] = None,
    domain: Optional[str] = None,
    status_filter: Optional[str] = None,
    limit: int = 100,
    offset: int = 0,
) -> Dict[str, Any]:
    """
    Produces the unified, API-backed domain coverage & persistence inspector payload across
    all 4 operational domains ('ohlcv', 'quarterly', 'factors', 'reference').
    Reveals source, provenance, row counts, date span, last sync, retry/error telemetry,
    active-universe distributions, and whether runtime data survives redeploys.
    """
    from datetime import date
    from src.data.domain_pipeline import DOMAIN_SOURCE_CATALOG, SUPPORTED_DOMAINS
    from src.storage.durable_state import DurableStateManager

    db = DatabaseManager(db_path)
    try:
        durability = DurableStateManager.get_instance(db=db).get_durability_summary()
    except Exception:
        durability = {
            "durable_state_status": "LOCAL_ONLY",
            "durable_backends_active": [],
            "azure_blob_configured": False,
            "survives_redeploy": False,
            "dirty_domains": [],
            "last_domain_flush_at": None,
        }

    survives_redeploy = bool(durability.get("survives_redeploy"))
    tr_filter = sql_verified_research_filter(alias="o", eligibility_col="is_eligible_for_training")
    live_filter = sql_verified_live_analytics_filter(alias="o")

    with db.get_readonly_connection() as conn:
        cov = resolve_screener_date_coverage(conn)
        sec_rows = conn.execute(
            "SELECT symbol, isin, company_name, sector FROM securities_master WHERE is_active = 1 ORDER BY symbol"
        ).fetchall()
        active_map = {r["symbol"]: dict(r) for r in sec_rows}
        active_total = len(active_map)

        # OHLCV aggregate per active symbol
        ohlcv_by_sym: Dict[str, Dict[str, Any]] = {}
        ohlcv_totals = {"rows": 0, "official_rows": 0, "vendor_rows": 0, "min_date": None, "max_date": None}
        for r in conn.execute(
            f"""
            SELECT o.symbol,
                   COUNT(*) AS tot,
                   SUM(CASE WHEN {tr_filter} THEN 1 ELSE 0 END) AS off_cnt,
                   SUM(CASE WHEN o.provenance_class IN ('VENDOR_OBSERVED','VENDOR_ADJUSTED') AND {live_filter} THEN 1 ELSE 0 END) AS vend_cnt,
                   MIN(o.trading_date) AS min_dt,
                   MAX(o.trading_date) AS max_dt
            FROM ohlcv_daily o
            JOIN securities_master s ON s.symbol = o.symbol AND s.is_active = 1
            GROUP BY o.symbol
            """
        ).fetchall():
            tot = int(r["tot"] or 0)
            off = int(r["off_cnt"] or 0)
            vend = int(r["vend_cnt"] or 0)
            ohlcv_totals["rows"] += tot
            ohlcv_totals["official_rows"] += off
            ohlcv_totals["vendor_rows"] += vend
            if r["min_dt"] and (ohlcv_totals["min_date"] is None or r["min_dt"] < ohlcv_totals["min_date"]):
                ohlcv_totals["min_date"] = r["min_dt"]
            if r["max_dt"] and (ohlcv_totals["max_date"] is None or r["max_dt"] > ohlcv_totals["max_date"]):
                ohlcv_totals["max_date"] = r["max_dt"]
            ohlcv_by_sym[r["symbol"]] = {
                "rows": tot,
                "official_rows": off,
                "vendor_rows": vend,
                "min_date": r["min_dt"],
                "max_date": r["max_dt"],
            }

        # Factors aggregate
        fac_by_sym: Dict[str, Dict[str, Any]] = {}
        fac_totals = {"rows": 0, "min_date": None, "max_date": None}
        for r in conn.execute(
            """
            SELECT q.symbol, COUNT(*) AS tot, MIN(trading_date) AS min_dt, MAX(trading_date) AS max_dt
            FROM quant_factors_daily q
            JOIN securities_master s ON s.symbol = q.symbol AND s.is_active = 1
            WHERE COALESCE(q.is_orphaned, 0) = 0
            GROUP BY q.symbol
            """
        ).fetchall():
            tot = int(r["tot"] or 0)
            fac_totals["rows"] += tot
            if r["min_dt"] and (fac_totals["min_date"] is None or r["min_dt"] < fac_totals["min_date"]):
                fac_totals["min_date"] = r["min_dt"]
            if r["max_dt"] and (fac_totals["max_date"] is None or r["max_dt"] > fac_totals["max_date"]):
                fac_totals["max_date"] = r["max_dt"]
            fac_by_sym[r["symbol"]] = {"rows": tot, "min_date": r["min_dt"], "max_date": r["max_dt"]}

        # Quarterly aggregate
        q_by_sym: Dict[str, List[sqlite3.Row]] = {}
        for r in conn.execute(
            """
            SELECT symbol, period_end_date, filing_date, source_url, is_audited,
                   revenue, ebitda, net_profit, eps, total_debt, total_equity, cash_flow_from_ops
            FROM financial_statements_quarterly
            ORDER BY symbol, period_end_date DESC
            """
        ).fetchall():
            q_by_sym.setdefault(r["symbol"], []).append(r)

        # Reference aggregate (corporate_actions + shareholding_patterns)
        ca_by_sym = {
            r[0]: (int(r[1] or 0), r[2], r[3])
            for r in conn.execute(
                "SELECT symbol, COUNT(*), MIN(ex_date), MAX(ex_date) FROM corporate_actions GROUP BY symbol"
            ).fetchall()
        }
        sh_by_sym = {
            r[0]: (int(r[1] or 0), r[2], r[3])
            for r in conn.execute(
                "SELECT symbol, COUNT(*), MIN(period_end_date), MAX(period_end_date) FROM shareholding_patterns GROUP BY symbol"
            ).fetchall()
        }

        # Watermarks + Queue
        wm_map: Dict[Tuple[str, str], Dict[str, Any]] = {}
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='data_domain_watermarks'").fetchone():
            for r in conn.execute("SELECT * FROM data_domain_watermarks").fetchall():
                wm_map[(r["symbol"], r["domain"])] = dict(r)

        bq_map: Dict[Tuple[str, str], Dict[str, Any]] = {}
        queue_counts: Dict[str, int] = {}
        recent_failures: List[Dict[str, Any]] = []
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='data_backfill_queue'").fetchone():
            for r in conn.execute("SELECT * FROM data_backfill_queue ORDER BY updated_at DESC").fetchall():
                d = dict(r)
                bq_map[(d["symbol"], d["domain"])] = d
                st = str(d.get("status") or "PENDING")
                queue_counts[st] = queue_counts.get(st, 0) + 1
                if st in ("RETRY_WAIT", "FAILED_PERMANENT", "UNAVAILABLE_UPSTREAM") and len(recent_failures) < 25:
                    recent_failures.append({
                        "symbol": d["symbol"],
                        "domain": d["domain"],
                        "queue_status": st,
                        "attempt_count": d["attempt_count"],
                        "next_retry_at": d["next_retry_at"],
                        "last_error": d["last_error"],
                        "updated_at": d["updated_at"],
                    })

        # Distributions across active universe
        depth_dist = {"0_bars": 0, "sparse_1_59": 0, "medium_60_239": 0, "partial_240_999": 0, "deep_1000_plus": 0}
        fresh_dist = {"current_within_7d": 0, "stale_8_30d": 0, "very_stale_gt30d": 0, "no_ohlcv": 0}
        max_mkt_str = ohlcv_totals["max_date"]
        max_mkt_dt = date.fromisoformat(max_mkt_str) if max_mkt_str else None

        domain_status_counts: Dict[str, Dict[str, int]] = {
            dom: {"CURRENT": 0, "STALE": 0, "PARTIAL": 0, "UNAVAILABLE": 0, "PENDING": 0, "FAILED": 0}
            for dom in SUPPORTED_DOMAINS
        }

        target_syms = sorted(active_map.keys())
        if symbol:
            norm_sym = symbol.upper().strip()
            target_syms = [norm_sym] if norm_sym in active_map else [norm_sym]

        # Build global distribution over active universe first
        sym_domain_rows: Dict[str, Dict[str, Dict[str, Any]]] = {}
        for sym in active_map:
            o = ohlcv_by_sym.get(sym)
            tot_o = o["rows"] if o else 0
            if tot_o == 0:
                depth_dist["0_bars"] += 1
                fresh_dist["no_ohlcv"] += 1
            else:
                if tot_o < 60:
                    depth_dist["sparse_1_59"] += 1
                elif tot_o < 240:
                    depth_dist["medium_60_239"] += 1
                elif tot_o < 1000:
                    depth_dist["partial_240_999"] += 1
                else:
                    depth_dist["deep_1000_plus"] += 1
                if max_mkt_dt and o["max_date"]:
                    gap = (max_mkt_dt - date.fromisoformat(o["max_date"])).days
                    if gap <= 7:
                        fresh_dist["current_within_7d"] += 1
                    elif gap <= 30:
                        fresh_dist["stale_8_30d"] += 1
                    else:
                        fresh_dist["very_stale_gt30d"] += 1

            # Classify each domain state for sym
            per_dom: Dict[str, Dict[str, Any]] = {}
            for dom in SUPPORTED_DOMAINS:
                wm = wm_map.get((sym, dom))
                bq = bq_map.get((sym, dom))
                q_st = str(bq["status"]).upper() if bq else None
                last_err = (wm["last_error"] if wm and wm.get("last_error") else (bq["last_error"] if bq else None))
                next_retry = (wm["next_retry_at"] if wm and wm.get("next_retry_at") else (bq["next_retry_at"] if bq else None))

                if dom == "ohlcv":
                    rows_c = tot_o
                    off_c = o["official_rows"] if o else 0
                    vend_c = o["vendor_rows"] if o else 0
                    min_d = o["min_date"] if o else None
                    max_d = o["max_date"] if o else None
                    prov = (
                        "EXCHANGE_OFFICIAL" if off_c > 0 and vend_c == 0
                        else "MIXED_OFFICIAL_VENDOR" if off_c > 0 and vend_c > 0
                        else "VENDOR_OBSERVED" if vend_c > 0 else "NONE"
                    )
                    src = (wm.get("source") if wm else None) or ("NSE_BHAVCOPY_ARCHIVE" if off_c > 0 else ("yfinance" if vend_c > 0 else "UNINGESTED"))
                    if rows_c > 0:
                        gap = (max_mkt_dt - date.fromisoformat(max_d)).days if (max_mkt_dt and max_d) else 0
                        if gap > 7:
                            st = "STALE"
                        elif rows_c < 240:
                            st = "PARTIAL"
                        else:
                            st = "CURRENT"
                    elif q_st in ("PENDING", "IN_PROGRESS", "RETRY_WAIT"):
                        st = "PENDING"
                    elif q_st == "FAILED_PERMANENT" or (wm and wm.get("status") == "FAILED"):
                        st = "FAILED"
                    else:
                        st = "UNAVAILABLE"
                elif dom == "quarterly":
                    qr = q_by_sym.get(sym, [])
                    rows_c = len(qr)
                    q_cls, q_latest, q_srcs, missing_f = _summarize_symbol_quarterly(qr, sector=active_map[sym].get("sector"))
                    min_d = qr[-1]["period_end_date"] if qr else None
                    max_d = q_latest
                    off_c = sum(1 for r in qr if r["source_url"] and str(r["source_url"]).lower().startswith("http"))
                    vend_c = rows_c - off_c
                    prov = (
                        "EXCHANGE_OFFICIAL_FILING" if off_c > 0 and vend_c == 0
                        else "MIXED_OFFICIAL_VENDOR" if off_c > 0 and vend_c > 0
                        else "VENDOR_YFINANCE" if vend_c > 0 else "NONE"
                    )
                    src = (wm.get("source") if wm else None) or (", ".join(q_srcs) if q_srcs else "UNINGESTED")
                    if rows_c > 0:
                        st = "CURRENT" if q_cls == "COMPLETE" else "PARTIAL"
                    elif q_st in ("PENDING", "IN_PROGRESS", "RETRY_WAIT"):
                        st = "PENDING"
                    elif q_st == "FAILED_PERMANENT" or (wm and wm.get("status") == "FAILED"):
                        st = "FAILED"
                    else:
                        st = "UNAVAILABLE"
                elif dom == "factors":
                    f_info = fac_by_sym.get(sym)
                    rows_c = f_info["rows"] if f_info else 0
                    off_c = rows_c
                    vend_c = 0
                    min_d = f_info["min_date"] if f_info else None
                    max_d = f_info["max_date"] if f_info else None
                    prov = "DERIVED_FROM_OHLCV" if rows_c > 0 else "NONE"
                    src = (wm.get("source") if wm else None) or ("vectorized_factor_calculator" if rows_c > 0 else "UNCOMPUTED")
                    if rows_c > 0:
                        gap = (max_mkt_dt - date.fromisoformat(max_d)).days if (max_mkt_dt and max_d) else 0
                        if gap > 7:
                            st = "STALE"
                        elif rows_c < min(20, tot_o):
                            st = "PARTIAL"
                        else:
                            st = "CURRENT"
                    elif q_st in ("PENDING", "IN_PROGRESS", "RETRY_WAIT"):
                        st = "PENDING"
                    elif q_st == "FAILED_PERMANENT" or (wm and wm.get("status") == "FAILED"):
                        st = "FAILED"
                    else:
                        st = "UNAVAILABLE"
                else:  # reference
                    ca_cnt, ca_min, ca_max = ca_by_sym.get(sym, (0, None, None))
                    sh_cnt, sh_min, sh_max = sh_by_sym.get(sym, (0, None, None))
                    rows_c = ca_cnt + sh_cnt
                    off_c = sh_cnt
                    vend_c = ca_cnt
                    min_d = min([d for d in (ca_min, sh_min) if d], default=None)
                    max_d = max([d for d in (ca_max, sh_max) if d], default=None)
                    prov = "EXCHANGE_OFFICIAL" if sh_cnt > 0 else ("VENDOR_PIT" if ca_cnt > 0 else "NONE")
                    src = (wm.get("source") if wm else None) or ("NSE+yfinance_pit" if rows_c > 0 else "UNINGESTED")
                    if sh_cnt > 0 and ca_cnt > 0:
                        st = "CURRENT"
                    elif rows_c > 0:
                        st = "PARTIAL"
                    elif q_st in ("PENDING", "IN_PROGRESS", "RETRY_WAIT"):
                        st = "PENDING"
                    elif q_st == "FAILED_PERMANENT" or (wm and wm.get("status") == "FAILED"):
                        st = "FAILED"
                    else:
                        st = "UNAVAILABLE"

                domain_status_counts[dom][st] = domain_status_counts[dom].get(st, 0) + 1
                per_dom[dom] = {
                    "domain": dom,
                    "status": st,
                    "source": src,
                    "provenance_class": prov,
                    "rows_count": rows_c,
                    "official_rows": off_c,
                    "vendor_rows": vend_c,
                    "min_date": min_d,
                    "max_date": max_d,
                    "last_attempt_at": wm.get("last_attempt_at") if wm else (bq.get("last_attempt_at") if bq else None),
                    "last_success_at": wm.get("last_success_at") if wm else None,
                    "next_retry_at": next_retry,
                    "last_error": last_err,
                    "queue_status": q_st,
                    "survives_redeploy": survives_redeploy,
                }
            sym_domain_rows[sym] = per_dom

        # Domain summary cards
        domain_cards: Dict[str, Dict[str, Any]] = {}
        ref_ca_tot = sum(v[0] for v in ca_by_sym.values())
        ref_sh_tot = sum(v[0] for v in sh_by_sym.values())
        q_tot_rows = sum(len(v) for v in q_by_sym.values())
        for dom in SUPPORTED_DOMAINS:
            counts = domain_status_counts[dom]
            covered = active_total - counts["UNAVAILABLE"] - counts["PENDING"] - counts["FAILED"]
            overall = (
                "FAILED" if counts["FAILED"] > 0 and covered == 0
                else "CURRENT" if covered == active_total and counts["STALE"] == 0 and counts["PARTIAL"] == 0
                else "PARTIAL" if covered > 0
                else "PENDING" if counts["PENDING"] > 0
                else "UNAVAILABLE"
            )
            if dom == "ohlcv":
                tot_r, off_r, vend_r, mn_d, mx_d = ohlcv_totals["rows"], ohlcv_totals["official_rows"], ohlcv_totals["vendor_rows"], ohlcv_totals["min_date"], ohlcv_totals["max_date"]
            elif dom == "quarterly":
                off_q_all = sum(1 for rows in q_by_sym.values() for r in rows if r["source_url"] and str(r["source_url"]).lower().startswith("http"))
                tot_r, off_r, vend_r = q_tot_rows, off_q_all, max(0, q_tot_rows - off_q_all)
                all_ped = [r["period_end_date"] for rows in q_by_sym.values() for r in rows if r["period_end_date"]]
                mn_d, mx_d = (min(all_ped) if all_ped else None), (max(all_ped) if all_ped else None)
            elif dom == "factors":
                tot_r, off_r, vend_r, mn_d, mx_d = fac_totals["rows"], fac_totals["rows"], 0, fac_totals["min_date"], fac_totals["max_date"]
            else:
                tot_r, off_r, vend_r, mn_d, mx_d = ref_ca_tot + ref_sh_tot, ref_sh_tot, ref_ca_tot, None, None

            dom_meta = (durability.get("domain_meta") or {}).get(dom) or {}
            domain_cards[dom] = {
                "domain": dom,
                "status": overall,
                "active_universe_count": active_total,
                "covered_symbols": max(0, covered),
                "status_breakdown": counts,
                "total_rows": tot_r,
                "official_rows": off_r,
                "vendor_rows": vend_r,
                "min_date": mn_d,
                "max_date": mx_d,
                "survives_redeploy": survives_redeploy,
                "persistence_mode": "AZURE_DURABLE_DELTA" if survives_redeploy else "EPHEMERAL_SQLITE_ONLY",
                "last_durable_sync_at": dom_meta.get("updated_at") or durability.get("last_domain_flush_at"),
                "source_catalog": DOMAIN_SOURCE_CATALOG.get(dom, {}),
            }

        # Filter symbol records
        matched_records: List[Dict[str, Any]] = []
        norm_dom = domain.lower().strip() if domain else None
        norm_status = status_filter.upper().strip() if status_filter else None
        for sym in target_syms:
            in_u = sym in active_map
            if not in_u and symbol is None:
                continue
            dom_map = sym_domain_rows.get(sym)
            if dom_map is None:
                dom_map = {
                    dom: {
                        "domain": dom,
                        "status": "NOT_IN_UNIVERSE",
                        "source": "NONE",
                        "provenance_class": "NONE",
                        "rows_count": 0,
                        "official_rows": 0,
                        "vendor_rows": 0,
                        "min_date": None,
                        "max_date": None,
                        "last_attempt_at": None,
                        "last_success_at": None,
                        "next_retry_at": None,
                        "last_error": None,
                        "queue_status": None,
                        "survives_redeploy": survives_redeploy,
                    }
                    for dom in SUPPORTED_DOMAINS
                }
            if norm_status:
                if norm_dom and norm_dom in dom_map:
                    if dom_map[norm_dom]["status"] != norm_status:
                        continue
                elif not any(v["status"] == norm_status for v in dom_map.values()):
                    continue
            meta = active_map.get(sym, {"symbol": sym, "isin": None, "company_name": None, "sector": None})
            matched_records.append({
                "symbol": sym,
                "in_universe": in_u,
                "isin": meta.get("isin"),
                "company_name": meta.get("company_name"),
                "sector": meta.get("sector"),
                "domains": ({norm_dom: dom_map[norm_dom]} if (norm_dom and norm_dom in dom_map) else dom_map),
            })

    sliced = matched_records[max(0, offset): max(0, offset) + max(0, limit)] if limit is not None else matched_records[max(0, offset):]
    return {
        "summary": {
            "active_universe_count": active_total,
            "common_verified_session_date": cov.get("common_session_date"),
            "common_verified_session_symbols": int(cov.get("same_session_verified_count") or 0),
            "latest_ohlcv_date": ohlcv_totals["max_date"],
            "ohlcv_depth_distribution": depth_dist,
            "ohlcv_freshness_distribution": fresh_dist,
            "domains": domain_cards,
            "durability": durability,
            "queue": {
                "counts": queue_counts,
                "recent_failures": recent_failures,
            },
            "sources": DOMAIN_SOURCE_CATALOG,
        },
        "total_matched": len(matched_records),
        "offset": max(0, offset),
        "limit": limit,
        "symbols": sliced,
    }
