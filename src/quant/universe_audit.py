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
            "active_job_id": active_job["job_id"] if active_job else None,
            "active_job_status": active_job["job_status"] if active_job else None,
            "message": msg,
        }

    if active_job:
        return {
            "status": "QUEUED",
            "symbol_in_universe": in_universe,
            "rows_count": 0,
            "latest_period": None,
            "latest_source": None,
            "active_job_id": active_job["job_id"],
            "active_job_status": active_job["job_status"],
            "message": f"Quarterly statement ingestion is active (Job {active_job['job_id']}, status={active_job['job_status']}).",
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
            "message": f"{sym} is not registered in the active equity universe (securities_master); no quarterly filings are stored or queued.",
        }

    return {
        "status": "NOT_INGESTED",
        "symbol_in_universe": True,
        "rows_count": 0,
        "latest_period": None,
        "latest_source": None,
        "active_job_id": None,
        "active_job_status": None,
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
    ohlcv_covered_out = ohlcv_covered if (ohlcv_agg and single_sym is None) else None
    factor_covered_out = factor_covered if (factor_agg and single_sym is None) else None
    return {
        "summary": {
            "active_universe_count": active_total,
            "common_verified_session_date": cov.get("common_session_date"),
            "common_verified_session_symbols": int(cov.get("same_session_verified_count") or 0),
            "latest_ohlcv_date": cov.get("latest_date"),
            "ohlcv_covered_symbols": ohlcv_covered_out,
            "ohlcv_missing_symbols": (active_total - ohlcv_covered_out) if ohlcv_covered_out is not None else None,
            "ohlcv_lt60_symbols": ohlcv_lt60 if ohlcv_covered_out is not None else None,
            "official_covered_symbols": official_covered if ohlcv_covered_out is not None else None,
            "vendor_only_symbols": vendor_only_syms if ohlcv_covered_out is not None else None,
            "factor_covered_symbols": factor_covered_out,
            "factor_missing_symbols": (active_total - factor_covered_out) if factor_covered_out is not None else None,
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
