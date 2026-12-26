"""
src/storage/cloud_snapshot.py
Compact columnar streaming cloud snapshot export for Render 512MB cold-start recovery.
Exports strictly active/watchlist/held equities, omits NULL keys, eliminates duplicate factors_daily,
and streams line-formatted JSON.gz (< 4.5 MB compressed).
"""

import gzip
import hashlib
import json
import logging
import os
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from src.data.price_policy import (
    sql_verified_live_analytics_filter,
    sql_verified_research_filter,
)
from src.storage.database import DatabaseManager
from src.storage.hydration import SNAPSHOT_PATH

logger = logging.getLogger(__name__)

PRIVATE_USER_TABLES = {
    "user_watchlists",
    "portfolio_accounts",
    "portfolio_positions",
    "portfolio_orders",
    "rebalance_proposals",
    "backtest_runs",
    "backtest_equity_curve",
    "real_closed_roundtrips",
    "real_open_holdings",
    "real_capital_ledger",
    "real_dp_charges",
    "real_trade_executions",
    "real_tradebook_audit_log",
    "push_subscriptions",
    "copilot_memory_episodes",
    "copilot_distillation_corpus",
    "llm_usage_telemetry",
    "external_api_telemetry",
    "telegram_config",
}

# Strictly public market, reference, and model-registry tables (never user/account/secret state)
EXPORTABLE_TABLES = [
    "securities_master",
    "screener_latest_mv",
    "ohlcv_daily",
    "quant_factors_daily",
    "market_catalysts",
    "index_daily",
    "fundamental_factors_daily",
    "financial_statements_annual",
    "financial_statements_quarterly",
    "company_financial_statements",
    "corporate_disclosures",
    "corporate_actions",
    "corporate_action_adjustments",
    "shareholding_patterns",
    "model_registry",
    "model_horizon_deployments",
    "supervisor_state",
    "ml_training_runs",
]

PUBLIC_SNAPSHOT_ALLOWLIST = frozenset(EXPORTABLE_TABLES)
REQUIRED_SNAPSHOT_TABLES = frozenset({"securities_master", "ohlcv_daily", "quant_factors_daily", "index_daily"})
SNAPSHOT_SCHEMA_VERSION = 24
COLUMNAR_TABLES = {"ohlcv_daily", "quant_factors_daily", "index_daily"}


def _get_active_symbol_set(conn) -> List[str]:
    syms = {
        str(r[0])
        for r in conn.execute(
            """
            SELECT symbol FROM securities_master
            WHERE COALESCE(is_active, 1) = 1
              AND COALESCE(instrument_type, 'EQ') IN ('EQ', 'BE', 'SM')
            """
        ).fetchall()
        if r and r[0]
    }
    return sorted(syms)


def export_cloud_snapshot(
    db: DatabaseManager,
    output_path: Optional[str] = None,
    tables: Optional[List[str]] = None,
    max_ohlcv_days: int = 120,
    max_factor_days: int = 10,
    research_only: bool = False,
) -> str:
    """
    Exports compact database state to a streaming compressed cloud snapshot (.json.gz).
    Uses columnar array encoding on high-volume time series + active equity filtering.
    Runtime seeds default to max_factor_days=10; research snapshots set research_only=True
    with deeper max_ohlcv_days / max_factor_days so 200-session lookbacks and 60D forward
    labels survive hydration.
    """
    target = output_path or SNAPSHOT_PATH
    os.makedirs(os.path.dirname(os.path.abspath(target)), exist_ok=True)
    target_tables = [
        t for t in (tables or EXPORTABLE_TABLES)
        if t in PUBLIC_SNAPSHOT_ALLOWLIST
    ]

    t0 = time.time()
    min_ohlcv_date: Optional[str] = None
    min_factor_date: Optional[str] = None

    with db.connection_scope(read_only=False) as conn:
        for req_tbl in sorted(REQUIRED_SNAPSHOT_TABLES):
            if req_tbl in target_tables:
                exists = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (req_tbl,)
                ).fetchone()
                if not exists:
                    raise RuntimeError(f"Required snapshot table {req_tbl!r} does not exist.")

        active_syms = _get_active_symbol_set(conn)
        sym_ph = ",".join(["?"] * len(active_syms)) if active_syms else "'__NONE__'"

        if research_only:
            live_ohlcv_pred = sql_verified_research_filter()
            live_ohlcv_o_pred = sql_verified_research_filter(alias="o")
        else:
            live_ohlcv_pred = sql_verified_live_analytics_filter()
            live_ohlcv_o_pred = sql_verified_live_analytics_filter(alias="o")

        if max_ohlcv_days > 0:
            date_cur = conn.execute(
                f"SELECT DISTINCT trading_date FROM ohlcv_daily WHERE {live_ohlcv_pred} ORDER BY trading_date DESC LIMIT ?",
                (max_ohlcv_days,),
            )
            cutoff_dates = [r[0] for r in date_cur.fetchall()]
            if cutoff_dates:
                min_ohlcv_date = cutoff_dates[-1]

        if max_factor_days > 0:
            factor_cur = conn.execute(
                f"""
                SELECT DISTINCT q.trading_date
                FROM quant_factors_daily q
                WHERE COALESCE(q.is_orphaned, 0) = 0
                  AND EXISTS (
                      SELECT 1 FROM ohlcv_daily o
                      WHERE o.symbol = q.symbol
                        AND o.trading_date = q.trading_date
                        AND {live_ohlcv_o_pred}
                  )
                ORDER BY q.trading_date DESC LIMIT ?
                """,
                (int(max_factor_days),),
            )
            f_dates = [r[0] for r in factor_cur.fetchall()]
            if f_dates:
                min_factor_date = f_dates[-1]

        tmp_target = target + f".tmp_{os.getpid()}"
        row_counts: Dict[str, int] = {}
        table_hashes: Dict[str, str] = {}
        try:
            with gzip.open(tmp_target, "wt", encoding="utf-8") as gz:
                gz.write("{\n")
                first_table = True

                for tbl in target_tables:
                    try:
                        cur = conn.execute(
                            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (tbl,)
                        )
                        if not cur.fetchone():
                            if tbl in REQUIRED_SNAPSHOT_TABLES:
                                raise RuntimeError(f"Required snapshot table {tbl!r} does not exist.")
                            continue

                        if tbl == "ohlcv_daily":
                            date_clause = "trading_date >= ? AND " if min_ohlcv_date else ""
                            query = (
                                f"SELECT symbol, trading_date, series, open, high, low, close, "
                                f"adj_close, adj_factor_cum, volume, turnover, delivery_qty, "
                                f"price_basis, is_synthetic, is_eligible_for_live_analytics, "
                                f"is_eligible_for_backtest, is_eligible_for_training, "
                                f"source, provenance_class, data_status, retrieval_timestamp "
                                f"FROM ohlcv_daily WHERE {date_clause}symbol IN ({sym_ph}) "
                                f"AND {live_ohlcv_pred} ORDER BY symbol, trading_date ASC"
                            )
                            params: tuple = tuple(([min_ohlcv_date] if min_ohlcv_date else []) + list(active_syms))
                        elif tbl == "quant_factors_daily":
                            date_clause = "q.trading_date >= ? AND " if min_factor_date else ""
                            query = (
                                f"SELECT q.symbol, q.trading_date, q.close_cache, q.adj_close_cache, "
                                f"q.ret_1d, q.ret_5d, q.ret_20d, q.sma_20, q.sma_50, q.sma_200, "
                                f"q.vol_20d_annualized, q.volatility_annualized, q.rsi_14, q.momentum_1y, "
                                f"q.beta_60d_nifty, q.volume_ratio_20d, q.volume_zscore_50d, "
                                f"q.ttm_pe, q.roe_pct, q.debt_to_equity, q.opm_pct, q.trend_regime "
                                f"FROM quant_factors_daily q "
                                f"WHERE {date_clause}q.symbol IN ({sym_ph}) "
                                f"AND COALESCE(q.is_orphaned, 0) = 0 "
                                f"AND EXISTS ("
                                f"    SELECT 1 FROM ohlcv_daily o "
                                f"    WHERE o.symbol = q.symbol "
                                f"      AND o.trading_date = q.trading_date "
                                f"      AND {live_ohlcv_o_pred}"
                                f") ORDER BY q.symbol, q.trading_date ASC"
                            )
                            params = tuple(([min_factor_date] if min_factor_date else []) + list(active_syms))
                        elif tbl == "screener_latest_mv":
                            live_ohlcv_o2_pred = sql_verified_live_analytics_filter("o2")
                            query = (
                                f"SELECT m.* "
                                f"FROM screener_latest_mv m "
                                f"JOIN quant_factors_daily q ON q.symbol = m.symbol AND q.trading_date = m.as_of_date "
                                f"JOIN ohlcv_daily o ON o.symbol = m.symbol AND o.trading_date = m.as_of_date "
                                f"JOIN securities_master s ON s.symbol = m.symbol "
                                f"WHERE m.symbol IN ({sym_ph}) "
                                f"  AND COALESCE(q.is_orphaned, 0) = 0 "
                                f"  AND s.is_active = 1 "
                                f"  AND COALESCE(s.instrument_type, 'EQ') = 'EQ' "
                                f"  AND {live_ohlcv_o_pred} "
                                f"  AND m.as_of_date = ("
                                f"      SELECT MAX(q2.trading_date) "
                                f"      FROM quant_factors_daily q2 "
                                f"      JOIN ohlcv_daily o2 ON o2.symbol = q2.symbol AND o2.trading_date = q2.trading_date "
                                f"      JOIN securities_master s2 ON s2.symbol = q2.symbol "
                                f"      WHERE COALESCE(q2.is_orphaned, 0) = 0 "
                                f"        AND s2.is_active = 1 "
                                f"        AND COALESCE(s2.instrument_type, 'EQ') = 'EQ' "
                                f"        AND {live_ohlcv_o2_pred}"
                                f"  ) "
                                f"ORDER BY m.rank ASC"
                            )
                            params = tuple(active_syms)
                        elif tbl == "index_daily" and min_ohlcv_date:
                            query = "SELECT * FROM index_daily WHERE trading_date >= ? ORDER BY index_name, trading_date ASC"
                            params = (min_ohlcv_date,)
                        elif tbl == "corporate_disclosures":
                            query = "SELECT * FROM corporate_disclosures ORDER BY broadcast_timestamp DESC LIMIT 500"
                            params = ()
                        elif tbl == "market_catalysts":
                            query = "SELECT * FROM market_catalysts ORDER BY triggered_at DESC LIMIT 400"
                            params = ()
                        elif tbl == "ml_training_runs":
                            query = "SELECT * FROM ml_training_runs ORDER BY trained_at DESC LIMIT 60"
                            params = ()
                        else:
                            query = f"SELECT * FROM {tbl}"
                            params = ()

                        row_cur = conn.execute(query, params)
                        col_names = [col[0] for col in row_cur.description] if row_cur.description else []

                        if not first_table:
                            gz.write(",\n")
                        first_table = False

                        count = 0
                        first_row = True
                        chunk_size = 5000
                        tbl_hasher = hashlib.sha256()

                        if tbl in COLUMNAR_TABLES:
                            gz.write(f'  "{tbl}": {{\n')
                            cols_json = json.dumps(col_names)
                            tbl_hasher.update(cols_json.encode("utf-8"))
                            gz.write(f'    "__cols__": {cols_json},\n')
                            gz.write('    "__rows__": [\n')
                            while True:
                                rows = row_cur.fetchmany(chunk_size)
                                if not rows:
                                    break
                                for r in rows:
                                    if not first_row:
                                        gz.write(",\n")
                                    first_row = False
                                    row_json = json.dumps(list(r), separators=(",", ":"), default=str)
                                    tbl_hasher.update(row_json.encode("utf-8"))
                                    gz.write("      " + row_json)
                                    count += 1
                            gz.write("\n    ]\n  }")
                        else:
                            gz.write(f'  "{tbl}": [\n')
                            while True:
                                rows = row_cur.fetchmany(chunk_size)
                                if not rows:
                                    break
                                for r in rows:
                                    if not first_row:
                                        gz.write(",\n")
                                    first_row = False
                                    row_dict = {k: v for k, v in zip(col_names, r) if v is not None}
                                    row_json = json.dumps(row_dict, separators=(",", ":"), default=str)
                                    tbl_hasher.update(row_json.encode("utf-8"))
                                    gz.write("    " + row_json)
                                    count += 1
                            gz.write("\n  ]")

                        row_counts[tbl] = count
                        table_hashes[tbl] = tbl_hasher.hexdigest()
                        logger.info(f"Exported {count} records from {tbl} to snapshot.")
                    except Exception as e:
                        if tbl in REQUIRED_SNAPSHOT_TABLES:
                            raise RuntimeError(f"Required snapshot table {tbl!r} export failed: {e}") from e
                        logger.warning(f"Skipping optional table {tbl} during snapshot export: {e}")

                max_ohlcv_row = conn.execute(
                    f"SELECT MIN(trading_date), MAX(trading_date) FROM ohlcv_daily WHERE {live_ohlcv_pred}"
                ).fetchone()
                max_fac_row = conn.execute(
                    f"""
                    SELECT MIN(q.trading_date), MAX(q.trading_date)
                    FROM quant_factors_daily q
                    WHERE COALESCE(q.is_orphaned, 0) = 0
                      AND EXISTS (
                          SELECT 1 FROM ohlcv_daily o
                          WHERE o.symbol = q.symbol
                            AND o.trading_date = q.trading_date
                            AND {live_ohlcv_o_pred}
                      )
                    """
                ).fetchone()
                schema_ver = SNAPSHOT_SCHEMA_VERSION
                try:
                    mig_row = conn.execute(
                        "SELECT MAX(CAST(SUBSTR(migration_id, 1, 4) AS INTEGER)) FROM schema_migrations WHERE status = 'APPLIED'"
                    ).fetchone()
                    if mig_row and mig_row[0]:
                        schema_ver = int(mig_row[0])
                except Exception:
                    pass

                metadata_body = {
                    "generated_at": datetime.now(timezone.utc).isoformat(),
                    "schema_version": schema_ver,
                    "source_date_range": {
                        "min_ohlcv_date": min_ohlcv_date or (max_ohlcv_row[0] if max_ohlcv_row else None),
                        "max_ohlcv_date": max_ohlcv_row[1] if max_ohlcv_row else None,
                        "min_factors_date": min_factor_date or (max_fac_row[0] if max_fac_row else None),
                        "max_factors_date": max_fac_row[1] if max_fac_row else None,
                    },
                    "row_counts": row_counts,
                    "table_hashes": table_hashes,
                }
                metadata_checksum = hashlib.sha256(
                    json.dumps(metadata_body, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
                ).hexdigest()
                metadata = {**metadata_body, "checksum": metadata_checksum}
                if not first_table:
                    gz.write(",\n")
                gz.write(f'  "__metadata__": {json.dumps(metadata, separators=(",", ":"), default=str)}\n')
                gz.write("}\n")
        except Exception:
            if os.path.exists(tmp_target):
                try:
                    os.remove(tmp_target)
                except OSError:
                    pass
            raise

    if os.path.exists(tmp_target):
        os.replace(tmp_target, target)

    elapsed = time.time() - t0
    size_mb = os.path.getsize(target) / (1024 * 1024)
    logger.info(
        f"Compact cloud snapshot exported to {target} ({size_mb:.2f} MB in {elapsed:.2f}s)."
    )
    return target


def export_research_snapshot(
    db: DatabaseManager,
    output_path: str,
    max_ohlcv_days: int = 750,
    max_factor_days: int = 500,
) -> str:
    """
    Exports a research-grade verified snapshot for offline / GitHub Actions ML training.
    Separates multi-hundred-session verified OHLCV + factor history (required for
    200-session official lookbacks and 60D forward labels) from the < 4.5 MB Render
    runtime seed.
    """
    return export_cloud_snapshot(
        db=db,
        output_path=output_path,
        max_ohlcv_days=max_ohlcv_days,
        max_factor_days=max_factor_days,
        research_only=True,
    )
