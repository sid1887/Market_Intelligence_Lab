#!/usr/bin/env python3
"""
scripts/b2_coverage_manifest.py
Read-only Phase B2 market-coverage gap manifest generator.
Strictly opens data/market_lab.db in read-only URI mode (?mode=ro) and never mutates DB or snapshots.
Reconciles index_daily NIFTY 50 PRI against the authoritative NSE session calendar (src.quant.calendar),
uses exact date anti-joins (respecting listing/delisting bounds), and separates factor-row presence
from required-feature completeness.
"""
from __future__ import annotations

import datetime
import json
import sqlite3
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List, Set

from src.data.price_policy import (
    sql_verified_live_analytics_filter,
    sql_verified_research_filter,
)
from src.quant.calendar import SPECIAL_TRADING_SESSIONS, is_trading_session


def _build_authoritative_nse_calendar(start_iso: str, end_iso: str) -> List[str]:
    d_cur = datetime.date.fromisoformat(start_iso)
    d_end = datetime.date.fromisoformat(end_iso)
    sessions: List[str] = []
    while d_cur <= d_end:
        d_str = d_cur.isoformat()
        is_sess, _ = is_trading_session(d_str)
        if is_sess:
            sessions.append(d_str)
        d_cur += datetime.timedelta(days=1)
    return sessions


def generate_manifest(
    db_path: str = "data/market_lab.db",
    out_path: str = "reports/b2_coverage_gap_manifest.json",
) -> Dict[str, Any]:
    uri = f"file:{Path(db_path).resolve()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row

    try:
        # 1. Reconcile index_daily NIFTY 50 PRI against authoritative NSE session calendar
        ohlcv_bounds = conn.execute(
            "SELECT MIN(trading_date), MAX(trading_date) FROM ohlcv_daily"
        ).fetchone()
        cal_min = ohlcv_bounds[0] or "2024-11-28"
        cal_max = ohlcv_bounds[1] or "2026-12-09"

        authoritative_sessions = _build_authoritative_nse_calendar(cal_min, cal_max)
        nifty_pri_dates = [
            r[0]
            for r in conn.execute(
                """
                SELECT DISTINCT trading_date
                FROM index_daily
                WHERE index_name = 'NIFTY 50' AND COALESCE(index_type, 'PRI') = 'PRI'
                  AND trading_date >= ? AND trading_date <= ?
                ORDER BY trading_date ASC
                """,
                (cal_min, cal_max),
            ).fetchall()
        ]
        auth_set = set(authoritative_sessions)
        pri_set = set(nifty_pri_dates)
        unexpected_in_nifty_pri = sorted(pri_set - auth_set)
        missing_from_nifty_pri = sorted(auth_set - pri_set)
        special_sessions_in_window = [d for d in authoritative_sessions if d in SPECIAL_TRADING_SESSIONS]

        latest_market_session = authoritative_sessions[-1]

        res_filter = sql_verified_research_filter(eligibility_col="is_eligible_for_training")
        res_filter_o = sql_verified_research_filter(alias="o", eligibility_col="is_eligible_for_training")

        latest_official_row = conn.execute(
            f"SELECT MAX(trading_date) FROM ohlcv_daily WHERE {res_filter}"
        ).fetchone()
        latest_official_session = latest_official_row[0] if latest_official_row else None

        # 2. Load securities_master
        sec_rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT symbol, company_name, isin, is_active,
                       instrument_type, listing_date, delisting_date
                FROM securities_master
                ORDER BY symbol ASC
                """
            ).fetchall()
        ]

        # 3. Exact date sets per symbol (raw and verified research)
        raw_dates_by_sym: Dict[str, Set[str]] = defaultdict(set)
        for r in conn.execute("SELECT symbol, trading_date FROM ohlcv_daily").fetchall():
            raw_dates_by_sym[r[0]].add(r[1])

        ver_dates_by_sym: Dict[str, Set[str]] = defaultdict(set)
        for r in conn.execute(f"SELECT symbol, trading_date FROM ohlcv_daily WHERE {res_filter}").fetchall():
            ver_dates_by_sym[r[0]].add(r[1])

        # Aggregate missing fields per symbol
        raw_stats: Dict[str, Dict[str, Any]] = {}
        for r in conn.execute(
            """
            SELECT symbol,
                   COUNT(*) AS raw_rows,
                   MIN(trading_date) AS raw_min_date,
                   MAX(trading_date) AS raw_max_date,
                   SUM(CASE WHEN open IS NULL OR high IS NULL OR low IS NULL OR close IS NULL OR close <= 0 THEN 1 ELSE 0 END) AS missing_ohlc,
                   SUM(CASE WHEN volume IS NULL OR volume < 0 THEN 1 ELSE 0 END) AS missing_volume,
                   SUM(CASE WHEN turnover IS NULL THEN 1 ELSE 0 END) AS missing_turnover,
                   SUM(CASE WHEN trades_count IS NULL THEN 1 ELSE 0 END) AS missing_trades_count,
                   SUM(CASE WHEN delivery_qty IS NULL THEN 1 ELSE 0 END) AS missing_delivery_qty,
                   SUM(CASE WHEN adj_close IS NULL THEN 1 ELSE 0 END) AS missing_adj_close
            FROM ohlcv_daily
            GROUP BY symbol
            """
        ).fetchall():
            raw_stats[r["symbol"]] = dict(r)

        live_filter = sql_verified_live_analytics_filter()
        live_stats: Dict[str, Dict[str, Any]] = {}
        for r in conn.execute(
            f"""
            SELECT symbol,
                   COUNT(*) AS verified_live_rows,
                   MIN(trading_date) AS live_min_date,
                   MAX(trading_date) AS live_max_date
            FROM ohlcv_daily
            WHERE {live_filter}
            GROUP BY symbol
            """
        ).fetchall():
            live_stats[r["symbol"]] = dict(r)

        # Provenance breakdown per symbol
        prov_by_sym: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
        for r in conn.execute(
            """
            SELECT symbol,
                   COALESCE(provenance_class, 'NULL') AS provenance_class,
                   COALESCE(source, 'NULL') AS source,
                   COALESCE(price_basis, 'NULL') AS price_basis,
                   COALESCE(data_status, 'NULL') AS data_status,
                   COALESCE(is_synthetic, 0) AS is_synthetic,
                   COUNT(*) AS rows,
                   MAX(trading_date) AS max_date
            FROM ohlcv_daily
            GROUP BY symbol, 2, 3, 4, 5, 6
            ORDER BY rows DESC
            """
        ).fetchall():
            prov_by_sym[r["symbol"]].append({
                "provenance_class": r["provenance_class"],
                "source": r["source"],
                "price_basis": r["price_basis"],
                "data_status": r["data_status"],
                "is_synthetic": int(r["is_synthetic"]),
                "rows": int(r["rows"]),
                "max_date": r["max_date"],
            })

        # Exact per-(symbol, trading_date) factor presence vs required-feature completeness
        exact_factor_gaps: Dict[str, Dict[str, int]] = {}
        for r in conn.execute(
            f"""
            SELECT o.symbol,
                   COUNT(*) AS eligible_official_rows,
                   SUM(CASE WHEN q.symbol IS NULL OR COALESCE(q.is_orphaned, 0) = 1 THEN 1 ELSE 0 END) AS missing_factor_rows,
                   SUM(CASE WHEN q.symbol IS NOT NULL AND COALESCE(q.is_orphaned, 0) = 0 AND (q.rsi_14 IS NULL OR q.sma_20 IS NULL OR q.ret_20d IS NULL) THEN 1 ELSE 0 END) AS incomplete_factor_rows
            FROM ohlcv_daily o
            LEFT JOIN quant_factors_daily q ON o.symbol = q.symbol AND o.trading_date = q.trading_date
            WHERE {res_filter_o}
            GROUP BY o.symbol
            """
        ).fetchall():
            exact_factor_gaps[r["symbol"]] = {
                "eligible_official_rows": int(r["eligible_official_rows"] or 0),
                "missing_factor_rows": int(r["missing_factor_rows"] or 0),
                "incomplete_factor_rows": int(r["incomplete_factor_rows"] or 0),
            }

        fac_stats: Dict[str, Dict[str, Any]] = {}
        for r in conn.execute(
            """
            SELECT symbol,
                   COUNT(*) AS factor_rows,
                   MIN(trading_date) AS factor_min_date,
                   MAX(trading_date) AS factor_max_date
            FROM quant_factors_daily
            WHERE COALESCE(is_orphaned, 0) = 0
            GROUP BY symbol
            """
        ).fetchall():
            fac_stats[r["symbol"]] = dict(r)

        same_session_live_latest = conn.execute(
            f"""
            SELECT COUNT(DISTINCT o.symbol)
            FROM ohlcv_daily o
            JOIN securities_master sm ON o.symbol = sm.symbol
            WHERE sm.is_active = 1 AND sm.instrument_type = 'EQ'
              AND o.trading_date = ?
              AND {sql_verified_live_analytics_filter(alias='o')}
            """,
            (latest_market_session,),
        ).fetchone()[0]

        same_session_official_latest = conn.execute(
            f"""
            SELECT COUNT(DISTINCT o.symbol)
            FROM ohlcv_daily o
            JOIN securities_master sm ON o.symbol = sm.symbol
            WHERE sm.is_active = 1 AND sm.instrument_type = 'EQ'
              AND o.trading_date = ?
              AND {res_filter_o}
            """,
            (latest_official_session,),
        ).fetchone()[0] if latest_official_session else 0

        # 4. Build per-symbol manifest using exact date anti-joins against authoritative NSE calendar
        symbols_manifest: List[Dict[str, Any]] = []
        partition_counts: Counter = Counter()
        exclusion_counts: Counter = Counter()

        for sec in sec_rows:
            sym = sec["symbol"]
            list_dt = sec["listing_date"]
            delist_dt = sec["delisting_date"]
            is_active = int(sec["is_active"] or 0)
            inst_type = str(sec["instrument_type"] or "")

            eff_start = max(cal_min, list_dt) if list_dt else cal_min
            eff_end = min(cal_max, delist_dt) if delist_dt else cal_max
            expected_dates = {d for d in authoritative_sessions if eff_start <= d <= eff_end}

            raw_set = raw_dates_by_sym.get(sym, set())
            ver_set = ver_dates_by_sym.get(sym, set())
            missing_raw_dates = sorted(expected_dates - raw_set)
            missing_ver_dates = sorted(expected_dates - ver_set)

            rs = raw_stats.get(sym, {})
            vl = live_stats.get(sym, {})
            fs = fac_stats.get(sym, {})
            fg = exact_factor_gaps.get(sym, {"eligible_official_rows": 0, "missing_factor_rows": 0, "incomplete_factor_rows": 0})
            provs = prov_by_sym.get(sym, [])

            raw_rows = len(raw_set)
            ver_res_rows = len(ver_set)
            ver_min = min(ver_set) if ver_set else None
            ver_max = max(ver_set) if ver_set else None
            fac_rows = int(fs.get("factor_rows", 0))

            missing_fields = {
                "ohlc": int(rs.get("missing_ohlc", 0)),
                "volume": int(rs.get("missing_volume", 0)),
                "turnover": int(rs.get("missing_turnover", 0)),
                "trades_count": int(rs.get("missing_trades_count", 0)),
                "delivery_qty": int(rs.get("missing_delivery_qty", 0)),
                "adj_close": int(rs.get("missing_adj_close", 0)),
            }

            has_vendor_adj = any(p["provenance_class"] == "VENDOR_ADJUSTED" for p in provs)
            has_vendor_obs = any(p["provenance_class"] in ("VENDOR_OBSERVED", "YFINANCE_BACKFILL", "THIRD_PARTY_PROXY") for p in provs)
            has_official = ver_res_rows > 0

            if not is_active or (delist_dt and delist_dt <= cal_max):
                exclusion_reason = "DELISTED_OR_INACTIVE"
                partition = "listing_delisting_cases"
            elif inst_type != "EQ":
                exclusion_reason = f"NON_EQ_INSTRUMENT:{inst_type}"
                partition = "listing_delisting_cases"
            elif raw_rows == 0:
                exclusion_reason = "NO_OHLCV_ROWS"
                partition = "unavailable_history"
            elif ver_res_rows == 0 and has_vendor_adj and not has_official:
                exclusion_reason = "VENDOR_ADJUSTED_EXCLUDED_NO_OFFICIAL"
                partition = "officially_recoverable"
            elif ver_res_rows == 0 and has_vendor_obs and not has_official:
                exclusion_reason = "VENDOR_OBSERVED_ONLY_NO_OFFICIAL"
                partition = "vendor_only_candidates"
            elif len(missing_ver_dates) > 0:
                if fg["missing_factor_rows"] > 0:
                    exclusion_reason = "STALE_OFFICIAL_AND_FACTOR_GAP"
                else:
                    exclusion_reason = "STALE_OFFICIAL_SESSION"
                partition = "officially_recoverable"
            elif fg["missing_factor_rows"] > 0 or fg["incomplete_factor_rows"] > 0:
                exclusion_reason = (
                    "FACTOR_ROW_MISSING_GAP" if fg["missing_factor_rows"] > 0 else "FACTOR_REQUIRED_FEATURE_INCOMPLETE"
                )
                partition = "factor_computation_gaps"
            else:
                exclusion_reason = "VERIFIED_CURRENT"
                partition = "verified_current"

            partition_counts[partition] += 1
            exclusion_counts[exclusion_reason] += 1

            symbols_manifest.append({
                "symbol": sym,
                "is_active": bool(is_active),
                "instrument_type": inst_type,
                "listing_date": list_dt,
                "delisting_date": delist_dt,
                "expected_sessions": len(expected_dates),
                "raw_rows": raw_rows,
                "raw_min_date": rs.get("raw_min_date"),
                "raw_max_date": rs.get("raw_max_date"),
                "verified_research_rows": ver_res_rows,
                "verified_min_date": ver_min,
                "verified_max_date": ver_max,
                "verified_live_rows": int(vl.get("verified_live_rows", 0)),
                "live_min_date": vl.get("live_min_date"),
                "live_max_date": vl.get("live_max_date"),
                "missing_sessions_raw": len(missing_raw_dates),
                "missing_sessions_verified": len(missing_ver_dates),
                "missing_verified_dates_sample": missing_ver_dates[:10] + (["..."] if len(missing_ver_dates) > 10 else []) + (missing_ver_dates[-5:] if len(missing_ver_dates) > 15 else []),
                "factor_rows": fac_rows,
                "factor_min_date": fs.get("factor_min_date"),
                "factor_max_date": fs.get("factor_max_date"),
                "eligible_official_factor_missing_rows": fg["missing_factor_rows"],
                "eligible_official_factor_incomplete_rows": fg["incomplete_factor_rows"],
                "missing_fields": missing_fields,
                "provenance_breakdown": provs,
                "exclusion_reason": exclusion_reason,
                "partition": partition,
            })

        total_missing_factor_rows = sum(s["eligible_official_factor_missing_rows"] for s in symbols_manifest)
        total_incomplete_factor_rows = sum(s["eligible_official_factor_incomplete_rows"] for s in symbols_manifest)

        summary = {
            "db_path": db_path,
            "calendar_reconciliation": {
                "window_min": cal_min,
                "window_max": cal_max,
                "authoritative_nse_sessions": len(authoritative_sessions),
                "nifty_50_pri_sessions_in_db": len(nifty_pri_dates),
                "special_sessions_preserved": special_sessions_in_window,
                "unexpected_dates_in_nifty_pri": unexpected_in_nifty_pri,
                "missing_dates_from_nifty_pri": missing_from_nifty_pri,
            },
            "latest_market_session": latest_market_session,
            "latest_official_session": latest_official_session,
            "securities_master_total": len(sec_rows),
            "active_eq_universe": sum(1 for s in sec_rows if int(s["is_active"] or 0) == 1 and str(s["instrument_type"] or "") == "EQ"),
            "same_session_verified_live_at_latest_market_session": int(same_session_live_latest),
            "same_session_verified_official_at_latest_official_session": int(same_session_official_latest),
            "factor_presence_vs_completeness": {
                "total_eligible_official_missing_factor_rows": total_missing_factor_rows,
                "total_eligible_official_incomplete_required_feature_rows": total_incomplete_factor_rows,
                "downstream_null_factor_treatment": {
                    "screener (src/quant/screener.py:427-482)": "Includes rows with null rsi_14/sma_20/ret_20d as long as COALESCE(is_orphaned,0)=0 and live analytics filter passes; returns NULLs unless user filters on those indicators.",
                    "research (src/ml/features/builder.py:129-162)": "Preserves NaN for missing ret_20d/rsi_14/dist_sma20 and lowers completeness_score; HistGradientBoosting handles NaN natively while linear/imputed pipelines drop or impute.",
                    "ml_trainer (src/quant/ml_trainer.py:350-375)": "Coalesces null ret_20d->0.0, rsi_14->50.0, and dist_sma->0.0 in build_raw_ml_features_df so rows remain trainable with neutral defaults.",
                },
            },
            "partition_counts": dict(partition_counts),
            "exclusion_counts": dict(exclusion_counts),
        }

        payload = {"summary": summary, "symbols": symbols_manifest}
        out_file = Path(out_path)
        out_file.parent.mkdir(parents=True, exist_ok=True)
        out_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return summary
    finally:
        conn.close()


if __name__ == "__main__":
    res = generate_manifest()
    print(json.dumps(res, indent=2))
