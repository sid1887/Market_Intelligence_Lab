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
SNAPSHOT_SCHEMA_VERSION = 22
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
) -> str:
    """
    Exports compact database state to a streaming compressed cloud snapshot (.json.gz).
    Uses columnar array encoding on high-volume time series + active equity filtering.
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
        active_syms = _get_active_symbol_set(conn)
        sym_ph = ",".join(["?"] * len(active_syms)) if active_syms else "'__NONE__'"

        if max_ohlcv_days > 0:
            date_cur = conn.execute(
                "SELECT DISTINCT trading_date FROM ohlcv_daily ORDER BY trading_date DESC LIMIT ?",
                (max_ohlcv_days,),
            )
            cutoff_dates = [r[0] for r in date_cur.fetchall()]
            if cutoff_dates:
                min_ohlcv_date = cutoff_dates[-1]

            factor_cur = conn.execute(
                "SELECT DISTINCT trading_date FROM quant_factors_daily ORDER BY trading_date DESC LIMIT 10"
            )
            f_dates = [r[0] for r in factor_cur.fetchall()]
            if f_dates:
                min_factor_date = f_dates[-1]

        tmp_target = target + f".tmp_{os.getpid()}"
        row_counts: Dict[str, int] = {}
        table_hashes: Dict[str, str] = {}
        with gzip.open(tmp_target, "wt", encoding="utf-8") as gz:
            gz.write("{\n")
            first_table = True

            for tbl in target_tables:
                try:
                    cur = conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (tbl,)
                    )
                    if not cur.fetchone():
                        continue

                    if tbl == "ohlcv_daily" and min_ohlcv_date:
                        query = (
                            f"SELECT symbol, trading_date, series, open, high, low, close, "
                            f"adj_close, adj_factor_cum, volume, turnover, delivery_qty, "
                            f"source, provenance_class, data_status "
                            f"FROM ohlcv_daily WHERE trading_date >= ? AND symbol IN ({sym_ph}) "
                            f"AND COALESCE(is_synthetic, 0) = 0 ORDER BY symbol, trading_date ASC"
                        )
                        params: tuple = tuple([min_ohlcv_date, *active_syms])
                    elif tbl == "quant_factors_daily" and min_factor_date:
                        query = (
                            f"SELECT symbol, trading_date, close_cache, adj_close_cache, "
                            f"ret_1d, ret_5d, ret_20d, sma_20, sma_50, sma_200, "
                            f"vol_20d_annualized, volatility_annualized, rsi_14, momentum_1y, "
                            f"beta_60d_nifty, volume_ratio_20d, volume_zscore_50d, "
                            f"ttm_pe, roe_pct, debt_to_equity, opm_pct, trend_regime "
                            f"FROM quant_factors_daily WHERE trading_date >= ? AND symbol IN ({sym_ph}) "
                            f"AND COALESCE(is_orphaned, 0) = 0 ORDER BY symbol, trading_date ASC"
                        )
                        params = tuple([min_factor_date, *active_syms])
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
                    elif tbl == "copilot_distillation_corpus":
                        query = "SELECT * FROM copilot_distillation_corpus ORDER BY id DESC LIMIT 1000"
                        params = ()
                    elif tbl == "llm_usage_telemetry":
                        query = "SELECT * FROM llm_usage_telemetry ORDER BY usage_date DESC LIMIT 100"
                        params = ()
                    elif tbl == "portfolio_orders":
                        query = "SELECT * FROM portfolio_orders ORDER BY executed_at DESC LIMIT 500"
                        params = ()
                    elif tbl == "backtest_runs":
                        query = "SELECT * FROM backtest_runs ORDER BY created_at DESC LIMIT 30"
                        params = ()
                    elif tbl == "external_api_telemetry":
                        query = "SELECT * FROM external_api_telemetry ORDER BY usage_date DESC LIMIT 100"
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
                    logger.warning(f"Skipping table {tbl} during snapshot export: {e}")

            max_ohlcv_row = conn.execute("SELECT MIN(trading_date), MAX(trading_date) FROM ohlcv_daily").fetchone()
            max_fac_row = conn.execute("SELECT MIN(trading_date), MAX(trading_date) FROM quant_factors_daily").fetchone()
            schema_ver = SNAPSHOT_SCHEMA_VERSION
            try:
                mig_row = conn.execute(
                    "SELECT MAX(CAST(SUBSTR(migration_id, 1, 4) AS INTEGER)) FROM schema_migrations WHERE status = 'APPLIED'"
                ).fetchone()
                if mig_row and mig_row[0]:
                    schema_ver = int(mig_row[0])
            except Exception:
                pass

            content_checksum = hashlib.sha256(
                json.dumps(table_hashes, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest()
            metadata = {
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
                "checksum": content_checksum,
            }
            if not first_table:
                gz.write(",\n")
            gz.write(f'  "__metadata__": {json.dumps(metadata, separators=(",", ":"), default=str)}\n')
            gz.write("}\n")

    if os.path.exists(tmp_target):
        os.replace(tmp_target, target)

    elapsed = time.time() - t0
    size_mb = os.path.getsize(target) / (1024 * 1024)
    logger.info(
        f"Compact cloud snapshot exported to {target} ({size_mb:.2f} MB in {elapsed:.2f}s)."
    )
    return target
