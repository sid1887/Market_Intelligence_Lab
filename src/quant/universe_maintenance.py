"""
src/quant/universe_maintenance.py

Standalone database maintenance, selectivity classification, materialized screener
cache builder, and post-EOD integrity auditor for Market Intelligence Lab.
Zero hardcoded symbol lists or synthetic fundamental defaults.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import pandas as pd

from src.storage.database import DatabaseManager

logger = logging.getLogger("MIL.UniverseMaintenance")


def refresh_selectivity_metadata(db: DatabaseManager) -> Dict[str, Any]:
    """
    Computes 20-day average daily turnover (adv_20d_cr) from ohlcv_daily and
    classifies SEBI-style cap tiers dynamically (Top 100 = LARGE, 101-250 = MID,
    251+ = SMALL) using real market_cap_inr_crore where available and cross-sectional
    ADV rank otherwise.
    """
    with db.get_connection() as conn:
        latest_row = conn.execute(
            "SELECT MAX(trading_date) FROM ohlcv_daily WHERE is_synthetic = 0 AND series = 'EQ'"
        ).fetchone()
        latest_dt = latest_row[0] if latest_row and latest_row[0] else None
        if not latest_dt:
            return {"updated": 0, "latest_date": None}

        rows = conn.execute(
            """
            WITH recent_dates AS (
                SELECT DISTINCT trading_date
                FROM ohlcv_daily
                WHERE is_synthetic = 0 AND series = 'EQ' AND trading_date <= ?
                ORDER BY trading_date DESC
                LIMIT 20
            ),
            adv AS (
                SELECT o.symbol,
                       ROUND(AVG(COALESCE(o.turnover, o.close * o.volume) / 10000000.0), 3) AS adv_20d_cr
                FROM ohlcv_daily o
                JOIN recent_dates rd ON o.trading_date = rd.trading_date
                WHERE o.is_synthetic = 0 AND o.series = 'EQ'
                GROUP BY o.symbol
            ),
            mcap AS (
                SELECT symbol, market_cap_inr_crore
                FROM (
                    SELECT symbol, market_cap_inr_crore,
                           ROW_NUMBER() OVER (PARTITION BY symbol ORDER BY trading_date DESC) AS rn
                    FROM fundamental_factors_daily
                    WHERE market_cap_inr_crore IS NOT NULL AND market_cap_inr_crore > 0
                )
                WHERE rn = 1
            )
            SELECT s.symbol,
                   COALESCE(s.is_nifty50, 0) AS is_nifty50,
                   adv.adv_20d_cr,
                   mcap.market_cap_inr_crore
            FROM securities_master s
            LEFT JOIN adv ON s.symbol = adv.symbol
            LEFT JOIN mcap ON s.symbol = mcap.symbol
            WHERE s.is_active = 1
            ORDER BY COALESCE(mcap.market_cap_inr_crore, 0) DESC,
                     COALESCE(s.is_nifty50, 0) DESC,
                     COALESCE(adv.adv_20d_cr, 0) DESC,
                     s.symbol ASC
            """,
            (latest_dt,),
        ).fetchall()

        updates = []
        tier_counts = {"LARGE": 0, "MID": 0, "SMALL": 0}
        for rank_idx, r in enumerate(rows, start=1):
            sym = str(r[0])
            is_n50 = int(r[1] or 0)
            adv_cr = float(r[2]) if r[2] is not None else None
            mcap_cr = float(r[3]) if r[3] is not None else None

            if is_n50 == 1 or (mcap_cr is not None and mcap_cr >= 20000.0) or rank_idx <= 100:
                tier = "LARGE"
            elif (mcap_cr is not None and mcap_cr >= 5000.0) or rank_idx <= 250:
                tier = "MID"
            else:
                tier = "SMALL"

            tier_counts[tier] += 1
            updates.append((adv_cr, tier, sym))

        if updates:
            conn.executemany(
                "UPDATE securities_master SET adv_20d_cr = ?, sebi_cap_tier = ? WHERE symbol = ?",
                updates,
            )
            conn.commit()

    return {"updated": len(updates), "latest_date": latest_dt, "tiers": tier_counts}


def run_post_eod_integrity_audit(db: DatabaseManager) -> Dict[str, Any]:
    """
    Audits post-EOD active universe coverage, total-return adj_close continuity,
    and quarterly financial unit integrity (₹ Crores), logging into data_integrity_audit_log.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    with db.get_connection() as conn:
        active_cnt = conn.execute(
            "SELECT COUNT(*) FROM securities_master WHERE is_active = 1"
        ).fetchone()[0]
        latest_dt = conn.execute(
            "SELECT MAX(trading_date) FROM quant_factors_daily WHERE COALESCE(is_orphaned, 0) = 0"
        ).fetchone()[0]
        eod_cnt = (
            conn.execute(
                "SELECT COUNT(DISTINCT symbol) FROM quant_factors_daily WHERE trading_date = ?",
                (latest_dt,),
            ).fetchone()[0]
            if latest_dt
            else 0
        )
        coverage_pct = round((eod_cnt / active_cnt) * 100.0, 2) if active_cnt > 0 else 0.0

        # Check for > 5x single-day adj_close jumps in last 10 sessions
        tr_anomalies = 0
        if latest_dt:
            tr_anomalies = conn.execute(
                """
                WITH recent AS (
                    SELECT symbol, trading_date, adj_close,
                           LAG(adj_close) OVER (PARTITION BY symbol ORDER BY trading_date) AS prev_adj
                    FROM ohlcv_daily
                    WHERE is_synthetic = 0 AND series = 'EQ'
                      AND trading_date >= date(?, '-20 days')
                      AND adj_close IS NOT NULL AND adj_close > 0
                )
                SELECT COUNT(*) FROM recent
                WHERE prev_adj > 0 AND (adj_close / prev_adj > 5.0 OR adj_close / prev_adj < 0.2)
                """,
                (latest_dt,),
            ).fetchone()[0]

        # Check for raw-Rupee unit leaks (> ₹10,000,000 Cr) in financial_statements_quarterly
        unit_anomalies = conn.execute(
            "SELECT COUNT(*) FROM financial_statements_quarterly WHERE ABS(revenue) > 10000000"
        ).fetchone()[0]

        from src.quant.eod_truth_auditor import run_comprehensive_eod_audit
        comp_audit = run_comprehensive_eod_audit(conn)

        status = "PASS"
        if coverage_pct < 90.0 or tr_anomalies > 0 or unit_anomalies > 0 or comp_audit.status != "PASS":
            status = "WARN" if comp_audit.status == "PASS" else "FAIL_GATE"

        details = {
            "latest_date": latest_dt,
            "active_universe_count": active_cnt,
            "eod_symbol_count": eod_cnt,
            "coverage_pct": coverage_pct,
            "tr_anomaly_count": tr_anomalies,
            "unit_anomaly_count": unit_anomalies,
            "comprehensive_status": comp_audit.status,
            "comprehensive_checks": comp_audit.checks,
            "comprehensive_violations": comp_audit.violations,
        }
        try:
            conn.execute(
                """
                INSERT INTO data_integrity_audit_log (
                    audit_date, active_universe_count, eod_symbol_count, coverage_pct,
                    tr_anomaly_count, unit_anomaly_count, status, details_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    latest_dt or now_iso[:10],
                    active_cnt,
                    eod_cnt,
                    coverage_pct,
                    tr_anomalies,
                    unit_anomalies,
                    status,
                    json.dumps(details),
                    now_iso,
                ),
            )
            conn.commit()
        except Exception as exc:
            logger.debug(f"Audit log insert notice: {exc}")

    return {"status": status, **details}


def expand_active_universe_from_ohlcv(
    db: DatabaseManager,
    min_sessions: int = 120,
    min_adv_cr: float = 1.0,
    max_new: int = 500,
) -> Dict[str, Any]:
    """
    Phase 4: Discovers liquid NSE EQ equities already present in ohlcv_daily that
    are not yet registered as active in securities_master, and activates them cleanly.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    with db.get_connection() as conn:
        latest_dt = conn.execute(
            "SELECT MAX(trading_date) FROM ohlcv_daily WHERE is_synthetic = 0 AND series = 'EQ'"
        ).fetchone()[0]
        if not latest_dt:
            return {"activated": 0}

        candidates = conn.execute(
            """
            SELECT o.symbol,
                   COUNT(*) AS n_bars,
                   ROUND(AVG(COALESCE(o.turnover, o.close * o.volume) / 10000000.0), 3) AS adv_cr
            FROM ohlcv_daily o
            LEFT JOIN securities_master s ON o.symbol = s.symbol
            WHERE o.is_synthetic = 0 AND o.series = 'EQ'
              AND o.trading_date >= date(?, '-365 days')
              AND (s.symbol IS NULL OR s.is_active = 0)
              AND COALESCE(s.delisting_date, '') = ''
            GROUP BY o.symbol
            HAVING n_bars >= ? AND adv_cr >= ?
            ORDER BY adv_cr DESC
            LIMIT ?
            """,
            (latest_dt, min_sessions, min_adv_cr, max_new),
        ).fetchall()

        if not candidates:
            return {"activated": 0}

        inserted = 0
        for sym, _, adv_cr in candidates:
            conn.execute(
                """
                INSERT INTO securities_master (
                    symbol, company_name, sector, is_active, adv_20d_cr, updated_at
                ) VALUES (?, ?, 'Equity', 1, ?, ?)
                ON CONFLICT(symbol) DO UPDATE SET
                    is_active = 1,
                    adv_20d_cr = COALESCE(excluded.adv_20d_cr, securities_master.adv_20d_cr),
                    updated_at = excluded.updated_at
                """,
                (str(sym), str(sym), float(adv_cr), now_iso),
            )
            inserted += 1
        conn.commit()

    return {"activated": inserted, "latest_date": latest_dt}


def materialize_screener_mv(db: DatabaseManager) -> Dict[str, Any]:
    """
    Materializes the latest FactorScreener output into screener_latest_mv so
    cold API /screener requests serve in < 25ms without heavy multi-table joins.
    """
    from src.data.price_policy import sql_verified_live_analytics_filter
    from src.quant.screener import FactorScreener
    from src.api.main import _serialize_screener_dataframe

    live_ohlcv_pred = sql_verified_live_analytics_filter("o")
    with db.get_connection() as conn:
        row = conn.execute(
            f"""
            SELECT MAX(q.trading_date)
            FROM quant_factors_daily q
            JOIN ohlcv_daily o ON o.symbol = q.symbol AND o.trading_date = q.trading_date
            JOIN securities_master s ON s.symbol = q.symbol
            WHERE COALESCE(q.is_orphaned, 0) = 0
              AND s.is_active = 1
              AND COALESCE(s.instrument_type, 'EQ') = 'EQ'
              AND {live_ohlcv_pred}
            """
        ).fetchone()
        latest_dt = str(row[0]) if row and row[0] else None

    if not latest_dt:
        return {"rows_materialized": 0, "as_of_date": None}

    screener = FactorScreener(db)
    df = screener.screen(
        trading_date=latest_dt,
        criteria={"sort_by": "composite_score"},
        include_watchlists=True,
        limit=2500,
        offset=0,
    )
    results = _serialize_screener_dataframe(df, start_rank=1)
    if not results:
        return {"rows_materialized": 0, "as_of_date": latest_dt}

    now_iso = datetime.now(timezone.utc).isoformat()
    mv_rows = [
        (
            str(item["symbol"]),
            latest_dt,
            int(item["rank"]),
            item.get("blended_score"),
            json.dumps(item, allow_nan=False),
            now_iso,
        )
        for item in results
    ]

    with db.get_connection() as conn:
        conn.execute("DELETE FROM screener_latest_mv")
        conn.executemany(
            """
            INSERT INTO screener_latest_mv (
                symbol, as_of_date, rank, blended_score, payload_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?)
            """,
            mv_rows,
        )
        conn.commit()

    return {"rows_materialized": len(mv_rows), "as_of_date": latest_dt}
