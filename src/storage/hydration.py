"""
src/storage/hydration.py

Market Intelligence Lab — Cloud Database Auto-Hydration Engine (Render 512MB Guard).
Automatically hydrates SQLite tables, securities master, initial watchlists, and
pre-computes initial causal catalysts on fresh cloud deployments.
Unpacks pre-packaged data/cloud_seed_snapshot.json.gz in < 1 second on cold boot.
"""

import os
import gc
import json
import gzip
import hashlib
import hmac
import time
import threading
import logging
import sqlite3
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional, Tuple

from src.storage.database import DatabaseManager
from src.notifications.web_push import init_push_tables
from src.tasks.catalyst_engine import init_catalyst_tables, catalyst_engine
from src.data.universe_expander import UniverseExpander

logger = logging.getLogger("storage.hydration")

# Thread-safe in-memory hydration status
_hydration_status: str = "READY"
_hydration_degraded_reason: Optional[str] = None
_hydration_lock = threading.Lock()


def get_hydration_status() -> str:
    """Returns current cloud database hydration status: 'HYDRATING' or 'READY'."""
    with _hydration_lock:
        return _hydration_status


def set_hydration_status(status: str) -> None:
    """Sets hydration status thread-safely."""
    global _hydration_status
    with _hydration_lock:
        _hydration_status = status


def get_hydration_degraded_reason() -> Optional[str]:
    with _hydration_lock:
        return _hydration_degraded_reason


def set_hydration_degraded_reason(reason: Optional[str]) -> None:
    global _hydration_degraded_reason
    with _hydration_lock:
        _hydration_degraded_reason = reason

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
SNAPSHOT_PATH = os.path.join(ROOT_DIR, "data", "cloud_seed_snapshot.json.gz")

DEFAULT_WATCHLIST_SEED = [
    {"symbol": "SUZLON", "company_name": "Suzlon Energy Ltd", "sector": "Renewable Energy"},
    {"symbol": "TRIDENT", "company_name": "Trident Ltd", "sector": "Textiles / Paper"},
    {"symbol": "DRONACHRYA", "company_name": "Droneacharya Aerial Innovations Ltd", "sector": "Aerospace / Defense"},
    {"symbol": "MOREPENLAB", "company_name": "Morepen Laboratories Ltd", "sector": "Pharmaceuticals"},
    {"symbol": "RELIANCE", "company_name": "Reliance Industries Ltd.", "sector": "Energy"},
    {"symbol": "TCS", "company_name": "Tata Consultancy Services Ltd.", "sector": "Information Technology"},
    {"symbol": "HDFCBANK", "company_name": "HDFC Bank Ltd.", "sector": "Financial Services"},
]


def is_cloud_lightweight_mode() -> bool:
    """Returns True if running on Render or CLOUD_LIGHTWEIGHT_MODE is set."""
    return (
        os.getenv("RENDER", "").lower() in ("true", "1") or
        os.getenv("CLOUD_LIGHTWEIGHT_MODE", "").lower() in ("true", "1")
    )


def ensure_core_tables_exist(conn: sqlite3.Connection):
    """Guarantees all essential relational tables and indexes exist prior to snapshot hydration."""
    existing_fd = conn.execute(
        "SELECT type FROM sqlite_master WHERE name='factors_daily'"
    ).fetchone()
    if not existing_fd:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS factors_daily (
                symbol TEXT NOT NULL,
                trading_date TEXT NOT NULL,
                close REAL NOT NULL,
                adj_close REAL NOT NULL,
                volume INTEGER NOT NULL,
                adj_volume INTEGER NOT NULL,
                sessions_available INTEGER NOT NULL,
                burn_in_complete INTEGER NOT NULL,
                ret_1d REAL,
                ret_5d REAL,
                ret_20d REAL,
                sma_20 REAL,
                sma_50 REAL,
                sma_200 REAL,
                volatility_20d REAL,
                volatility_annualized REAL,
                rsi_14 REAL,
                momentum_1y REAL,
                trend_regime TEXT,
                updated_at TEXT,
                return_20d REAL DEFAULT NULL,
                PRIMARY KEY (symbol, trading_date)
            );
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_factors_daily_date ON factors_daily(trading_date);")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_factors_daily_sym ON factors_daily(symbol);")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS market_catalysts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL,
            company_name TEXT,
            sector TEXT,
            move_pct REAL NOT NULL,
            rvol REAL NOT NULL,
            classification TEXT NOT NULL,
            pillar1_price TEXT,
            pillar2_macro TEXT,
            pillar3_corp TEXT,
            pillar4_news TEXT,
            causal_headline TEXT NOT NULL,
            causal_bullets TEXT NOT NULL,
            triggered_at TEXT NOT NULL,
            push_sent INTEGER DEFAULT 0
        );
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_market_catalysts_sym ON market_catalysts(symbol);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_market_catalysts_date ON market_catalysts(triggered_at);")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS push_subscriptions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            endpoint TEXT UNIQUE NOT NULL,
            p256dh TEXT NOT NULL,
            auth TEXT NOT NULL,
            user_agent TEXT,
            created_at TEXT NOT NULL
        );
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS llm_usage_telemetry (
            usage_date TEXT NOT NULL,
            provider TEXT NOT NULL,
            model_id TEXT NOT NULL,
            requests_used INTEGER DEFAULT 0,
            prompt_tokens INTEGER DEFAULT 0,
            completion_tokens INTEGER DEFAULT 0,
            total_tokens INTEGER DEFAULT 0,
            remaining_requests_header INTEGER,
            remaining_tokens_header INTEGER,
            daily_request_limit INTEGER NOT NULL,
            daily_token_limit INTEGER NOT NULL,
            last_used_at TEXT,
            PRIMARY KEY (usage_date, model_id)
        );
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS copilot_distillation_corpus (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created_at TEXT NOT NULL,
            intent TEXT NOT NULL,
            symbol TEXT NOT NULL,
            sector TEXT,
            user_prompt TEXT NOT NULL,
            abstracted_prompt TEXT NOT NULL,
            telemetry_features_json TEXT NOT NULL,
            teacher_model TEXT NOT NULL,
            teacher_response TEXT NOT NULL,
            abstracted_template TEXT NOT NULL,
            tokens_total INTEGER DEFAULT 0
        );
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_distill_intent ON copilot_distillation_corpus(intent);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_distill_symbol ON copilot_distillation_corpus(symbol);")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS shareholding_patterns (
            symbol TEXT NOT NULL,
            period_end_date TEXT NOT NULL,
            eligible_from_date TEXT NOT NULL,
            promoter_pct REAL DEFAULT 0.0,
            fii_pct REAL DEFAULT 0.0,
            dii_pct REAL DEFAULT 0.0,
            promoter_pledge_pct REAL DEFAULT 0.0,
            source TEXT DEFAULT 'yfinance_pit',
            retrieval_timestamp TEXT,
            PRIMARY KEY (symbol, period_end_date)
        );
    """)

    ensure_domain_pipeline_tables(conn)


def ensure_domain_pipeline_tables(conn: sqlite3.Connection) -> None:
    """
    Guarantees durable per-symbol/domain watermarks and resumable backfill queue tables exist.
    Safe and idempotent; does not alter PRAGMA user_version or snapshot schema_version=25.
    """
    conn.execute("""
        CREATE TABLE IF NOT EXISTS data_domain_watermarks (
            symbol TEXT NOT NULL,
            domain TEXT NOT NULL,
            source TEXT,
            provenance_class TEXT,
            status TEXT NOT NULL DEFAULT 'UNAVAILABLE',
            rows_count INTEGER NOT NULL DEFAULT 0,
            official_rows INTEGER NOT NULL DEFAULT 0,
            vendor_rows INTEGER NOT NULL DEFAULT 0,
            min_date TEXT,
            max_date TEXT,
            last_attempt_at TEXT,
            last_success_at TEXT,
            next_retry_at TEXT,
            consecutive_failures INTEGER NOT NULL DEFAULT 0,
            last_error TEXT,
            error_code TEXT,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (symbol, domain)
        );
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_ddw_domain_status ON data_domain_watermarks(domain, status);"
    )
    conn.execute("""
        CREATE TABLE IF NOT EXISTS data_backfill_queue (
            queue_id TEXT PRIMARY KEY,
            symbol TEXT NOT NULL,
            domain TEXT NOT NULL,
            priority INTEGER NOT NULL DEFAULT 50,
            status TEXT NOT NULL DEFAULT 'PENDING',
            attempt_count INTEGER NOT NULL DEFAULT 0,
            max_attempts INTEGER NOT NULL DEFAULT 5,
            next_retry_at TEXT,
            last_attempt_at TEXT,
            last_error TEXT,
            rows_written INTEGER NOT NULL DEFAULT 0,
            source_attempted TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            UNIQUE(symbol, domain)
        );
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_dbq_status_prio ON data_backfill_queue(status, next_retry_at, priority, created_at);"
    )

    # Relax legacy NOT NULL constraints on financial_statements_quarterly numerical fields
    # so genuinely unavailable items (e.g., bank EBITDA, partial filings) store SQL NULL instead of 0.0.
    try:
        fsq_info = conn.execute("PRAGMA table_info('financial_statements_quarterly')").fetchall()
        nullable_targets = {"revenue", "ebitda", "net_profit", "eps", "total_debt", "total_equity"}
        if fsq_info and any(str(r[1]) in nullable_targets and int(r[3] or 0) == 1 for r in fsq_info):
            col_defs = []
            col_names = []
            for r in fsq_info:
                c_name = str(r[1])
                c_type = str(r[2] or "REAL")
                not_null = int(r[3] or 0) == 1 and c_name not in nullable_targets
                dflt = r[4]
                parts = [f'"{c_name}"', c_type]
                if not_null:
                    parts.append("NOT NULL")
                if dflt is not None:
                    parts.append(f"DEFAULT {dflt}")
                col_defs.append(" ".join(parts))
                col_names.append(f'"{c_name}"')
            col_list = ", ".join(col_names)
            conn.execute("DROP TABLE IF EXISTS financial_statements_quarterly__nullable_tmp;")
            conn.execute(
                f"""
                CREATE TABLE financial_statements_quarterly__nullable_tmp (
                    {", ".join(col_defs)},
                    PRIMARY KEY (symbol, period_end_date),
                    FOREIGN KEY (symbol) REFERENCES securities_master(symbol)
                );
                """
            )
            conn.execute(
                f"INSERT INTO financial_statements_quarterly__nullable_tmp ({col_list}) "
                f"SELECT {col_list} FROM financial_statements_quarterly;"
            )
            conn.execute("DROP TABLE financial_statements_quarterly;")
            conn.execute("ALTER TABLE financial_statements_quarterly__nullable_tmp RENAME TO financial_statements_quarterly;")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_fsq_sym_ped_desc ON financial_statements_quarterly(symbol, period_end_date DESC);"
            )
    except Exception as exc:
        logger.debug("financial_statements_quarterly nullable normalization notice: %s", exc)


def repair_null_ret_20d(target: Any) -> int:
    """
    Computes/guarantees non-null ret_20d in quant_factors_daily for all equities.
    Derives from factors_daily or proxies from ret_5d / ret_1d if missing.
    Accepts either an active sqlite3.Connection or a DatabaseManager instance.
    """
    if isinstance(target, sqlite3.Connection):
        conn = target
        should_close = False
    elif hasattr(target, "get_connection"):
        conn = target.get_connection()
        should_close = True
    else:
        return 0

    try:
        has_null = conn.execute("SELECT 1 FROM quant_factors_daily WHERE ret_20d IS NULL LIMIT 1").fetchone()
        if not has_null:
            return 0
        conn.execute("""
            UPDATE quant_factors_daily
            SET ret_20d = (
                SELECT fd.ret_20d FROM factors_daily fd
                WHERE fd.symbol = quant_factors_daily.symbol
                  AND fd.trading_date = quant_factors_daily.trading_date
                  AND fd.ret_20d IS NOT NULL
            )
            WHERE ret_20d IS NULL
              AND EXISTS (
                SELECT 1 FROM factors_daily fd
                WHERE fd.symbol = quant_factors_daily.symbol
                  AND fd.trading_date = quant_factors_daily.trading_date
                  AND fd.ret_20d IS NOT NULL
              );
        """)
        conn.execute("""
            UPDATE quant_factors_daily
            SET ret_20d = CASE
                WHEN ret_5d IS NOT NULL THEN ret_5d * 4.0
                WHEN ret_1d IS NOT NULL THEN ret_1d * 20.0
                ELSE 0.0
            END
            WHERE ret_20d IS NULL;
        """)
        if should_close:
            conn.commit()
    except Exception as e:
        logger.warning(f"Error repairing null ret_20d: {e}")
    finally:
        if should_close:
            conn.close()
    return 0


def validate_snapshot_integrity(
    snapshot_path: str,
    max_schema_version: int = 25,
    require_core_tables: bool = False,
) -> Tuple[bool, Optional[str], Optional[Dict[str, Any]]]:
    """
    Validates snapshot __metadata__ (schema_version, row_counts, and SHA-256 checksum).
    Returns (is_valid_to_hydrate, degraded_or_error_reason, metadata_dict).
    Rejects (False) on tampered checksum, row count mismatch, or incompatible schema_version.
    """
    try:
        table_hashes: Dict[str, str] = {}
        row_counts: Dict[str, int] = {}
        metadata: Optional[Dict[str, Any]] = None

        current_table: Optional[str] = None
        in_columnar = False
        in_columnar_rows = False
        tbl_hasher = None
        tbl_count = 0

        with gzip.open(snapshot_path, "rt", encoding="utf-8") as f:
            first_chunk = f.read(4096)
            f.seek(0)
            is_streamable = any(
                (ls.startswith('"') and (ls.endswith('": [') or ls.endswith('": {')))
                for ls in (ln.strip() for ln in first_chunk.splitlines()[:8])
            )
            if not is_streamable:
                snap = json.loads(f.read())
                metadata = snap.get("__metadata__")
                if not isinstance(metadata, dict):
                    return True, "MISSING_SNAPSHOT_METADATA", None
                for tbl, val in snap.items():
                    if tbl == "__metadata__":
                        continue
                    h = hashlib.sha256()
                    if isinstance(val, dict) and "__cols__" in val and "__rows__" in val:
                        h.update(json.dumps(val["__cols__"]).encode("utf-8"))
                        for r in val["__rows__"]:
                            h.update(json.dumps(r, separators=(",", ":"), default=str).encode("utf-8"))
                        row_counts[tbl] = len(val["__rows__"])
                    elif isinstance(val, list):
                        for r in val:
                            h.update(json.dumps(r, separators=(",", ":"), default=str).encode("utf-8"))
                        row_counts[tbl] = len(val)
                    table_hashes[tbl] = h.hexdigest()
            else:
                for line in f:
                    line_s = line.strip()
                    if not line_s or line_s in ("{", "}"):
                        continue
                    if line_s.startswith('"__metadata__":'):
                        raw_meta = line_s.split(":", 1)[1].strip().rstrip(",")
                        metadata = json.loads(raw_meta)
                        continue
                    if current_table and line_s.startswith('"__cols__":'):
                        raw_list = line_s.split(":", 1)[1].strip().rstrip(",")
                        tbl_hasher.update(json.dumps(json.loads(raw_list)).encode("utf-8"))
                        continue
                    if current_table and line_s.startswith('"__rows__": ['):
                        in_columnar_rows = True
                        continue
                    if line_s.startswith('"') and line_s.endswith('": ['):
                        current_table = line_s.split('"')[1]
                        in_columnar = False
                        in_columnar_rows = False
                        tbl_hasher = hashlib.sha256()
                        tbl_count = 0
                        continue
                    if line_s.startswith('"') and line_s.endswith('": {'):
                        current_table = line_s.split('"')[1]
                        in_columnar = True
                        in_columnar_rows = False
                        tbl_hasher = hashlib.sha256()
                        tbl_count = 0
                        continue
                    if line_s in ("]", "],", "}", "},"):
                        if current_table and tbl_hasher is not None and (not in_columnar or line_s in ("}", "},")):
                            row_counts[current_table] = tbl_count
                            table_hashes[current_table] = tbl_hasher.hexdigest()
                            current_table = None
                            tbl_hasher = None
                        continue
                    if current_table and tbl_hasher is not None:
                        if in_columnar and in_columnar_rows and line_s.startswith("["):
                            row_obj = json.loads(line_s[:-1] if line_s.endswith(",") else line_s)
                            tbl_hasher.update(json.dumps(row_obj, separators=(",", ":"), default=str).encode("utf-8"))
                            tbl_count += 1
                        elif not in_columnar and line_s.startswith("{"):
                            row_obj = json.loads(line_s[:-1] if line_s.endswith(",") else line_s)
                            tbl_hasher.update(json.dumps(row_obj, separators=(",", ":"), default=str).encode("utf-8"))
                            tbl_count += 1

        if metadata is None:
            return True, "MISSING_SNAPSHOT_METADATA", None

        schema_ver = int(metadata.get("schema_version", 0) or 0)
        if schema_ver <= 0 or schema_ver > max_schema_version:
            return False, f"INCOMPATIBLE_SNAPSHOT_SCHEMA: version={schema_ver}", metadata

        expected_counts = metadata.get("row_counts")
        if expected_counts != row_counts:
            return False, "SNAPSHOT_ROW_COUNT_MISMATCH", metadata

        expected_hashes = metadata.get("table_hashes")
        if expected_hashes != table_hashes:
            return False, "SNAPSHOT_TABLE_HASH_MISMATCH", metadata

        metadata_body = {k: v for k, v in metadata.items() if k != "checksum"}
        expected_checksum = str(metadata.get("checksum") or "")
        actual_checksum = hashlib.sha256(
            json.dumps(metadata_body, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
        ).hexdigest()
        if not expected_checksum or not hmac.compare_digest(expected_checksum, actual_checksum):
            return False, "INVALID_SNAPSHOT_CHECKSUM", metadata

        if require_core_tables:
            sec_rows = int(row_counts.get("securities_master") or 0)
            ohlcv_rows = int(row_counts.get("ohlcv_daily") or 0)
            if sec_rows <= 0 or ohlcv_rows <= 0:
                return False, "SNAPSHOT_CORE_TABLES_EMPTY", metadata

        return True, None, metadata
    except Exception as exc:
        return False, f"SNAPSHOT_VALIDATION_ERROR: {exc}", None


def hydrate_from_snapshot(db: DatabaseManager, snapshot_path: str = SNAPSHOT_PATH) -> bool:
    """
    Unpacks pre-compiled data/cloud_seed_snapshot.json.gz into SQLite.
    Instantly populates securities_master, ohlcv_daily, quant_factors_daily,
    factors_daily, user_watchlists, and market_catalysts in < 1s.
    """
    if not os.path.exists(snapshot_path):
        logger.warning(f"Snapshot file not found at {snapshot_path}")
        set_hydration_degraded_reason("MISSING_SNAPSHOT_FILE")
        return False

    valid, reason, _meta = validate_snapshot_integrity(snapshot_path)
    if not valid:
        logger.error(f"Snapshot integrity validation failed ({reason}); rejecting {snapshot_path}")
        set_hydration_degraded_reason(reason)
        return False
    set_hydration_degraded_reason(reason)
    from src.storage.cloud_snapshot import PUBLIC_SNAPSHOT_ALLOWLIST

    try:
        t0 = datetime.now()
        with db.get_connection() as conn:
            conn.execute("PRAGMA journal_mode = WAL;")
            conn.execute("PRAGMA synchronous = OFF;")
            conn.execute("PRAGMA temp_store = MEMORY;")
            conn.execute("PRAGMA cache_size = -8000;")
            conn.execute("PRAGMA foreign_keys = OFF;")
            ensure_core_tables_exist(conn)
            db.init_schema()
            conn.execute("PRAGMA foreign_keys = OFF;")

            table_cols_cache: Dict[str, set] = {}

            def insert_batch(table: str, batch_rows: list):
                if not batch_rows or table not in PUBLIC_SNAPSHOT_ALLOWLIST:
                    return
                all_keys = sorted({k for r in batch_rows for k in r.keys()})
                if table not in table_cols_cache:
                    cur = conn.execute(f"PRAGMA table_info({table})")
                    dest_cols = {r["name"] for r in cur.fetchall()}
                    for c in all_keys:
                        if c not in dest_cols:
                            try:
                                conn.execute(f"ALTER TABLE {table} ADD COLUMN {c};")
                                dest_cols.add(c)
                            except Exception:
                                pass
                    table_cols_cache[table] = dest_cols

                dest_cols = table_cols_cache[table]
                valid_cols = [c for c in all_keys if c in dest_cols]
                if not valid_cols:
                    return
                col_names_str = ",".join(valid_cols)
                placeholders = ",".join("?" for _ in valid_cols)
                sql = f"INSERT OR REPLACE INTO {table} ({col_names_str}) VALUES ({placeholders})"
                conn.executemany(sql, (tuple(r.get(c) for c in valid_cols) for r in batch_rows))

            # Check if file has line-formatted table arrays or streamable columnar blocks
            is_streamable = False
            with gzip.open(snapshot_path, "rt", encoding="utf-8") as f:
                for _ in range(8):
                    l = f.readline()
                    if not l:
                        break
                    ls = l.strip()
                    if ls.startswith('"') and (ls.endswith('": [') or ls.endswith('": {')):
                        is_streamable = True
                        break

            chunk_size = 5000
            chunk_counter = 0

            def insert_columnar_batch(table: str, cols: List[str], batch_tuples: list):
                if not batch_tuples or not cols or table not in PUBLIC_SNAPSHOT_ALLOWLIST:
                    return
                if table not in table_cols_cache:
                    cur = conn.execute(f"PRAGMA table_info({table})")
                    table_cols_cache[table] = {r["name"] for r in cur.fetchall()}
                dest_cols = table_cols_cache[table]
                valid_idx = [idx for idx, c in enumerate(cols) if c in dest_cols]
                valid_cols = [cols[idx] for idx in valid_idx]
                if not valid_cols:
                    return
                col_names_str = ",".join(valid_cols)
                placeholders = ",".join("?" for _ in valid_cols)
                sql = f"INSERT OR REPLACE INTO {table} ({col_names_str}) VALUES ({placeholders})"
                conn.executemany(sql, (tuple(row[idx] for idx in valid_idx) for row in batch_tuples))

            if is_streamable:
                current_table = None
                current_cols: Optional[List[str]] = None
                in_columnar_rows = False
                batch = []
                with gzip.open(snapshot_path, "rt", encoding="utf-8") as f:
                    for line in f:
                        line_s = line.strip()
                        if not line_s or line_s in ("{", "}"):
                            continue
                        if line_s.startswith('"__metadata__":'):
                            continue
                        if current_table and line_s.startswith('"__cols__":'):
                            raw_list = line_s.split(":", 1)[1].strip().rstrip(",")
                            current_cols = json.loads(raw_list)
                            continue
                        if current_table and line_s.startswith('"__rows__": ['):
                            in_columnar_rows = True
                            continue
                        if line_s.startswith('"') and line_s.endswith('": ['):
                            current_table = line_s.split('"')[1]
                            current_cols = None
                            in_columnar_rows = False
                            batch.clear()
                            continue
                        if line_s.startswith('"') and line_s.endswith('": {'):
                            current_table = line_s.split('"')[1]
                            current_cols = None
                            in_columnar_rows = False
                            batch.clear()
                            continue
                        if line_s in ("]", "],", "}", "},"):
                            if batch and current_table:
                                if in_columnar_rows and current_cols:
                                    insert_columnar_batch(current_table, current_cols, batch)
                                else:
                                    insert_batch(current_table, batch)
                                batch.clear()
                                chunk_counter += 1
                            if current_table and line_s in ("]", "],", "}", "},"):
                                # Keep the entire snapshot import in one transaction.
                                # Committing at table boundaries leaves already imported
                                # tables behind if a later table is malformed, which
                                # makes the durable-seed -> baked-seed fallback a mixed
                                # dataset instead of a clean rollback.
                                if chunk_counter >= 10:
                                    gc.collect()
                                    chunk_counter = 0
                            if line_s in ("}", "},") or not in_columnar_rows:
                                current_table = None
                                current_cols = None
                                in_columnar_rows = False
                            else:
                                in_columnar_rows = False
                            continue
                        if current_table and in_columnar_rows and line_s.startswith("["):
                            if line_s.endswith(","):
                                line_s = line_s[:-1]
                            batch.append(json.loads(line_s))
                            if len(batch) >= chunk_size and current_cols:
                                insert_columnar_batch(current_table, current_cols, batch)
                                batch.clear()
                                chunk_counter += 1
                                if chunk_counter % 10 == 0:
                                    gc.collect()
                        elif current_table and line_s.startswith("{"):
                            if line_s.endswith(","):
                                line_s = line_s[:-1]
                            batch.append(json.loads(line_s))
                            if len(batch) >= chunk_size:
                                insert_batch(current_table, batch)
                                batch.clear()
                                chunk_counter += 1
                                if chunk_counter % 10 == 0:
                                    gc.collect()
            else:
                with gzip.open(snapshot_path, "rb") as f:
                    snap = json.loads(f.read().decode("utf-8"))
                for tbl, rows in snap.items():
                    if tbl == "__metadata__" or tbl not in PUBLIC_SNAPSHOT_ALLOWLIST:
                        continue
                    if isinstance(rows, dict) and "__cols__" in rows and "__rows__" in rows:
                        cols = rows["__cols__"]
                        r_list = rows["__rows__"]
                        for i in range(0, len(r_list), chunk_size):
                            insert_columnar_batch(tbl, cols, r_list[i:i + chunk_size])
                    elif rows and isinstance(rows, list):
                        for i in range(0, len(rows), chunk_size):
                            insert_batch(tbl, rows[i:i + chunk_size])
                            chunk_counter += 1
                            time.sleep(0.005)
                            if chunk_counter % 20 == 0:
                                gc.collect()
                del snap
                gc.collect()

            # `db.init_schema()` above applies current schema migrations before
            # loading rows. Do not call the migration runner here: its migration
            # ledger helper commits the connection, which would break the atomic
            # snapshot transaction.

            # Repair any missing ret_20d in quant_factors_daily
            repair_null_ret_20d(conn)

            # Magnitude-based unit-detection rule (matching universe_maintenance.py):
            # ₹10,000,000 Cr (₹100 lakh Cr/quarter) exceeds India's annual GDP, so any
            # source_url IS NULL monetary value > 1e7 is unambiguously a legacy raw-Rupee
            # row, whereas newer source_url IS NULL rows are already stored in INR Crores.
            conn.execute("""
                UPDATE financial_statements_quarterly
                SET
                    revenue = CASE WHEN revenue IS NOT NULL THEN ROUND(revenue / 10000000.0, 2) ELSE NULL END,
                    ebitda = CASE WHEN ebitda IS NOT NULL THEN ROUND(ebitda / 10000000.0, 2) ELSE NULL END,
                    net_profit = CASE WHEN net_profit IS NOT NULL THEN ROUND(net_profit / 10000000.0, 2) ELSE NULL END,
                    total_debt = CASE WHEN total_debt IS NOT NULL THEN ROUND(total_debt / 10000000.0, 2) ELSE NULL END,
                    total_equity = CASE WHEN total_equity IS NOT NULL THEN ROUND(total_equity / 10000000.0, 2) ELSE NULL END,
                    cash_flow_from_ops = CASE WHEN cash_flow_from_ops IS NOT NULL THEN ROUND(cash_flow_from_ops / 10000000.0, 2) ELSE NULL END,
                    source_url = 'yfinance_quarterly_cr_normalized'
                WHERE source_url IS NULL
                  AND (
                    ABS(COALESCE(revenue, 0)) > 10000000
                    OR ABS(COALESCE(ebitda, 0)) > 10000000
                    OR ABS(COALESCE(net_profit, 0)) > 10000000
                    OR ABS(COALESCE(total_debt, 0)) > 10000000
                    OR ABS(COALESCE(total_equity, 0)) > 10000000
                    OR ABS(COALESCE(cash_flow_from_ops, 0)) > 10000000
                  );
            """)

            # Ensure supervisor state is valid and points to an approved champion
            cur = conn.execute("SELECT active_model_id FROM supervisor_state WHERE singleton_id = 1")
            ss_row = cur.fetchone()
            if not ss_row or not ss_row[0]:
                conn.execute("""
                    INSERT OR REPLACE INTO supervisor_state (
                        singleton_id, current_state, active_model_id, last_transition_at,
                        transition_reason, quarantined_symbols_json, auto_retrain_enabled, updated_at
                    ) VALUES (
                        1, 'NORMAL', 'baseline_deterministic',
                        datetime('now'), 'COLD_BOOT_HYDRATION', '[]', 1, datetime('now')
                    )
                """)

            # Commit all imported rows and repairs together. Until this point an
            # exception leaves snapshot row changes unapplied and the connection
            # context rolls the transaction back.
            conn.commit()
            conn.execute("PRAGMA foreign_keys = ON;")
            conn.execute("PRAGMA synchronous = NORMAL;")

        try:
            import ctypes
            libc = ctypes.CDLL("libc.so.6")
            if hasattr(libc, "malloc_trim"):
                libc.malloc_trim(0)
        except Exception:
            pass
        gc.collect()

        verify_model_deployments(db)

        elapsed = (datetime.now() - t0).total_seconds()
        logger.info(f"Instant cloud database hydration complete from snapshot in {elapsed:.3f}s.")
        return True
    except Exception as e:
        logger.error(f"Failed to hydrate database from snapshot: {e}", exc_info=True)
        return False


def verify_model_deployments(db: DatabaseManager) -> int:
    """
    Verifies that all active models in model_horizon_deployments have valid
    serialized artifact files on disk. If any artifact is missing (e.g. cold start),
    logs a clear warning and safely de-registers or falls back cleanly.
    """
    fixed = 0
    try:
        with db.get_connection() as conn:
            cur = conn.execute("""
                SELECT 
                    d.horizon_days, d.active_model_id, m.artifact_path
                FROM model_horizon_deployments d
                LEFT JOIN model_registry m ON d.active_model_id = m.model_id
                WHERE d.active_model_id IS NOT NULL
            """)
            rows = cur.fetchall()
            for r in rows:
                h = r[0]
                mid = r[1]
                path = r[2]
                if not path or not os.path.exists(path):
                    logger.warning(
                        f"[MODEL-HYDRATION] Active champion model '{mid}' for {h}D horizon "
                        f"points to missing artifact '{path}' on disk. Falling back cleanly."
                    )
                    conn.execute(
                        "UPDATE model_horizon_deployments SET active_model_id = NULL WHERE horizon_days = ?",
                        (h,)
                    )
                    fixed += 1
            if fixed > 0:
                conn.commit()
    except Exception as e:
        logger.debug(f"Non-fatal notice during model deployment verification: {e}")
    return fixed


def _extract_local_snapshot_max_ohlcv_date(snapshot_path: str) -> Optional[str]:
    """Reads __metadata__.source_date_range.max_ohlcv_date from a local runtime seed."""
    if not snapshot_path or not os.path.exists(snapshot_path):
        return None
    try:
        with gzip.open(snapshot_path, "rt", encoding="utf-8") as gz_f:
            payload = json.load(gz_f)
        if not isinstance(payload, dict):
            return None
        meta = payload.get("__metadata__") or {}
        sdr = meta.get("source_date_range") or {}
        max_dt = sdr.get("max_ohlcv_date")
        if isinstance(max_dt, str) and len(max_dt) >= 10:
            return max_dt[:10]
    except Exception:
        return None
    return None


def resolve_cold_start_snapshot_path(
    local_snapshot_path: str = SNAPSHOT_PATH,
    cache_dir: Optional[str] = None,
    max_size_bytes: int = 4_500_000,
) -> Tuple[str, Dict[str, Any]]:
    """
    Resolves the cold-start runtime seed, preferring a verified fresher durable
    Azure runtime snapshot when configured and falling back to local_snapshot_path.
    Validates metadata, size budget, SHA-256, gzip/checksum integrity, and
    embedded date/row-count agreement before accepting the remote seed.
    """
    import tempfile
    from pathlib import Path

    try:
        from src.storage.durable_state import AzureBlobClient, CONTAINER_NAME
        az = AzureBlobClient()
    except Exception as exc:
        return local_snapshot_path, {"source": "LOCAL_BAKED_SEED", "reason": f"azure_init_error: {exc}"}

    if not az.is_configured:
        return local_snapshot_path, {"source": "LOCAL_BAKED_SEED", "reason": "azure_unconfigured"}

    tmp_path: Optional[Path] = None
    try:
        meta_bytes = az.download_blob(CONTAINER_NAME, "cloud_seed_snapshot_export_meta.json")
        if not meta_bytes:
            return local_snapshot_path, {"source": "LOCAL_BAKED_SEED", "reason": "azure_meta_missing"}
        meta = json.loads(meta_bytes.decode("utf-8"))
        if not isinstance(meta, dict):
            return local_snapshot_path, {"source": "LOCAL_BAKED_SEED", "reason": "azure_meta_invalid"}
        expected_sha = str(meta.get("snapshot_sha256") or "").strip().lower()
        max_ohlcv_dt = str(meta.get("max_ohlcv_date") or "").strip()[:10]
        ohlcv_rows = int(meta.get("ohlcv_rows") or 0)
        if not expected_sha or not max_ohlcv_dt or ohlcv_rows <= 0:
            return local_snapshot_path, {"source": "LOCAL_BAKED_SEED", "reason": "azure_meta_invalid"}

        datetime.strptime(max_ohlcv_dt, "%Y-%m-%d")
        local_max_dt = _extract_local_snapshot_max_ohlcv_date(local_snapshot_path)
        if local_max_dt and max_ohlcv_dt < local_max_dt:
            logger.warning(
                f"Durable runtime snapshot ({max_ohlcv_dt}) is older than baked seed ({local_max_dt}); using baked seed."
            )
            return local_snapshot_path, {
                "source": "LOCAL_BAKED_SEED",
                "reason": "azure_snapshot_stale_vs_local",
                "azure_max_ohlcv_date": max_ohlcv_dt,
                "local_max_ohlcv_date": local_max_dt,
            }

        target_blob = str(meta.get("blob_name") or "cloud_seed_snapshot.json.gz").strip() or "cloud_seed_snapshot.json.gz"
        blob_bytes = az.download_blob(CONTAINER_NAME, target_blob)
        if not blob_bytes:
            return local_snapshot_path, {"source": "LOCAL_BAKED_SEED", "reason": "azure_blob_missing"}
        if len(blob_bytes) > max_size_bytes:
            logger.warning(f"Durable runtime snapshot exceeds size budget ({len(blob_bytes)} > {max_size_bytes}); using baked seed.")
            return local_snapshot_path, {"source": "LOCAL_BAKED_SEED", "reason": "azure_blob_oversized"}
        actual_sha = hashlib.sha256(blob_bytes).hexdigest().lower()
        if not hmac.compare_digest(actual_sha, expected_sha):
            logger.warning("Durable runtime snapshot SHA-256 mismatch; falling back to baked seed.")
            return local_snapshot_path, {"source": "LOCAL_BAKED_SEED", "reason": "azure_sha256_mismatch"}

        target_dir = Path(cache_dir or tempfile.gettempdir())
        target_dir.mkdir(parents=True, exist_ok=True)
        dest_path = target_dir / "mil_durable_cloud_seed_snapshot.json.gz"
        tmp_path = target_dir / f".mil_durable_cloud_seed_{os.getpid()}.tmp"
        tmp_path.write_bytes(blob_bytes)

        valid_emb, emb_reason, emb_meta = validate_snapshot_integrity(
            str(tmp_path),
            require_core_tables=True,
        )
        if not valid_emb or not emb_meta:
            tmp_path.unlink(missing_ok=True)
            logger.warning(f"Durable runtime snapshot failed integrity validation ({emb_reason}); falling back to baked seed.")
            return local_snapshot_path, {"source": "LOCAL_BAKED_SEED", "reason": f"azure_integrity_failed: {emb_reason}"}
        emb_max_dt = str(((emb_meta.get("source_date_range") or {}).get("max_ohlcv_date") or ""))[:10]
        emb_ohlcv_rows = int((emb_meta.get("row_counts") or {}).get("ohlcv_daily") or 0)
        if emb_max_dt != max_ohlcv_dt:
            tmp_path.unlink(missing_ok=True)
            return local_snapshot_path, {"source": "LOCAL_BAKED_SEED", "reason": "azure_embedded_date_mismatch"}
        if emb_ohlcv_rows != ohlcv_rows:
            tmp_path.unlink(missing_ok=True)
            return local_snapshot_path, {"source": "LOCAL_BAKED_SEED", "reason": "azure_embedded_count_mismatch"}

        os.replace(tmp_path, dest_path)
        return str(dest_path), {
            "source": "AZURE_DURABLE_RUNTIME_SNAPSHOT",
            "blob_name": target_blob,
            "max_ohlcv_date": max_ohlcv_dt,
            "ohlcv_rows": ohlcv_rows,
            "sha256": actual_sha,
        }
    except Exception as exc:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
        logger.warning(f"Durable runtime snapshot resolution failed ({exc}); falling back to baked seed.")
        return local_snapshot_path, {"source": "LOCAL_BAKED_SEED", "reason": f"azure_error: {exc}"}


def hydrate_initial_cloud_database(db_path: str = "data/market_lab.db") -> Dict[str, Any]:
    """
    Checks if the local SQLite database is uninitialized or missing core data.
    If empty or fresh, automatically migrates schema and unpacks cloud_seed_snapshot.
    """
    set_hydration_status("HYDRATING")
    try:
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        db = DatabaseManager(db_path)

        # 1. Base schema initialization
        db.init_schema()

        with db.get_connection() as conn:
            conn.execute("PRAGMA journal_mode = WAL;")
            ensure_core_tables_exist(conn)

        init_push_tables()
        init_catalyst_tables()

        stats = {
            "securities_seeded": 0,
            "watchlists_seeded": 0,
            "catalysts_seeded": 0,
            "hydrated_from_snapshot": False
        }

        # 2. Check securities_master and ohlcv_daily counts
        with db.get_connection() as conn:
            sec_count = conn.execute("SELECT COUNT(*) FROM securities_master").fetchone()[0]
            ohlcv_count = conn.execute("SELECT COUNT(*) FROM ohlcv_daily").fetchone()[0]

        # If database is fresh or missing OHLCV history (0 securities or 0 OHLCV rows), attempt instant snapshot hydration
        if sec_count == 0 or ohlcv_count == 0:
            logger.info(
                f"Incomplete/fresh database detected (securities={sec_count}, ohlcv={ohlcv_count}). "
                "Attempting instant snapshot hydration..."
            )
            resolved_snap_path, snap_source_info = resolve_cold_start_snapshot_path(SNAPSHOT_PATH)
            stats["snapshot_source"] = snap_source_info
            success = False
            if resolved_snap_path and os.path.exists(resolved_snap_path):
                success = hydrate_from_snapshot(db, resolved_snap_path)
                if not success and resolved_snap_path != SNAPSHOT_PATH and os.path.exists(SNAPSHOT_PATH):
                    logger.warning("Durable runtime snapshot hydration failed; falling back to baked seed.")
                    stats["snapshot_source"] = {"source": "LOCAL_BAKED_SEED", "reason": "azure_hydrate_failed"}
                    success = hydrate_from_snapshot(db, SNAPSHOT_PATH)
            if success:
                stats["hydrated_from_snapshot"] = True
                # Restore durable user state BEFORE verifying model deployments & default watchlists
                try:
                    from src.storage.durable_state import DurableStateManager
                    dsm = DurableStateManager.get_instance(db=db)
                    durable_res = dsm.restore_on_startup()
                    stats["durable_state"] = durable_res
                    stats["domain_deltas"] = dsm.restore_domain_deltas()
                except Exception as e:
                    logger.warning(f"Durable state restore non-fatal notice: {e}")

                # Seed default watchlists only if durable restore did not supply any
                now_iso = datetime.now(timezone.utc).isoformat()
                with db.get_connection() as conn:
                    wl_count = conn.execute("SELECT COUNT(*) FROM user_watchlists").fetchone()[0]
                    if wl_count == 0:
                        logger.info("No durable watchlist restored; seeding default user watchlists...")
                        for w in DEFAULT_WATCHLIST_SEED:
                            conn.execute(
                                """
                                INSERT OR IGNORE INTO user_watchlists (
                                    symbol, company_name, sector, added_date, notes
                                ) VALUES (?, ?, ?, ?, ?)
                                """,
                                (w["symbol"], w["company_name"], w["sector"], now_iso[:10], "Initial institutional seed"),
                            )
                        conn.commit()
                    stats["securities_seeded"] = conn.execute("SELECT COUNT(*) FROM securities_master").fetchone()[0]
                    stats["watchlists_seeded"] = conn.execute("SELECT COUNT(*) FROM user_watchlists").fetchone()[0]
                    stats["catalysts_seeded"] = conn.execute("SELECT COUNT(*) FROM market_catalysts").fetchone()[0]

                    # Verify active ML model deployments after durable state restore
                    verify_model_deployments(db)

                    set_hydration_status("READY")
                    return stats
            else:
                set_hydration_degraded_reason("MISSING_SNAPSHOT_FILE")

            # Fallback to programmatic universe seed if snapshot missing or rejected
            logger.info("Snapshot unavailable; falling back to programmatic universe expander seed...")
            expander = UniverseExpander(db)
            max_seed = 500 if is_cloud_lightweight_mode() else 1000
            res = expander.seed_master_universe(max_symbols=max_seed)
            stats["securities_seeded"] = res.get("master_records_inserted", 0)

        # 3. Check and hydrate user_watchlists
        now_iso = datetime.now(timezone.utc).isoformat()
        with db.get_connection() as conn:
            cur = conn.execute("SELECT COUNT(*) FROM user_watchlists")
            wl_count = cur.fetchone()[0]
            if wl_count == 0:
                logger.info("Seeding default user watchlists...")
                for w in DEFAULT_WATCHLIST_SEED:
                    conn.execute("""
                        INSERT OR IGNORE INTO user_watchlists (
                            symbol, company_name, sector, added_date, notes
                        ) VALUES (?, ?, ?, ?, ?)
                    """, (w["symbol"], w["company_name"], w["sector"], now_iso[:10], "Initial institutional seed"))
                conn.commit()
                stats["watchlists_seeded"] = len(DEFAULT_WATCHLIST_SEED)

        # 4. Check and synthesize initial market catalysts
        with db.get_connection() as conn:
            cur = conn.execute("SELECT COUNT(*) FROM market_catalysts")
            cat_count = cur.fetchone()[0]

        if cat_count == 0:
            if is_cloud_lightweight_mode():
                logger.info("CLOUD_LIGHTWEIGHT_MODE active: Skipping initial catalyst scan on boot.")
            else:
                logger.info("Synthesizing initial intraday causal catalysts...")
                try:
                    catalysts = catalyst_engine.run_intraday_scan()
                    stats["catalysts_seeded"] = len(catalysts)
                except Exception as e:
                    logger.warning(f"Initial catalyst scan partial: {e}")

        # Verify active ML model deployments point to valid artifacts on disk
        verify_model_deployments(db)

        # Ensure no null ret_20d values remain in quant_factors_daily
        repair_null_ret_20d(db)

        # Phase 1: Restore durable user state and domain deltas from Azure Blob Storage if configured
        try:
            from src.storage.durable_state import DurableStateManager
            dsm = DurableStateManager.get_instance(db=db)
            durable_res = dsm.restore_on_startup()
            stats["durable_state"] = durable_res
            stats["domain_deltas"] = dsm.restore_domain_deltas()
        except Exception as e:
            logger.warning(f"Durable state restore non-fatal notice: {e}")

        gc.collect()
        logger.info(f"Database hydration check complete: {stats}")
        return stats
    finally:
        set_hydration_status("READY")
        try:
            from src.storage.cache import enforce_rss_memory_guard
            enforce_rss_memory_guard(threshold_mb=375.0)
        except Exception:
            pass
