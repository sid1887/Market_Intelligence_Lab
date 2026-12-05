"""
src/quant/eod_truth_auditor.py
Comprehensive Post-EOD Integrity Auditor.
Scans quant_factors_daily, ohlcv_daily, screener_latest_mv, corporate_action_adjustments,
and index_daily to catch total-return jumps, volatility corruption, imputed-dummy collapse,
duplicate corporate actions, ETF leakage, and stale TRI benchmarks before snapshots ship.
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass, field
from typing import Dict, List


@dataclass
class IntegrityAuditReport:
    status: str                  # "PASS" | "FAIL_GATE"
    latest_eod_date: str
    checks: Dict[str, int] = field(default_factory=dict)
    violations: List[str] = field(default_factory=list)


def run_comprehensive_eod_audit(conn: sqlite3.Connection) -> IntegrityAuditReport:
    conn.row_factory = sqlite3.Row
    latest_eod = conn.execute(
        "SELECT MAX(trading_date) FROM ohlcv_daily WHERE series = 'EQ'"
    ).fetchone()[0] or ""

    checks: Dict[str, int] = {}
    violations: List[str] = []

    # 1. Total-Return Jump Anomaly (>+65% or <-65% single-day move in trailing 2Y)
    checks["tr_abs_ret_gt_65pct"] = int(conn.execute(
        """
        SELECT COUNT(*) FROM quant_factors_daily q
        JOIN securities_master s ON q.symbol = s.symbol
        WHERE s.is_active = 1 AND q.trading_date >= date(?, '-730 days')
          AND ABS(q.ret_1d) > 0.65 AND COALESCE(q.is_orphaned, 0) = 0
        """,
        (latest_eod,),
    ).fetchone()[0] or 0)
    if checks["tr_abs_ret_gt_65pct"] > 0:
        violations.append(f"Found {checks['tr_abs_ret_gt_65pct']} extreme adjusted daily moves (>65%).")

    # 2. Extreme Annualized Volatility Corruption (vol_20d_annualized > 2.0)
    checks["vol_20d_gt_200pct"] = int(conn.execute(
        """
        SELECT COUNT(*) FROM quant_factors_daily
        WHERE COALESCE(vol_20d_annualized, volatility_annualized, 0) > 2.0
          AND trading_date >= date(?, '-730 days')
        """,
        (latest_eod,),
    ).fetchone()[0] or 0)
    if checks["vol_20d_gt_200pct"] > 0:
        violations.append(f"Found {checks['vol_20d_gt_200pct']} corrupted vol > 200% rows.")

    # 3. Screener Materialized View Imputed-Dummy Collapse
    top_triplet_cnt = int(conn.execute(
        """
        SELECT COALESCE(MAX(cnt), 0) FROM (
            SELECT COUNT(*) AS cnt FROM screener_latest_mv m
            JOIN quant_factors_daily q ON m.symbol = q.symbol AND m.as_of_date = q.trading_date
            WHERE q.roe_pct IS NOT NULL AND q.debt_to_equity IS NOT NULL AND q.opm_pct IS NOT NULL
            GROUP BY ROUND(q.roe_pct, 2), ROUND(q.debt_to_equity, 2), ROUND(q.opm_pct, 2)
        )
        """
    ).fetchone()[0] or 0)
    checks["screener_identical_fundamental_cluster"] = top_triplet_cnt
    if top_triplet_cnt > 25:
        violations.append(f"Detected {top_triplet_cnt} symbols sharing identical fundamental triplet (imputed leak).")

    # 4. Duplicate Corporate Action Check
    checks["corp_action_duplicates"] = int(conn.execute(
        """
        SELECT COUNT(*) FROM (
            SELECT symbol, ex_date, COALESCE(action_category, action_type) AS cat, COUNT(*) c
            FROM corporate_action_adjustments
            GROUP BY symbol, ex_date, cat HAVING c > 1
        )
        """
    ).fetchone()[0] or 0)
    if checks["corp_action_duplicates"] > 0:
        violations.append(f"Found {checks['corp_action_duplicates']} duplicate corp action groups.")

    # 5. OHLCV vs Factor adj_close Desync Check on Latest Session
    checks["factor_ohlcv_adj_desync"] = int(conn.execute(
        """
        SELECT COUNT(*) FROM quant_factors_daily q
        JOIN ohlcv_daily o ON q.symbol = o.symbol AND q.trading_date = o.trading_date AND o.series = 'EQ'
        WHERE q.trading_date = ? AND o.adj_close > 0 AND q.adj_close_cache IS NOT NULL
          AND ABS(q.adj_close_cache - o.adj_close) / o.adj_close > 0.005
        """,
        (latest_eod,),
    ).fetchone()[0] or 0)
    if checks["factor_ohlcv_adj_desync"] > 0:
        violations.append(f"{checks['factor_ohlcv_adj_desync']} symbols have factor/ohlcv adj_close mismatch on {latest_eod}.")

    # 6. Synthetic & ETF Contamination in Active Screener MV
    checks["synthetic_or_etf_in_mv"] = int(conn.execute(
        """
        SELECT COUNT(*) FROM screener_latest_mv m
        JOIN securities_master s ON m.symbol = s.symbol
        WHERE COALESCE(s.instrument_type, 'EQ') NOT IN ('EQ', 'BE', 'SM')
        """
    ).fetchone()[0] or 0)
    if checks["synthetic_or_etf_in_mv"] > 0:
        violations.append(f"{checks['synthetic_or_etf_in_mv']} non-equity/ETF rows leaked into screener_latest_mv.")

    # 7. Benchmark TRI Staleness Check (lag behind latest EOD)
    tri_max = conn.execute(
        "SELECT MAX(trading_date) FROM index_daily WHERE index_name = 'NIFTY 50' AND index_type = 'TRI'"
    ).fetchone()[0] or ""
    checks["tri_lag_trigger"] = 1 if (latest_eod and tri_max < latest_eod) else 0
    if checks["tri_lag_trigger"]:
        violations.append(f"NIFTY 50 TRI stale ({tri_max} < EOD {latest_eod}).")

    status = "PASS" if not violations else "FAIL_GATE"
    return IntegrityAuditReport(status=status, latest_eod_date=latest_eod, checks=checks, violations=violations)
