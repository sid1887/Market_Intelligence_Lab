"""
Market Intelligence Lab — Schema Migration & Truth Quarantine Engine.
ADR-0011, ADR-0012, P1-01.

Provides numbered, immutable schema migrations tracked in `schema_migrations`.
Guarantees database consistency, deduplication, and truth-quarantine tracking.
"""

import hashlib
import inspect
import json
import logging
import os
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import List, Tuple, Callable

logger = logging.getLogger("market_lab.migrations")


def init_migrations_table(conn: sqlite3.Connection) -> None:
    """Creates the schema_migrations ledger table if not already present."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS schema_migrations (
            migration_id TEXT PRIMARY KEY,
            checksum TEXT NOT NULL,
            applied_at TEXT NOT NULL,
            app_version TEXT NOT NULL,
            status TEXT NOT NULL
        );
    """)
    conn.commit()


def get_applied_migrations(conn: sqlite3.Connection) -> set[str]:
    """Returns the set of applied migration IDs."""
    init_migrations_table(conn)
    cursor = conn.execute("SELECT migration_id FROM schema_migrations WHERE status = 'APPLIED'")
    return {row[0] for row in cursor.fetchall()}


def compute_migration_checksum(action: Callable[[sqlite3.Connection], None]) -> str:
    """Computes a deterministic 16-character SHA-256 hash of the migration function source code."""
    try:
        source_code = inspect.getsource(action)
        return hashlib.sha256(source_code.encode("utf-8")).hexdigest()[:16]
    except Exception:
        fn_name = getattr(action, "__name__", str(action))
        return hashlib.sha256(fn_name.encode("utf-8")).hexdigest()[:16]


def apply_migration(
    conn: sqlite3.Connection,
    migration_id: str,
    action: Callable[[sqlite3.Connection], None],
    app_version: str = "0.3.0"
) -> bool:
    """Applies a migration within an isolated transaction and validates checksum integrity."""
    init_migrations_table(conn)
    cursor = conn.execute("SELECT checksum FROM schema_migrations WHERE migration_id = ? AND status = 'APPLIED'", (migration_id,))
    row = cursor.fetchone()

    current_checksum = compute_migration_checksum(action)
    legacy_checksum = hashlib.sha256(migration_id.encode("utf-8")).hexdigest()[:16]

    if row:
        stored_checksum = row[0]
        # Backwards compatibility for migrations 0001-0004 previously applied under ID hashing
        if stored_checksum != current_checksum and stored_checksum != legacy_checksum:
            raise RuntimeError(
                f"Migration integrity violation: Migration '{migration_id}' was previously applied with checksum "
                f"'{stored_checksum}', but the current source code checksum is '{current_checksum}'."
            )
        return False

    logger.info(f"Applying migration: {migration_id} (source hash: {current_checksum})")
    now_iso = datetime.now(timezone.utc).isoformat()

    try:
        if not conn.in_transaction:
            conn.execute("BEGIN TRANSACTION")
        action(conn)
        conn.execute("""
            INSERT INTO schema_migrations (migration_id, checksum, applied_at, app_version, status)
            VALUES (?, ?, ?, ?, 'APPLIED')
        """, (migration_id, current_checksum, now_iso, app_version))
        conn.commit()
    except Exception as e:
        if conn.in_transaction:
            conn.rollback()
        logger.error(f"Migration {migration_id} failed: {e}")
        raise

    logger.info(f"Migration {migration_id} applied successfully.")
    return True


# ----------------------------------------------------------------------
# Migration 0001: Baseline Schema
# ----------------------------------------------------------------------
def _migration_0001(conn: sqlite3.Connection) -> None:
    """Marks baseline schema as tracked and ensures base tables exist."""
    pass  # Handled by base schema initialization


# ----------------------------------------------------------------------
# Migration 0002: Truth Layer Invariants & Quarantine (P0-01, P0-04, P0-02)
# ----------------------------------------------------------------------
def _migration_0002(conn: sqlite3.Connection) -> None:
    """
    1. Quarantines fabricated fundamentals (18.5, 0.12, 22.0) by resetting to NULL.
    2. Deduplicates forecast_audit_ledger keeping earliest record per key.
    3. Adds model_version column & unique index on forecast_audit_ledger.
    4. Quarantines corrupted legacy backtests with status 'LEGACY_INVALID_VALUATION'.
    5. Ensures corporate_action_adjustments ledger table exists.
    """
    # 1. Reset fabricated defaults in quant_factors_daily
    cursor = conn.execute("""
        UPDATE quant_factors_daily
        SET roe_pct = NULL, debt_to_equity = NULL, opm_pct = NULL
        WHERE roe_pct = 18.5 AND debt_to_equity = 0.12 AND opm_pct = 22.0;
    """)
    quarantined_factors = cursor.rowcount
    logger.info(f"Quarantined {quarantined_factors} factor rows with fabricated fundamental defaults.")

    # 2. Ensure model_version column exists on forecast_audit_ledger
    f_cols = {row[1] for row in conn.execute("PRAGMA table_info(forecast_audit_ledger)").fetchall()}
    if "model_version" not in f_cols:
        conn.execute("ALTER TABLE forecast_audit_ledger ADD COLUMN model_version TEXT NOT NULL DEFAULT 'garch_ou_v1';")
    if "status" not in f_cols:
        conn.execute("ALTER TABLE forecast_audit_ledger ADD COLUMN status TEXT NOT NULL DEFAULT 'PENDING_MATURITY';")
        conn.execute("UPDATE forecast_audit_ledger SET status = 'EVALUATED' WHERE evaluated_at IS NOT NULL;")

    # 3. Deduplicate forecast_audit_ledger (keep row with min id for each logical key)
    conn.execute("""
        DELETE FROM forecast_audit_ledger
        WHERE id NOT IN (
            SELECT MIN(id)
            FROM forecast_audit_ledger
            GROUP BY symbol, prediction_date, horizon_days, model_version
        );
    """)

    # 4. Create unique index on forecast_audit_ledger
    conn.execute("""
        CREATE UNIQUE INDEX IF NOT EXISTS idx_forecast_ledger_unique_run
        ON forecast_audit_ledger(symbol, prediction_date, horizon_days, model_version);
    """)

    # 5. Quarantine legacy corrupted backtest runs (e.g. 99.99% drawdown runs)
    cur_bt = conn.execute("PRAGMA table_info(backtest_runs);")
    bt_cols = {row[1] if isinstance(row, tuple) else row["name"] for row in cur_bt.fetchall()}
    if "status" not in bt_cols:
        conn.execute("ALTER TABLE backtest_runs ADD COLUMN status TEXT DEFAULT 'COMPLETED';")
    if "max_drawdown_pct" in bt_cols:
        conn.execute("""
            UPDATE backtest_runs
            SET status = 'LEGACY_INVALID_VALUATION'
            WHERE max_drawdown_pct > 90.0;
        """)

    # 6. Corporate Action Adjustments Ledger
    conn.execute("""
        CREATE TABLE IF NOT EXISTS corporate_action_adjustments (
            id TEXT PRIMARY KEY,
            symbol TEXT NOT NULL,
            ex_date TEXT NOT NULL,
            action_type TEXT NOT NULL,
            ratio REAL NOT NULL,
            multiplier REAL NOT NULL,
            applied_at TEXT NOT NULL
        );
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ca_adj_symbol_date ON corporate_action_adjustments(symbol, ex_date);")


# ----------------------------------------------------------------------
# Migration 0003: Adaptive ML Foundation & Supervisor Tables (Stage A1)
# ----------------------------------------------------------------------
def _migration_0003(conn: sqlite3.Connection) -> None:
    """Creates the Adaptive ML and deterministic MIL Supervisor schema tables."""
    # 1. Feature Definitions
    conn.execute("""
        CREATE TABLE IF NOT EXISTS feature_definitions (
            feature_name TEXT PRIMARY KEY,
            version TEXT NOT NULL,
            dtype TEXT NOT NULL,
            unit TEXT NOT NULL,
            formula TEXT NOT NULL,
            pit_rule TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
    """)

    # 2. Feature Snapshots (Immutable point-in-time features)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS feature_snapshots (
            snapshot_id TEXT PRIMARY KEY,
            symbol TEXT NOT NULL,
            trading_date TEXT NOT NULL,
            feature_version TEXT NOT NULL,
            features_json TEXT NOT NULL,
            snapshot_hash TEXT NOT NULL,
            available_at TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_fs_sym_date ON feature_snapshots(symbol, trading_date);")

    # 3. Label Definitions
    conn.execute("""
        CREATE TABLE IF NOT EXISTS label_definitions (
            label_name TEXT PRIMARY KEY,
            version TEXT NOT NULL,
            horizon_sessions INTEGER NOT NULL,
            benchmark_id TEXT NOT NULL,
            cost_bps REAL NOT NULL,
            formula TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
    """)

    # 4. Training Examples (Matured & pending training labels)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS training_examples (
            example_id TEXT PRIMARY KEY,
            snapshot_id TEXT NOT NULL,
            symbol TEXT NOT NULL,
            signal_date TEXT NOT NULL,
            target_date TEXT NOT NULL,
            label_version TEXT NOT NULL,
            realized_excess_ret REAL,
            status TEXT NOT NULL, -- PENDING / MATURED / CENSORED / INVALID
            reason_code TEXT,
            created_at TEXT NOT NULL,
            matured_at TEXT,
            FOREIGN KEY (snapshot_id) REFERENCES feature_snapshots(snapshot_id)
        );
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_te_sym_signal ON training_examples(symbol, signal_date);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_te_status ON training_examples(status);")

    # 5. Model Registry (Champions, Challengers, Baselines)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS model_registry (
            model_id TEXT PRIMARY KEY,
            model_name TEXT NOT NULL,
            model_version TEXT NOT NULL,
            task_type TEXT NOT NULL, -- REGRESSION / CLASSIFICATION
            status TEXT NOT NULL,    -- CANDIDATE / SHADOW_CHALLENGER / CHAMPION / RETIRED
            artifact_path TEXT,
            artifact_hash TEXT,
            train_start TEXT NOT NULL,
            train_end TEXT NOT NULL,
            metrics_json TEXT NOT NULL,
            approved_by TEXT,
            rollback_model_id TEXT,
            created_at TEXT NOT NULL
        );
    """)

    # 6. Model Predictions (Shadow & Active inference)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS model_predictions (
            prediction_id TEXT PRIMARY KEY,
            model_id TEXT NOT NULL,
            snapshot_id TEXT NOT NULL,
            symbol TEXT NOT NULL,
            prediction_date TEXT NOT NULL,
            target_date TEXT NOT NULL,
            predicted_value REAL NOT NULL,
            predicted_prob REAL,
            is_shadow INTEGER NOT NULL DEFAULT 1,
            realized_value REAL,
            evaluated_at TEXT,
            created_at TEXT NOT NULL,
            FOREIGN KEY (model_id) REFERENCES model_registry(model_id),
            FOREIGN KEY (snapshot_id) REFERENCES feature_snapshots(snapshot_id)
        );
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_mp_model_sym ON model_predictions(model_id, symbol);")

    # 7. Drift Events Ledger
    conn.execute("""
        CREATE TABLE IF NOT EXISTS drift_events (
            event_id TEXT PRIMARY KEY,
            model_id TEXT NOT NULL,
            detected_at TEXT NOT NULL,
            drift_type TEXT NOT NULL, -- FEATURE / PREDICTION / CONCEPT
            metric_name TEXT NOT NULL,
            metric_value REAL NOT NULL,
            threshold REAL NOT NULL,
            status TEXT NOT NULL      -- ALERT / MITIGATED / DISMISSED
        );
    """)

    # 8. Deterministic Supervisor Jobs Queue
    conn.execute("""
        CREATE TABLE IF NOT EXISTS supervisor_jobs (
            job_id TEXT PRIMARY KEY,
            idempotency_key TEXT UNIQUE NOT NULL,
            action_type TEXT NOT NULL,
            status TEXT NOT NULL, -- QUEUED / RUNNING / COMPLETED / FAILED / PAUSED
            priority INTEGER NOT NULL DEFAULT 50,
            retry_count INTEGER NOT NULL DEFAULT 0,
            max_retries INTEGER NOT NULL DEFAULT 3,
            payload_json TEXT,
            reason TEXT,
            actor TEXT NOT NULL,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_sj_status_priority ON supervisor_jobs(status, priority DESC);")

    # 9. Supervisor State Machine & Telemetry Ledger
    conn.execute("""
        CREATE TABLE IF NOT EXISTS supervisor_state (
            singleton_id INTEGER PRIMARY KEY CHECK (singleton_id = 1),
            current_state TEXT NOT NULL DEFAULT 'NORMAL',
            active_model_id TEXT,
            last_transition_at TEXT NOT NULL,
            transition_reason TEXT,
            quarantined_symbols_json TEXT DEFAULT '[]',
            auto_retrain_enabled INTEGER NOT NULL DEFAULT 1,
            updated_at TEXT
        );
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS supervisor_telemetry_ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            timestamp TEXT NOT NULL,
            metric_name TEXT NOT NULL,
            metric_value REAL NOT NULL,
            threshold_breached INTEGER NOT NULL DEFAULT 0,
            severity TEXT NOT NULL DEFAULT 'INFO',
            message TEXT,
            context_json TEXT
        );
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS model_predictions_shadow (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            model_id TEXT NOT NULL,
            symbol TEXT NOT NULL,
            as_of_date TEXT NOT NULL,
            horizon_days INTEGER NOT NULL,
            predicted_excess_return REAL NOT NULL,
            predicted_prob_up REAL,
            confidence_interval_low REAL,
            confidence_interval_high REAL,
            features_hash TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_mps_model_date ON model_predictions_shadow(model_id, as_of_date);")


# ----------------------------------------------------------------------
# Migration 0004: Data Provenance & Synthetic Quarantine (MIL-P0-001, MIL-DATA-001)
# ----------------------------------------------------------------------
def _migration_0004(conn: sqlite3.Connection) -> None:
    """
    1. Adds data provenance and eligibility columns to ohlcv_daily:
       provenance_class, is_synthetic, is_eligible_for_live_analytics,
       is_eligible_for_backtest, is_eligible_for_training.
    2. Quarantines synthetic rows from offline_multi_regime_generator, watchlist_backfill_24m,
       and synthetic dynamic_ingestion_24m:
       sets is_synthetic = 1, provenance_class = 'SYNTHETIC_TEST', and eligibility flags = 0.
    3. Ensures is_orphaned column on quant_factors_daily is added and indexed.
    4. Flags factor records without matching ohlcv_daily records as is_orphaned = 1.
    """
    cursor = conn.execute("PRAGMA table_info(ohlcv_daily);")
    cols = {row["name"] for row in cursor.fetchall()}

    if "provenance_class" not in cols:
        conn.execute("ALTER TABLE ohlcv_daily ADD COLUMN provenance_class TEXT NOT NULL DEFAULT 'EXCHANGE_OFFICIAL';")
    if "is_synthetic" not in cols:
        conn.execute("ALTER TABLE ohlcv_daily ADD COLUMN is_synthetic INTEGER NOT NULL DEFAULT 0;")
    if "is_eligible_for_live_analytics" not in cols:
        conn.execute("ALTER TABLE ohlcv_daily ADD COLUMN is_eligible_for_live_analytics INTEGER NOT NULL DEFAULT 1;")
    if "is_eligible_for_backtest" not in cols:
        conn.execute("ALTER TABLE ohlcv_daily ADD COLUMN is_eligible_for_backtest INTEGER NOT NULL DEFAULT 1;")
    if "is_eligible_for_training" not in cols:
        conn.execute("ALTER TABLE ohlcv_daily ADD COLUMN is_eligible_for_training INTEGER NOT NULL DEFAULT 1;")

    # Quarantine synthetic rows
    cursor_q = conn.execute("""
        UPDATE ohlcv_daily
        SET is_synthetic = 1,
            provenance_class = 'SYNTHETIC_TEST',
            is_eligible_for_live_analytics = 0,
            is_eligible_for_backtest = 0,
            is_eligible_for_training = 0
        WHERE source IN ('offline_multi_regime_generator', 'watchlist_backfill_24m')
           OR source LIKE '%synthetic%'
           OR source = 'dynamic_ingestion_24m';
    """)
    quarantined_bars = cursor_q.rowcount
    logger.info(f"Quarantined {quarantined_bars} synthetic OHLCV rows.")

    # Quarantine orphan factors
    qf_cursor = conn.execute("PRAGMA table_info(quant_factors_daily);")
    qf_cols = {row["name"] for row in qf_cursor.fetchall()}
    if "is_orphaned" not in qf_cols:
        conn.execute("ALTER TABLE quant_factors_daily ADD COLUMN is_orphaned INTEGER NOT NULL DEFAULT 0;")

    conn.execute("""
        UPDATE quant_factors_daily
        SET is_orphaned = 1
        WHERE NOT EXISTS (
            SELECT 1 FROM ohlcv_daily o 
            WHERE o.symbol = quant_factors_daily.symbol 
              AND o.trading_date = quant_factors_daily.trading_date
        );
    """)

    conn.execute("CREATE INDEX IF NOT EXISTS idx_ohlcv_provenance ON ohlcv_daily(symbol, trading_date, is_synthetic, is_eligible_for_live_analytics);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_qf_orphaned ON quant_factors_daily(symbol, trading_date, is_orphaned);")


# ----------------------------------------------------------------------
# Migration 0005: Corporate Disclosures Truth & EQ Reconciliation (P0-Remediation)
# ----------------------------------------------------------------------
def _migration_0005(conn: sqlite3.Connection) -> None:
    """
    1. Adds 11 evidence columns to corporate_disclosures for cryptographic verification:
       source_provider, source_response_id, document_retrieved_at, document_sha256,
       http_status, mime_type, document_size_bytes, parser_version,
       verification_method, verification_actor, verification_timestamp.
    2. Creates corporate_disclosure_audit_events table for append-only audit trail.
    3. Quarantines 25 fabricated corporate disclosures in corporate_disclosures:
       sets verification_status = 'SYNTHETIC_SEED_QUARANTINED', operating_margin_pct = NULL,
       and logs append-only audit event for each row.
    4. Adds metric_validity column to model_registry and invalidates historical
       faulty Sharpe baseline models.
    5. Reconciles quant_factors_daily.is_orphaned where no ohlcv_daily row with series = 'EQ' exists.
    """
    now_iso = datetime.now(timezone.utc).isoformat()

    # 1. Add evidence columns to corporate_disclosures
    cur = conn.execute("PRAGMA table_info(corporate_disclosures);")
    cd_cols = {row[1] if isinstance(row, tuple) else row["name"] for row in cur.fetchall()}

    evidence_columns = [
        ("source_provider", "TEXT"),
        ("source_response_id", "TEXT"),
        ("document_retrieved_at", "TEXT"),
        ("document_sha256", "TEXT"),
        ("http_status", "INTEGER"),
        ("mime_type", "TEXT"),
        ("document_size_bytes", "INTEGER"),
        ("parser_version", "TEXT"),
        ("verification_method", "TEXT"),
        ("verification_actor", "TEXT"),
        ("verification_timestamp", "TEXT"),
    ]
    for col_name, col_type in evidence_columns:
        if col_name not in cd_cols:
            conn.execute(f"ALTER TABLE corporate_disclosures ADD COLUMN {col_name} {col_type};")

    # 2. Create corporate_disclosure_audit_events table
    conn.execute("""
        CREATE TABLE IF NOT EXISTS corporate_disclosure_audit_events (
            event_id TEXT PRIMARY KEY,
            disclosure_id TEXT NOT NULL,
            event_type TEXT NOT NULL,
            actor TEXT NOT NULL,
            details_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_cdae_disc_id 
        ON corporate_disclosure_audit_events(disclosure_id);
    """)

    # 3. Find and quarantine fabricated corporate disclosures
    cur_fab = conn.execute("""
        SELECT disclosure_id, symbol, category, subject, source_url, operating_margin_pct
        FROM corporate_disclosures
        WHERE symbol IN ('CANBK', 'IDEA', 'NHPC', 'RVNL', 'TATAPOWER')
          AND (disclosure_id LIKE '%_DISC_2026%' OR source_url LIKE '%archives.nseindia.com%');
    """)
    fabricated_rows = cur_fab.fetchall()

    for r in fabricated_rows:
        disc_id = r[0] if isinstance(r, tuple) else r["disclosure_id"]
        sym = r[1] if isinstance(r, tuple) else r["symbol"]
        event_id = f"cdae_quarantine_{uuid.uuid4().hex[:12]}"
        audit_details = json.dumps({
            "action": "QUARANTINE_FABRICATED_DISCLOSURE",
            "symbol": sym,
            "previous_status": "VERIFIED",
            "reason": "Eliminated fictional exchange filing with hardcoded 18.5% OPM seeded by legacy fallback.",
            "rule": "ADR-0001, ADR-0012, P0-Audit"
        })
        conn.execute("""
            INSERT INTO corporate_disclosure_audit_events (
                event_id, disclosure_id, event_type, actor, details_json, created_at
            ) VALUES (?, ?, 'QUARANTINE', 'SYSTEM_MIGRATION_ENGINE', ?, ?)
        """, (event_id, disc_id, audit_details, now_iso))

    cursor_q = conn.execute("""
        UPDATE corporate_disclosures
        SET verification_status = 'SYNTHETIC_SEED_QUARANTINED',
            operating_margin_pct = NULL,
            verification_method = 'AUDIT_QUARANTINE_MIGRATION_0005',
            verification_actor = 'SYSTEM_MIGRATION_ENGINE',
            verification_timestamp = ?
        WHERE symbol IN ('CANBK', 'IDEA', 'NHPC', 'RVNL', 'TATAPOWER')
          AND (disclosure_id LIKE '%_DISC_2026%' OR source_url LIKE '%archives.nseindia.com%');
    """, (now_iso,))
    logger.info(f"Quarantined {cursor_q.rowcount} fabricated corporate disclosures.")

    # 4. Invalidate faulty baseline Sharpe models in model_registry
    mr_cur = conn.execute("PRAGMA table_info(model_registry);")
    mr_cols = {row[1] if isinstance(row, tuple) else row["name"] for row in mr_cur.fetchall()}
    if "metric_validity" not in mr_cols:
        conn.execute("ALTER TABLE model_registry ADD COLUMN metric_validity TEXT NOT NULL DEFAULT 'VALID';")

    conn.execute("""
        UPDATE model_registry
        SET metric_validity = 'INVALIDATED_FAULTY_SHARPE'
        WHERE model_name = 'ZeroReturnBaseline'
          AND (
              metrics_json LIKE '%"validation_sharpe": 1.405%'
              OR metrics_json LIKE '%"validation_sharpe": 0.13%'
          );
    """)

    # 5. Reconcile quant_factors_daily orphans with series = 'EQ'
    conn.execute("""
        UPDATE quant_factors_daily
        SET is_orphaned = 1
        WHERE NOT EXISTS (
            SELECT 1 FROM ohlcv_daily o 
            WHERE o.symbol = quant_factors_daily.symbol 
              AND o.trading_date = quant_factors_daily.trading_date
              AND o.series = 'EQ'
        );
    """)


def _migration_0006(conn: sqlite3.Connection) -> None:
    """
    Migration 0006:
    1. Adds explicit `validation_ic` and `validation_sharpe` REAL columns to `model_registry`.
    2. Populates `validation_ic` and `validation_sharpe` from `metrics_json` for existing models.
    3. Corrects `supervisor_state.current_state` to 'NO_ACTIVE_MODEL' when active_model_id is NULL.
    """
    mr_cur = conn.execute("PRAGMA table_info(model_registry);")
    mr_cols = {row[1] if isinstance(row, tuple) else row["name"] for row in mr_cur.fetchall()}
    if "validation_ic" not in mr_cols:
        conn.execute("ALTER TABLE model_registry ADD COLUMN validation_ic REAL;")
    if "validation_sharpe" not in mr_cols:
        conn.execute("ALTER TABLE model_registry ADD COLUMN validation_sharpe REAL;")

    cursor = conn.execute("SELECT model_id, metrics_json FROM model_registry;")
    rows = cursor.fetchall()
    for row in rows:
        m_id = row[0]
        m_json_str = row[1]
        try:
            m_dict = json.loads(m_json_str) if isinstance(m_json_str, str) else {}
            v_ic = float(m_dict["validation_ic"]) if "validation_ic" in m_dict and m_dict["validation_ic"] is not None else None
            v_sharpe = float(m_dict["validation_sharpe"]) if "validation_sharpe" in m_dict and m_dict["validation_sharpe"] is not None else None
            conn.execute(
                "UPDATE model_registry SET validation_ic = ?, validation_sharpe = ? WHERE model_id = ?",
                (v_ic, v_sharpe, m_id)
            )
        except Exception:
            pass

    conn.execute("""
        UPDATE supervisor_state
        SET current_state = 'NO_ACTIVE_MODEL'
        WHERE active_model_id IS NULL AND current_state = 'NORMAL';
    """)


def _migration_0007(conn: sqlite3.Connection) -> None:
    """
    Migration 0007: Durable Job Subsystem, Lease-Based Worker Daemon & Event Ledger.
    Creates:
    - job_runs: Persistent execution ledger with TTL worker leases, idempotency hashing, and priority queuing.
    - job_events: Append-only, monotonically sequenced event ledger.
    - job_checkpoints: Intermediate stage recovery markers.
    - Indexes for performance under concurrent polling and streaming.
    """
    conn.execute("""
        CREATE TABLE IF NOT EXISTS job_runs (
            job_id TEXT PRIMARY KEY,
            job_type TEXT NOT NULL,
            idempotency_key TEXT UNIQUE NOT NULL,
            status TEXT NOT NULL,
            priority INTEGER DEFAULT 100,
            payload_json TEXT NOT NULL,
            result_json TEXT,
            records_processed INTEGER DEFAULT 0,
            records_total INTEGER DEFAULT 0,
            progress_pct REAL DEFAULT 0.0,
            attempt_count INTEGER DEFAULT 0,
            max_retries INTEGER DEFAULT 3,
            lease_owner TEXT,
            lease_expires_at TEXT,
            last_heartbeat_at TEXT,
            error_code TEXT,
            error_trace TEXT,
            created_at TEXT NOT NULL,
            started_at TEXT,
            completed_at TEXT
        );
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS job_events (
            event_id INTEGER PRIMARY KEY AUTOINCREMENT,
            job_id TEXT NOT NULL,
            sequence INTEGER NOT NULL,
            event_type TEXT NOT NULL,
            stage TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY(job_id) REFERENCES job_runs(job_id) ON DELETE CASCADE
        );
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS job_checkpoints (
            checkpoint_id TEXT PRIMARY KEY,
            job_id TEXT NOT NULL,
            stage TEXT NOT NULL,
            checkpoint_key TEXT NOT NULL,
            cursor_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY(job_id) REFERENCES job_runs(job_id) ON DELETE CASCADE
        );
    """)

    conn.execute("CREATE INDEX IF NOT EXISTS idx_job_runs_status_priority ON job_runs(status, priority, created_at);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_job_runs_lease ON job_runs(lease_owner, lease_expires_at);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_job_events_lookup ON job_events(job_id, sequence);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_job_events_stream ON job_events(event_id);")


def _migration_0008(conn: sqlite3.Connection) -> None:
    """
    Migration 0008: Multi-Horizon Governance & Rebalance Ledger.
    - Adds target_horizon_days column to model_registry.
    - Creates rebalance_proposals for automated daily rebalance suggestions.
    - Creates model_horizon_deployments to map each horizon (5, 20, 60) to active models.
    - Seeds model_horizon_deployments with current champion under horizon_days = 20.
    """
    cur = conn.cursor()
    cur.execute("PRAGMA table_info(model_registry);")
    cols = [r[1] for r in cur.fetchall()]
    if "target_horizon_days" not in cols:
        conn.execute("ALTER TABLE model_registry ADD COLUMN target_horizon_days INTEGER DEFAULT 20;")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS rebalance_proposals (
            proposal_id TEXT PRIMARY KEY,
            session_date TEXT NOT NULL,
            model_composite_id TEXT NOT NULL,
            status TEXT NOT NULL,
            turnover_pct REAL NOT NULL,
            projected_cost_bps REAL NOT NULL,
            holdings_before_json TEXT NOT NULL,
            holdings_after_json TEXT NOT NULL,
            trade_deltas_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_rebalance_proposals_date ON rebalance_proposals(session_date, status);")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS model_horizon_deployments (
            horizon_days INTEGER PRIMARY KEY,
            active_model_id TEXT NOT NULL,
            promoted_at TEXT NOT NULL,
            promoted_by TEXT NOT NULL,
            validation_ic REAL NOT NULL,
            validation_sharpe REAL NOT NULL,
            FOREIGN KEY(active_model_id) REFERENCES model_registry(model_id)
        );
    """)

    cur.execute("SELECT active_model_id FROM supervisor_state WHERE singleton_id = 1")
    row = cur.fetchone()
    active_id = row[0] if row else None
    if not active_id:
        cur.execute("SELECT model_id FROM model_registry WHERE status IN ('CHAMPION', 'PROMOTED') ORDER BY rowid DESC LIMIT 1")
        row = cur.fetchone()
        active_id = row[0] if row else None

    if active_id:
        cur.execute("SELECT validation_ic, validation_sharpe, created_at FROM model_registry WHERE model_id = ?", (active_id,))
        m_row = cur.fetchone()
        val_ic = m_row[0] if m_row and m_row[0] is not None else 0.0349
        val_sharpe = m_row[1] if m_row and m_row[1] is not None else 1.4206
        promoted_at = m_row[2] if m_row and m_row[2] is not None else datetime.now(timezone.utc).isoformat()

        conn.execute("""
            INSERT OR IGNORE INTO model_horizon_deployments
            (horizon_days, active_model_id, promoted_at, promoted_by, validation_ic, validation_sharpe)
            VALUES (20, ?, ?, 'migration_0008', ?, ?)
        """, (active_id, promoted_at, val_ic, val_sharpe))

        conn.execute("UPDATE model_registry SET target_horizon_days = 20 WHERE model_id = ?", (active_id,))


def _migration_0009(conn: sqlite3.Connection) -> None:
    """
    Migration 0009: Multi-Horizon Governance Hardening & Nullable Horizon Deployments.
    - Recreates model_horizon_deployments to allow nullable active_model_id.
    - Demotes sub-hurdle 5D model (status = 'CANDIDATE_REJECTED') and disarms horizon_days = 5.
    """
    conn.execute("PRAGMA foreign_keys = OFF;")
    conn.execute("""
        CREATE TABLE IF NOT EXISTS model_horizon_deployments_v9 (
            horizon_days INTEGER PRIMARY KEY,
            active_model_id TEXT,
            promoted_at TEXT,
            promoted_by TEXT,
            validation_ic REAL NOT NULL DEFAULT 0.0,
            validation_sharpe REAL NOT NULL DEFAULT 0.0,
            FOREIGN KEY(active_model_id) REFERENCES model_registry(model_id)
        );
    """)
    conn.execute("""
        INSERT OR IGNORE INTO model_horizon_deployments_v9 
        SELECT horizon_days, active_model_id, promoted_at, promoted_by, validation_ic, validation_sharpe 
        FROM model_horizon_deployments;
    """)
    conn.execute("DROP TABLE model_horizon_deployments;")
    conn.execute("ALTER TABLE model_horizon_deployments_v9 RENAME TO model_horizon_deployments;")
    conn.execute("PRAGMA foreign_keys = ON;")

    # Demote known sub-hurdle model if present
    conn.execute("""
        UPDATE model_registry
        SET status = 'CANDIDATE_REJECTED'
        WHERE model_id = 'model_Ridge_Alpha5D_5D_20261107_155317_532cbe'
           OR (target_horizon_days = 5 AND validation_ic < 0.0150 AND status = 'CHAMPION');
    """)

    # Disarm any horizon deployments with IC < 0.0150
    conn.execute("""
        UPDATE model_horizon_deployments
        SET active_model_id = NULL, validation_ic = 0.0, validation_sharpe = 0.0
        WHERE validation_ic < 0.0150 OR active_model_id = 'model_Ridge_Alpha5D_5D_20261107_155317_532cbe';
    """)


def _migration_0010(conn: sqlite3.Connection) -> None:
    """
    Migration 0010: Portfolio Execution Ledger & Paper Trading Engine.
    - portfolio_accounts: Top-level capital accounts (account_id, cash_balance, total_nav, updated_at).
    - portfolio_positions: Active holding positions per symbol (position_id, account_id, symbol, quantity, average_entry_price, updated_at).
    - portfolio_orders: Execution blotter logging virtual fills, slip/friction paid (order_id, account_id, proposal_id, symbol, action, quantity, fill_price, friction_paid, executed_at).
    - Seeds default paper account 'paper_alpha_1' with 1,000,000 cash balance and total_nav.
    """
    conn.execute("""
        CREATE TABLE IF NOT EXISTS portfolio_accounts (
            account_id TEXT PRIMARY KEY,
            cash_balance REAL NOT NULL,
            total_nav REAL NOT NULL,
            updated_at TEXT NOT NULL
        );
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS portfolio_positions (
            position_id TEXT PRIMARY KEY,
            account_id TEXT NOT NULL,
            symbol TEXT NOT NULL,
            quantity INTEGER NOT NULL,
            average_entry_price REAL NOT NULL,
            updated_at TEXT NOT NULL,
            FOREIGN KEY(account_id) REFERENCES portfolio_accounts(account_id),
            UNIQUE(account_id, symbol)
        );
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_portfolio_positions_account ON portfolio_positions(account_id);
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS portfolio_orders (
            order_id TEXT PRIMARY KEY,
            account_id TEXT NOT NULL,
            proposal_id TEXT NOT NULL,
            symbol TEXT NOT NULL,
            action TEXT NOT NULL,
            quantity INTEGER NOT NULL,
            fill_price REAL NOT NULL,
            friction_paid REAL NOT NULL,
            executed_at TEXT NOT NULL,
            FOREIGN KEY(account_id) REFERENCES portfolio_accounts(account_id)
        );
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_portfolio_orders_account ON portfolio_orders(account_id, executed_at);
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_portfolio_orders_proposal ON portfolio_orders(proposal_id);
    """)

    now_iso = datetime.now(timezone.utc).isoformat()
    conn.execute("""
        INSERT OR IGNORE INTO portfolio_accounts (account_id, cash_balance, total_nav, updated_at)
        VALUES ('paper_alpha_1', 1000000.0, 1000000.0, ?);
    """, (now_iso,))


def _migration_0011(conn: sqlite3.Connection) -> None:
    """
    Migration 0011: Corporate Actions Adjustment Matrix & Checkpointed Backfill Ledger.
    - corporate_action_adjustments: Stock split/bonus/rights adjustment ratios and multipliers.
    - backfill_sync_checkpoints: Resumable chunked ingestion matrix per symbol, target year, and target month.
    """
    cur = conn.cursor()
    cur.execute("PRAGMA table_info(corporate_action_adjustments)")
    cols = [r[1] for r in cur.fetchall()]
    if cols and "action_id" not in cols:
        conn.execute("DROP TABLE corporate_action_adjustments")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS corporate_action_adjustments (
            action_id TEXT PRIMARY KEY,
            symbol TEXT NOT NULL,
            ex_date TEXT NOT NULL,
            record_date TEXT,
            action_type TEXT NOT NULL,
            ratio_from REAL NOT NULL,
            ratio_to REAL NOT NULL,
            split_multiplier REAL NOT NULL,
            is_applied INTEGER NOT NULL DEFAULT 1,
            source TEXT NOT NULL DEFAULT 'NSE_EXCHANGE_DISCLOSURES',
            created_at TEXT NOT NULL
        );
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_corp_actions_symbol_ex_date 
        ON corporate_action_adjustments(symbol, ex_date);
    """)

    conn.execute("""
        CREATE TABLE IF NOT EXISTS backfill_sync_checkpoints (
            checkpoint_id TEXT PRIMARY KEY,
            symbol TEXT NOT NULL,
            target_year INTEGER NOT NULL,
            target_month INTEGER NOT NULL,
            status TEXT NOT NULL,
            rows_ingested INTEGER NOT NULL DEFAULT 0,
            earliest_date_ingested TEXT,
            latest_date_ingested TEXT,
            error_message TEXT,
            updated_at TEXT NOT NULL,
            UNIQUE(symbol, target_year, target_month)
        );
    """)
    conn.execute("""
        CREATE INDEX IF NOT EXISTS idx_backfill_checkpoints_status 
        ON backfill_sync_checkpoints(status, target_year, target_month);
    """)


def _migration_0012(conn: sqlite3.Connection) -> None:
    """
    Migration 0012: Dynamic Capital Architecture, ML Training Runs, Financial News Ledger, and Universe Backfill Status.
    """
    cur = conn.cursor()
    cur.execute("PRAGMA table_info(portfolio_accounts)")
    acct_cols = {r[1] for r in cur.fetchall()}
    if "initial_capital" not in acct_cols:
        conn.execute("ALTER TABLE portfolio_accounts ADD COLUMN initial_capital REAL DEFAULT 1600.0;")
    if "net_capital_deployed" not in acct_cols:
        conn.execute("ALTER TABLE portfolio_accounts ADD COLUMN net_capital_deployed REAL DEFAULT 1600.0;")
    if "account_type" not in acct_cols:
        conn.execute("ALTER TABLE portfolio_accounts ADD COLUMN account_type TEXT DEFAULT 'SYSTEMATIC';")
    if "engine_version" not in acct_cols:
        conn.execute("ALTER TABLE portfolio_accounts ADD COLUMN engine_version TEXT DEFAULT 'alpha_v2';")
    if "fee_tier" not in acct_cols:
        conn.execute("ALTER TABLE portfolio_accounts ADD COLUMN fee_tier TEXT DEFAULT 'RETAIL_MICRO';")

    cur.execute("PRAGMA table_info(portfolio_orders)")
    ord_cols = {r[1] for r in cur.fetchall()}
    if "thesis_note" not in ord_cols:
        conn.execute("ALTER TABLE portfolio_orders ADD COLUMN thesis_note TEXT DEFAULT NULL;")
    if "realized_pnl" not in ord_cols:
        conn.execute("ALTER TABLE portfolio_orders ADD COLUMN realized_pnl REAL DEFAULT 0.0;")
    if "analysis_json" not in ord_cols:
        conn.execute("ALTER TABLE portfolio_orders ADD COLUMN analysis_json TEXT DEFAULT NULL;")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS ml_training_runs (
            run_id TEXT PRIMARY KEY,
            trained_at TEXT NOT NULL,
            model_family TEXT NOT NULL,
            horizon_days INTEGER NOT NULL,
            train_start_date TEXT NOT NULL,
            train_end_date TEXT NOT NULL,
            total_samples INTEGER NOT NULL,
            unique_symbols INTEGER NOT NULL,
            oos_ic_mean REAL NOT NULL,
            oos_rank_ic_mean REAL NOT NULL,
            oos_ic_ir REAL NOT NULL,
            oos_hit_rate_pct REAL NOT NULL,
            top_decile_spread_bps REAL NOT NULL,
            feature_weights_json TEXT NOT NULL,
            hyperparameters_json TEXT NOT NULL,
            is_champion INTEGER DEFAULT 0
        );
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_ml_training_horizon ON ml_training_runs(horizon_days, is_champion);")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS stock_news_articles (
            article_id TEXT PRIMARY KEY,
            symbol TEXT NOT NULL,
            published_at TEXT NOT NULL,
            title TEXT NOT NULL,
            source TEXT NOT NULL,
            url TEXT,
            sentiment_score REAL NOT NULL,
            sentiment_label TEXT NOT NULL,
            matched_keywords_json TEXT,
            created_at TEXT NOT NULL
        );
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_news_symbol_date ON stock_news_articles(symbol, published_at DESC);")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS universe_backfill_status (
            symbol TEXT PRIMARY KEY,
            company_name TEXT,
            sector TEXT,
            market_cap_tier TEXT,
            earliest_date TEXT,
            latest_date TEXT,
            total_bars INTEGER DEFAULT 0,
            target_years INTEGER DEFAULT 15,
            backfill_status TEXT DEFAULT 'PENDING',
            last_attempt_at TEXT,
            error_msg TEXT
        );
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_universe_backfill_status ON universe_backfill_status(backfill_status);")

    now_iso = datetime.now(timezone.utc).isoformat()
    conn.execute("""
        UPDATE portfolio_accounts
        SET initial_capital = COALESCE(initial_capital, 1000000.0),
            net_capital_deployed = COALESCE(net_capital_deployed, 1000000.0),
            account_type = COALESCE(account_type, 'SYSTEMATIC'),
            engine_version = COALESCE(engine_version, 'alpha_v1'),
            fee_tier = COALESCE(fee_tier, 'INSTITUTIONAL')
        WHERE account_id = 'paper_alpha_1';
    """)
    conn.execute("""
        INSERT OR IGNORE INTO portfolio_accounts (
            account_id, cash_balance, total_nav, updated_at,
            initial_capital, net_capital_deployed, account_type, engine_version, fee_tier
        ) VALUES ('paper_alpha_2', 1600.0, 1600.0, ?, 1600.0, 1600.0, 'SYSTEMATIC', 'alpha_v2', 'RETAIL_MICRO');
    """, (now_iso,))
    conn.execute("""
        INSERT OR IGNORE INTO portfolio_accounts (
            account_id, cash_balance, total_nav, updated_at,
            initial_capital, net_capital_deployed, account_type, engine_version, fee_tier
        ) VALUES ('paper_manual_1', 1600.0, 1600.0, ?, 1600.0, 1600.0, 'MANUAL', 'manual_v1', 'RETAIL_MICRO');
    """, (now_iso,))


def _migration_0013(conn: sqlite3.Connection) -> None:
    """
    Migration 0013: Index Optimization & Covering Indexes for Ultra-Low Latency (<5ms).
    - Drops duplicate and redundant indexes:
      * idx_quant_factors_daily_sym_date (duplicate of PRIMARY KEY and idx_factors_symbol_date)
      * idx_ohlcv_daily_sym_date & idx_ohlcv_symbol_date (redundant with PRIMARY KEY (symbol, trading_date, series))
      * idx_market_catalysts_sym & idx_market_catalysts_date (duplicates of idx_catalysts_symbol & idx_catalysts_triggered_at)
      * Fixes typo indexes on catalyst_audit_ledger & forecast_audit_ledger (symbol, symbol -> symbol, published_at / target_date).
    - Adds high-performance covering and compound indexes:
      * idx_ohlcv_covering on ohlcv_daily(symbol, series, trading_date DESC, close, volume) WHERE is_synthetic = 0 AND is_eligible_for_live_analytics = 1
      * idx_qf_pit on quant_factors_daily(trading_date DESC, symbol) WHERE is_orphaned = 0
      * idx_market_catalysts_sym_date on market_catalysts(symbol, triggered_at DESC)
      * idx_news_published on stock_news_articles(published_at DESC)
    """
    # 1. Drop duplicate and redundant indexes
    conn.execute("DROP INDEX IF EXISTS idx_quant_factors_daily_sym_date;")
    conn.execute("DROP INDEX IF EXISTS idx_ohlcv_daily_sym_date;")
    conn.execute("DROP INDEX IF EXISTS idx_ohlcv_symbol_date;")
    conn.execute("DROP INDEX IF EXISTS idx_market_catalysts_sym;")
    conn.execute("DROP INDEX IF EXISTS idx_market_catalysts_date;")
    conn.execute("DROP INDEX IF EXISTS idx_catalyst_audit_ledger_sym_date;")
    conn.execute("DROP INDEX IF EXISTS idx_forecast_audit_ledger_sym_date;")

    # 2. Add corrected compound indexes for audit ledgers if tables exist
    cur = conn.cursor()
    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='catalyst_audit_ledger';")
    if cur.fetchone():
        conn.execute("CREATE INDEX IF NOT EXISTS idx_catalyst_audit_sym_pub ON catalyst_audit_ledger(symbol, published_at DESC);")

    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='forecast_audit_ledger';")
    if cur.fetchone():
        conn.execute("CREATE INDEX IF NOT EXISTS idx_forecast_audit_sym_target ON forecast_audit_ledger(symbol, target_date DESC);")

    # 3. Add high-performance covering and filtered indexes if tables exist
    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='ohlcv_daily';")
    if cur.fetchone():
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_ohlcv_covering 
            ON ohlcv_daily(symbol, series, trading_date DESC, close, volume)
            WHERE is_synthetic = 0 AND is_eligible_for_live_analytics = 1;
        """)

    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='quant_factors_daily';")
    if cur.fetchone():
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_qf_pit 
            ON quant_factors_daily(trading_date DESC, symbol) 
            WHERE is_orphaned = 0;
        """)

    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='market_catalysts';")
    if cur.fetchone():
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_market_catalysts_sym_date 
            ON market_catalysts(symbol, triggered_at DESC);
        """)

    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='stock_news_articles';")
    if cur.fetchone():
        conn.execute("CREATE INDEX IF NOT EXISTS idx_news_published ON stock_news_articles(published_at DESC);")


def _migration_0014(conn: sqlite3.Connection) -> None:
    """
    Phase C Canonical User Tables, Index Covering, and Total-Return OHLCV Column.
    Ensures real_* tradebook tables, copilot_memory_episodes, and copilot_distillation_corpus
    exist at cold boot so DurableStateManager can restore them cleanly without lazy skips.
    """
    conn.execute("""
        CREATE TABLE IF NOT EXISTS real_capital_ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            transaction_type TEXT,
            tx_date TEXT,
            voucher TEXT,
            particulars TEXT,
            debit REAL DEFAULT 0.0,
            credit REAL DEFAULT 0.0,
            running_balance REAL DEFAULT 0.0,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS real_closed_roundtrips (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL,
            isin TEXT,
            scrip_name TEXT,
            qty INTEGER DEFAULT 0,
            buy_date TEXT,
            sell_date TEXT,
            hold_days INTEGER DEFAULT 0,
            avg_buy_price REAL DEFAULT 0.0,
            buy_value REAL DEFAULT 0.0,
            avg_sell_price REAL DEFAULT 0.0,
            sell_value REAL DEFAULT 0.0,
            gross_pnl REAL DEFAULT 0.0,
            trade_charges REAL DEFAULT 0.0,
            stt REAL DEFAULT 0.0,
            dp_charge REAL DEFAULT 23.60,
            net_pnl REAL DEFAULT 0.0,
            net_return_pct REAL DEFAULT 0.0,
            outcome TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS real_open_holdings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL UNIQUE,
            isin TEXT,
            scrip_name TEXT,
            qty INTEGER DEFAULT 0,
            avg_buy_price REAL DEFAULT 0.0,
            buy_value REAL DEFAULT 0.0,
            closing_rate REAL DEFAULT 0.0,
            current_value REAL DEFAULT 0.0,
            unrealized_pnl REAL DEFAULT 0.0,
            unrealized_pnl_pct REAL DEFAULT 0.0,
            updated_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS real_dp_charges (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT,
            isin TEXT,
            tx_date TEXT,
            dp_charge REAL DEFAULT 23.60,
            description TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS real_trade_executions (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT NOT NULL,
            isin TEXT,
            trade_date TEXT,
            action TEXT,
            qty INTEGER DEFAULT 0,
            price REAL DEFAULT 0.0,
            trade_value REAL DEFAULT 0.0,
            charges REAL DEFAULT 0.0,
            order_id TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS copilot_memory_episodes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            primary_symbol TEXT,
            symbols_csv TEXT,
            user_prompt TEXT,
            summary TEXT,
            stance TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS copilot_distillation_corpus (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            symbol TEXT,
            intent TEXT,
            prompt_text TEXT,
            response_text TEXT,
            model_name TEXT,
            created_at TEXT DEFAULT CURRENT_TIMESTAMP
        );
    """)
    cur = conn.cursor()
    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='index_daily';")
    if cur.fetchone():
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_index_daily_name_type_date "
            "ON index_daily(index_name, index_type, trading_date ASC);"
        )
    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='ohlcv_daily';")
    if cur.fetchone():
        cols = {r[1] for r in conn.execute("PRAGMA table_info('ohlcv_daily')").fetchall()}
        if "adj_close" not in cols:
            conn.execute("ALTER TABLE ohlcv_daily ADD COLUMN adj_close REAL;")
        if "adj_factor_cum" not in cols:
            conn.execute("ALTER TABLE ohlcv_daily ADD COLUMN adj_factor_cum REAL DEFAULT 1.0;")
    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='forecast_audit_ledger';")
    if cur.fetchone():
        fcols = {r[1] for r in conn.execute("PRAGMA table_info('forecast_audit_ledger')").fetchall()}
        if "target_evaluation_date" in fcols:
            conn.execute("CREATE INDEX IF NOT EXISTS idx_forecast_audit_sym_eval_date ON forecast_audit_ledger(symbol, target_evaluation_date DESC);")


def _migration_0015(conn: sqlite3.Connection) -> None:
    """Reconciles columns and unique indexes for real_* tradebook and copilot_memory_episodes tables."""
    def _ensure_cols(table: str, col_defs: List[Tuple[str, str]]) -> None:
        existing = {r[1] for r in conn.execute(f"PRAGMA table_info('{table}')").fetchall()}
        if not existing:
            return
        for col_name, col_type in col_defs:
            if col_name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col_name} {col_type};")

    _ensure_cols("copilot_memory_episodes", [
        ("category", "TEXT NOT NULL DEFAULT 'THESIS'"),
        ("summary_text", "TEXT NOT NULL DEFAULT ''"),
        ("outcome_status", "TEXT DEFAULT 'ACTIVE'"),
        ("importance_score", "REAL DEFAULT 1.0"),
    ])
    conn.execute("CREATE INDEX IF NOT EXISTS idx_mem_symbols ON copilot_memory_episodes(symbols_csv);")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_mem_created ON copilot_memory_episodes(created_at DESC);")

    _ensure_cols("real_trade_executions", [
        ("trade_id", "TEXT"),
        ("scrip_name", "TEXT"),
        ("side", "TEXT"),
        ("brokerage", "REAL DEFAULT 0.0"),
        ("gst", "REAL DEFAULT 0.0"),
        ("stt", "REAL DEFAULT 0.0"),
        ("sebi_tax", "REAL DEFAULT 0.0"),
        ("exchange_charges", "REAL DEFAULT 0.0"),
        ("stamp_duty", "REAL DEFAULT 0.0"),
        ("total_charges", "REAL DEFAULT 0.0"),
        ("segment", "TEXT DEFAULT 'EQ'"),
        ("exchange", "TEXT DEFAULT 'NSE'"),
    ])
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_real_trade_exec_uniq "
        "ON real_trade_executions(order_id, trade_id, symbol, side, trade_date, qty, price);"
    )

    _ensure_cols("real_open_holdings", [
        ("charges", "REAL DEFAULT 0.0"),
        ("stt", "REAL DEFAULT 0.0"),
    ])
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_real_roundtrips_uniq "
        "ON real_closed_roundtrips(isin, symbol, buy_date, sell_date, qty, avg_buy_price, avg_sell_price);"
    )

    _ensure_cols("real_dp_charges", [
        ("scrip_name", "TEXT"),
        ("charge_date", "TEXT"),
        ("qty_sold", "INTEGER DEFAULT 0"),
        ("cdsl_charge", "REAL DEFAULT 3.50"),
        ("angelone_charge", "REAL DEFAULT 16.50"),
        ("gst", "REAL DEFAULT 3.60"),
        ("total_charge", "REAL DEFAULT 23.60"),
    ])
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_real_dp_uniq "
        "ON real_dp_charges(isin, charge_date, qty_sold, total_charge);"
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_real_cap_ledger_uniq "
        "ON real_capital_ledger(transaction_type, tx_date, voucher, credit, debit);"
    )


def _migration_0016(conn: sqlite3.Connection) -> None:
    """Adds selectivity metadata to securities_master and creates screener_latest_mv + data_integrity_audit_log."""
    existing_sm = {r[1] for r in conn.execute("PRAGMA table_info('securities_master')").fetchall()}
    if existing_sm:
        for col_name, col_type in [
            ("adv_20d_cr", "REAL"),
            ("sebi_cap_tier", "TEXT"),
            ("fundamental_completeness_pct", "REAL"),
        ]:
            if col_name not in existing_sm:
                conn.execute(f"ALTER TABLE securities_master ADD COLUMN {col_name} {col_type};")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS screener_latest_mv (
            symbol TEXT PRIMARY KEY,
            as_of_date TEXT NOT NULL,
            rank INTEGER NOT NULL,
            blended_score REAL,
            payload_json TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_screener_mv_rank ON screener_latest_mv(as_of_date, rank ASC);")

    conn.execute("""
        CREATE TABLE IF NOT EXISTS data_integrity_audit_log (
            audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
            audit_date TEXT NOT NULL,
            active_universe_count INTEGER NOT NULL,
            eod_symbol_count INTEGER NOT NULL,
            coverage_pct REAL NOT NULL,
            tr_anomaly_count INTEGER NOT NULL DEFAULT 0,
            unit_anomaly_count INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL,
            details_json TEXT,
            created_at TEXT NOT NULL
        );
    """)


def _migration_0017(conn: sqlite3.Connection) -> None:
    """
    Phase 1 Consolidation & Compaction:
      1. Tags ETFs via instrument_type='ETF', removes offline_multi_regime_generator synthetic rows.
      2. Deduplicates corporate_action_adjustments on (symbol, ex_date, action_category).
      3. Rebuilds ohlcv_daily & quant_factors_daily as clustered WITHOUT ROWID tables.
      4. Consolidates physical factors_daily into quant_factors_daily + read-only SQL VIEW.
      5. Drops redundant/duplicate indexes & sets PRAGMA user_version = 17.
    """
    def _table_exists(name: str) -> bool:
        return conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None

    def _cols(name: str) -> set[str]:
        return {r[1] for r in conn.execute(f"PRAGMA table_info('{name}')").fetchall()}

    # 1. securities_master taxonomy
    if _table_exists("securities_master"):
        sm_cols = _cols("securities_master")
        for col_name, col_type in [
            ("instrument_type", "TEXT NOT NULL DEFAULT 'EQ'"),
            ("basic_industry", "TEXT"),
            ("face_value", "REAL"),
            ("paid_up_shares", "REAL"),
        ]:
            if col_name not in sm_cols:
                conn.execute(f"ALTER TABLE securities_master ADD COLUMN {col_name} {col_type};")
        conn.execute(
            """
            UPDATE securities_master
            SET instrument_type = 'ETF', is_active = 0
            WHERE UPPER(symbol) LIKE '%BEES'
               OR UPPER(symbol) LIKE 'NIFTY%ETF%'
               OR UPPER(symbol) LIKE 'GOLD%ETF%'
               OR UPPER(symbol) LIKE 'LIQUID%'
               OR UPPER(company_name) LIKE '%EXCHANGE TRADED FUND%';
            """
        )

    # 2. Deduplicate corporate_action_adjustments cleanly
    if _table_exists("corporate_action_adjustments"):
        ca_cols = _cols("corporate_action_adjustments")
        if "action_category" not in ca_cols:
            conn.execute("ALTER TABLE corporate_action_adjustments ADD COLUMN action_category TEXT NOT NULL DEFAULT 'CAPITAL_ACTION';")
        conn.execute(
            """
            UPDATE corporate_action_adjustments
            SET action_category = CASE WHEN UPPER(action_type) = 'DIVIDEND' THEN 'DIVIDEND' ELSE 'CAPITAL_ACTION' END;
            """
        )
        conn.execute(
            """
            DELETE FROM corporate_action_adjustments
            WHERE rowid NOT IN (
                SELECT MIN(rowid) FROM corporate_action_adjustments
                GROUP BY symbol, ex_date, action_category
            );
            """
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS uq_corp_action_adj_canon "
            "ON corporate_action_adjustments(symbol, ex_date, action_category);"
        )

    # 3. Normalize FY26-03-31 string dates & quarterly metadata columns
    if _table_exists("financial_statements_annual"):
        fa_cols = _cols("financial_statements_annual")
        if "fiscal_year" not in fa_cols:
            conn.execute("ALTER TABLE financial_statements_annual ADD COLUMN fiscal_year TEXT;")
        conn.execute(
            """
            UPDATE financial_statements_annual
            SET fiscal_year = substr(period_end_date, 1, 4),
                period_end_date = '20' || substr(period_end_date, 3, 2) || substr(period_end_date, 5)
            WHERE period_end_date LIKE 'FY__-__-__';
            """
        )

    if _table_exists("financial_statements_quarterly"):
        fq_cols = _cols("financial_statements_quarterly")
        for c_name, c_type in [
            ("pit_provenance", "TEXT DEFAULT 'LEGACY_IMPORT'"),
            ("reporting_basis", "TEXT DEFAULT 'CONSOLIDATED'"),
            ("is_carry_forward_duplicate", "INTEGER NOT NULL DEFAULT 0"),
            ("shares_outstanding", "REAL"),
            ("cash_and_equivalents", "REAL"),
        ]:
            if c_name not in fq_cols:
                conn.execute(f"ALTER TABLE financial_statements_quarterly ADD COLUMN {c_name} {c_type};")

    # 4. Rebuild ohlcv_daily as WITHOUT ROWID with lean partial indexes
    if _table_exists("ohlcv_daily"):
        conn.execute("DELETE FROM ohlcv_daily WHERE source = 'offline_multi_regime_generator';")
        o_cols = _cols("ohlcv_daily")
        if "price_basis" not in o_cols:
            conn.execute("ALTER TABLE ohlcv_daily ADD COLUMN price_basis TEXT NOT NULL DEFAULT 'RAW_EXCHANGE';")
        if "adj_factor_cum" not in o_cols:
            conn.execute("ALTER TABLE ohlcv_daily ADD COLUMN adj_factor_cum REAL DEFAULT 1.0;")

        conn.execute("DROP TABLE IF EXISTS ohlcv_daily_v2;")
        conn.execute(
            """
            CREATE TABLE ohlcv_daily_v2 (
                symbol TEXT NOT NULL,
                trading_date TEXT NOT NULL,
                series TEXT NOT NULL DEFAULT 'EQ',
                open REAL NOT NULL,
                high REAL NOT NULL,
                low REAL NOT NULL,
                close REAL NOT NULL,
                adj_close REAL,
                adj_factor_cum REAL DEFAULT 1.0,
                volume INTEGER NOT NULL DEFAULT 0,
                turnover REAL,
                delivery_qty INTEGER,
                trades_count INTEGER,
                ltp REAL,
                prev_close REAL,
                price_basis TEXT NOT NULL DEFAULT 'RAW_EXCHANGE',
                source TEXT NOT NULL DEFAULT 'yfinance',
                provenance_class TEXT NOT NULL DEFAULT 'DELAYED_VENDOR',
                data_status TEXT NOT NULL DEFAULT 'final_settled',
                is_synthetic INTEGER NOT NULL DEFAULT 0,
                is_eligible_for_live_analytics INTEGER NOT NULL DEFAULT 1,
                is_eligible_for_backtest INTEGER NOT NULL DEFAULT 1,
                is_eligible_for_training INTEGER NOT NULL DEFAULT 1,
                retrieval_timestamp TEXT,
                created_at TEXT,
                PRIMARY KEY (symbol, trading_date, series)
            ) WITHOUT ROWID;
            """
        )
        o_cols = _cols("ohlcv_daily")
        def _ocol(col: str, default: str = "NULL") -> str:
            return f"o.{col}" if col in o_cols else default

        # Preserve only EQ/BE/SM rows belonging to non-ETF securities
        conn.execute(
            f"""
            INSERT INTO ohlcv_daily_v2 (
                symbol, trading_date, series, open, high, low, close, adj_close, adj_factor_cum,
                volume, turnover, delivery_qty, trades_count, ltp, prev_close, price_basis,
                source, provenance_class, data_status, is_synthetic, is_eligible_for_live_analytics,
                is_eligible_for_backtest, is_eligible_for_training,
                retrieval_timestamp, created_at
            )
            SELECT
                o.symbol, o.trading_date, COALESCE({_ocol('series', "'EQ'")}, 'EQ'),
                o.open, o.high, o.low, o.close, {_ocol('adj_close', 'o.close')},
                COALESCE({_ocol('adj_factor_cum', '1.0')}, 1.0),
                COALESCE(o.volume, 0), {_ocol('turnover')}, {_ocol('delivery_qty')}, {_ocol('trades_count')},
                {_ocol('ltp')}, {_ocol('prev_close')},
                CASE WHEN COALESCE({_ocol('provenance_class', "''")}, '') = 'EXCHANGE_OFFICIAL' AND COALESCE({_ocol('delivery_qty', '0')}, 0) = 0
                     THEN 'VENDOR_ADJUSTED' ELSE COALESCE({_ocol('price_basis', "'RAW_EXCHANGE'")}, 'RAW_EXCHANGE') END,
                COALESCE({_ocol('source', "'yfinance'")}, 'yfinance'),
                CASE WHEN COALESCE({_ocol('provenance_class', "''")}, '') = 'EXCHANGE_OFFICIAL' AND COALESCE({_ocol('delivery_qty', '0')}, 0) = 0 AND COALESCE({_ocol('trades_count', '0')}, 0) = 0
                     THEN 'VENDOR_ADJUSTED' ELSE COALESCE({_ocol('provenance_class', "'DELAYED_VENDOR'")}, 'DELAYED_VENDOR') END,
                COALESCE({_ocol('data_status', "'final_settled'")}, 'final_settled'),
                COALESCE({_ocol('is_synthetic', '0')}, 0),
                COALESCE({_ocol('is_eligible_for_live_analytics', '1')}, 1),
                COALESCE({_ocol('is_eligible_for_backtest', '1')}, 1),
                COALESCE({_ocol('is_eligible_for_training', '1')}, 1),
                {_ocol('retrieval_timestamp')},
                {_ocol('created_at')}
            FROM ohlcv_daily o
            LEFT JOIN securities_master s ON o.symbol = s.symbol
            WHERE COALESCE({_ocol('is_synthetic', '0')}, 0) = 0
              AND (s.symbol IS NULL OR COALESCE(s.instrument_type, 'EQ') IN ('EQ', 'BE', 'SM'));
            """
        )
        conn.execute("DROP TABLE ohlcv_daily;")
        conn.execute("ALTER TABLE ohlcv_daily_v2 RENAME TO ohlcv_daily;")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ohlcv_eq_date_turnover ON ohlcv_daily(trading_date DESC, turnover DESC) WHERE series = 'EQ';")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_ohlcv_eq_delivery ON ohlcv_daily(symbol, trading_date DESC) WHERE delivery_qty > 0;")

    # 5. Merge factors_daily into WITHOUT ROWID quant_factors_daily + read-only compatibility VIEW
    if _table_exists("quant_factors_daily"):
        has_fd_table = _table_exists("factors_daily")
        conn.execute("DROP TABLE IF EXISTS quant_factors_daily_v2;")
        conn.execute(
            """
            CREATE TABLE quant_factors_daily_v2 (
                symbol TEXT NOT NULL,
                trading_date TEXT NOT NULL,
                close_cache REAL,
                adj_close_cache REAL,
                sessions_available INTEGER,
                burn_in_complete INTEGER DEFAULT 1,
                ret_1d REAL,
                ret_5d REAL,
                ret_20d REAL,
                ret_60d REAL,
                momentum_1y REAL,
                sma_20 REAL,
                sma_50 REAL,
                sma_200 REAL,
                vol_20d_annualized REAL,
                volatility_annualized REAL,
                rsi_14 REAL,
                trend_regime TEXT,
                beta_60d_nifty REAL,
                volume_ratio_20d REAL,
                volume_zscore_50d REAL,
                volume_log_zscore_50d REAL,
                distance_52w_high REAL,
                distance_52w_low REAL,
                amihud_illiq_20d REAL,
                corwin_schultz_spread REAL,
                clv_vol_impulse_5d REAL,
                ttm_pe REAL,
                roe_pct REAL,
                debt_to_equity REAL,
                opm_pct REAL,
                is_orphaned INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT,
                PRIMARY KEY (symbol, trading_date)
            ) WITHOUT ROWID;
            """
        )
        qf_cols = _cols("quant_factors_daily")
        def _qcol(col: str, fallback: str = "NULL") -> str:
            return f"q.{col}" if col in qf_cols else fallback

        if has_fd_table:
            conn.execute(
                f"""
                INSERT INTO quant_factors_daily_v2 (
                    symbol, trading_date, close_cache, adj_close_cache, sessions_available, burn_in_complete,
                    ret_1d, ret_5d, ret_20d, momentum_1y, sma_20, sma_50, sma_200,
                    vol_20d_annualized, volatility_annualized, rsi_14, trend_regime, beta_60d_nifty,
                    volume_ratio_20d, volume_zscore_50d, volume_log_zscore_50d, distance_52w_high, distance_52w_low,
                    ttm_pe, roe_pct, debt_to_equity, opm_pct, is_orphaned, updated_at
                )
                SELECT
                    q.symbol, q.trading_date,
                    COALESCE({_qcol('close_cache')}, o.close, f.close),
                    COALESCE({_qcol('adj_close_cache')}, o.adj_close, o.close),
                    COALESCE({_qcol('sessions_available')}, f.sessions_available),
                    COALESCE({_qcol('burn_in_complete')}, f.burn_in_complete, 1),
                    q.ret_1d, q.ret_5d, q.ret_20d,
                    CASE WHEN COALESCE({_qcol('momentum_1y')}, f.momentum_1y) IS NOT NULL
                              AND ABS(COALESCE({_qcol('momentum_1y')}, f.momentum_1y)) > 5.0
                         THEN COALESCE({_qcol('momentum_1y')}, f.momentum_1y) / 100.0
                         ELSE COALESCE({_qcol('momentum_1y')}, f.momentum_1y) END,
                    q.sma_20, q.sma_50, q.sma_200,
                    COALESCE({_qcol('vol_20d_annualized')}, q.volatility_annualized),
                    q.volatility_annualized,
                    COALESCE({_qcol('rsi_14')}, f.rsi_14),
                    COALESCE({_qcol('trend_regime')}, f.trend_regime),
                    {_qcol('beta_60d_nifty')},
                    {_qcol('volume_ratio_20d')},
                    {_qcol('volume_zscore_50d')},
                    {_qcol('volume_log_zscore_50d')},
                    {_qcol('distance_52w_high')},
                    {_qcol('distance_52w_low')},
                    q.ttm_pe, q.roe_pct, q.debt_to_equity, q.opm_pct,
                    COALESCE(q.is_orphaned, 0), q.updated_at
                FROM quant_factors_daily q
                LEFT JOIN securities_master s ON q.symbol = s.symbol
                LEFT JOIN ohlcv_daily o ON q.symbol = o.symbol AND q.trading_date = o.trading_date AND o.series = 'EQ'
                LEFT JOIN factors_daily f ON q.symbol = f.symbol AND q.trading_date = f.trading_date
                WHERE COALESCE(q.is_orphaned, 0) = 0
                  AND (s.symbol IS NULL OR COALESCE(s.instrument_type, 'EQ') IN ('EQ', 'BE', 'SM'));
                """
            )
            conn.execute("DROP TABLE factors_daily;")
        else:
            conn.execute(
                f"""
                INSERT INTO quant_factors_daily_v2 (
                    symbol, trading_date, close_cache, adj_close_cache, sessions_available, burn_in_complete,
                    ret_1d, ret_5d, ret_20d, momentum_1y, sma_20, sma_50, sma_200,
                    vol_20d_annualized, volatility_annualized, rsi_14, trend_regime, beta_60d_nifty,
                    volume_ratio_20d, volume_zscore_50d, volume_log_zscore_50d, distance_52w_high, distance_52w_low,
                    ttm_pe, roe_pct, debt_to_equity, opm_pct, is_orphaned, updated_at
                )
                SELECT
                    q.symbol, q.trading_date,
                    {_qcol('close_cache')}, {_qcol('adj_close_cache')},
                    {_qcol('sessions_available')}, COALESCE({_qcol('burn_in_complete')}, 1),
                    q.ret_1d, q.ret_5d, q.ret_20d, {_qcol('momentum_1y')},
                    q.sma_20, q.sma_50, q.sma_200,
                    COALESCE({_qcol('vol_20d_annualized')}, q.volatility_annualized),
                    q.volatility_annualized, {_qcol('rsi_14')}, {_qcol('trend_regime')},
                    {_qcol('beta_60d_nifty')}, {_qcol('volume_ratio_20d')}, {_qcol('volume_zscore_50d')},
                    {_qcol('volume_log_zscore_50d')}, {_qcol('distance_52w_high')}, {_qcol('distance_52w_low')},
                    q.ttm_pe, q.roe_pct, q.debt_to_equity, q.opm_pct,
                    COALESCE(q.is_orphaned, 0), q.updated_at
                FROM quant_factors_daily q
                WHERE COALESCE(q.is_orphaned, 0) = 0;
                """
            )

        conn.execute("DROP TABLE quant_factors_daily;")
        conn.execute("ALTER TABLE quant_factors_daily_v2 RENAME TO quant_factors_daily;")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_qf_pit_active ON quant_factors_daily(trading_date DESC, symbol) WHERE is_orphaned = 0;")

        conn.execute("DROP VIEW IF EXISTS factors_daily;")
        conn.execute(
            """
            CREATE VIEW factors_daily AS
            SELECT
                q.symbol, q.trading_date,
                COALESCE(q.close_cache, o.close) AS close,
                COALESCE(q.adj_close_cache, o.adj_close, o.close) AS adj_close,
                o.volume, o.volume AS adj_volume,
                q.sessions_available, q.burn_in_complete,
                q.ret_1d, q.ret_5d, q.ret_20d, q.ret_20d AS return_20d,
                q.sma_20, q.sma_50, q.sma_200,
                COALESCE(q.vol_20d_annualized, q.volatility_annualized) AS volatility_20d,
                q.volatility_annualized, q.rsi_14, q.momentum_1y, q.trend_regime, q.updated_at
            FROM quant_factors_daily q
            LEFT JOIN ohlcv_daily o ON q.symbol = o.symbol AND q.trading_date = o.trading_date AND o.series = 'EQ';
            """
        )

    # 6. Drop redundant secondary-table indexes
    for stale_idx in (
        "idx_backtest_curve_run_date",
        "idx_fsa_symbol_period",
        "idx_fsq_symbol_period",
        "idx_ca_symbol_exdate",
        "idx_index_daily_date",
        "idx_index_daily_name_type_date",
        "idx_catalysts_symbol",
        "idx_market_catalysts_sym",
        "idx_catalysts_triggered_at",
        "idx_real_trade_exec_uniq",
        "idx_real_roundtrips_uniq",
        "idx_real_dp_uniq",
        "idx_real_cap_ledger_uniq",
    ):
        conn.execute(f"DROP INDEX IF EXISTS {stale_idx};")

    if _table_exists("evidence_records"):
        conn.execute("CREATE INDEX IF NOT EXISTS idx_evidence_sym_date ON evidence_records(symbol, effective_session_date DESC);")

    conn.execute("PRAGMA user_version = 17;")


def _migration_0018(conn: sqlite3.Connection) -> None:
    """Restore is_volume_spike_ratio and is_volume_spike_zscore on quant_factors_daily."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(quant_factors_daily)").fetchall()}
    if "is_volume_spike_ratio" not in cols:
        conn.execute(
            "ALTER TABLE quant_factors_daily ADD COLUMN is_volume_spike_ratio INTEGER NOT NULL DEFAULT 0;"
        )
        conn.execute(
            "UPDATE quant_factors_daily SET is_volume_spike_ratio = "
            "CASE WHEN COALESCE(volume_ratio_20d, 0) >= 2.5 THEN 1 ELSE 0 END;"
        )
    if "is_volume_spike_zscore" not in cols:
        conn.execute(
            "ALTER TABLE quant_factors_daily ADD COLUMN is_volume_spike_zscore INTEGER NOT NULL DEFAULT 0;"
        )
        conn.execute(
            "UPDATE quant_factors_daily SET is_volume_spike_zscore = "
            "CASE WHEN COALESCE(volume_zscore_50d, 0) >= 2.5 THEN 1 ELSE 0 END;"
        )
    conn.execute("PRAGMA user_version = 18;")


def _migration_0019(conn: sqlite3.Connection) -> None:
    """Unify real_capital_ledger canonical schema & ensure unique dedup indexes exist when autoindex is absent."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS real_capital_ledger (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            transaction_type TEXT,
            tx_date TEXT NOT NULL,
            voucher TEXT,
            debit REAL DEFAULT 0.0,
            credit REAL DEFAULT 0.0,
            running_balance REAL DEFAULT 0.0,
            created_at TEXT DEFAULT (datetime('now'))
        );
        """
    )
    existing_idx = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
    }
    if "sqlite_autoindex_real_trade_executions_1" not in existing_idx:
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_real_trade_exec_uniq "
            "ON real_trade_executions(order_id, trade_id, symbol, side, trade_date, qty, price);"
        )
    if "sqlite_autoindex_real_closed_roundtrips_1" not in existing_idx:
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_real_roundtrips_uniq "
            "ON real_closed_roundtrips(isin, symbol, buy_date, sell_date, qty, avg_buy_price, avg_sell_price);"
        )
    if "sqlite_autoindex_real_dp_charges_1" not in existing_idx:
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_real_dp_uniq "
            "ON real_dp_charges(isin, charge_date, qty_sold, total_charge);"
        )
    if "sqlite_autoindex_real_capital_ledger_1" not in existing_idx:
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_real_cap_ledger_uniq "
            "ON real_capital_ledger(transaction_type, tx_date, voucher, credit, debit);"
        )
    conn.execute("PRAGMA user_version = 19;")


def _migration_0020(conn: sqlite3.Connection) -> None:
    """Create Indian Income Tax Act FIFO Tax-Lot & Corporate Action Lot Ledger tables."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS real_tax_lots (
            lot_id TEXT PRIMARY KEY,
            account_id TEXT NOT NULL DEFAULT 'default',
            symbol TEXT NOT NULL,
            isin TEXT NOT NULL,
            acquired_date TEXT NOT NULL,
            original_qty REAL NOT NULL,
            remaining_qty REAL NOT NULL,
            cost_per_share_inr REAL NOT NULL,
            acquisition_source TEXT NOT NULL DEFAULT 'BUY',
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_real_tax_lots_sym_dt ON real_tax_lots(symbol, acquired_date);"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS real_closed_lot_matches (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id TEXT NOT NULL DEFAULT 'default',
            buy_lot_id TEXT NOT NULL,
            sell_exec_id TEXT NOT NULL,
            symbol TEXT NOT NULL,
            isin TEXT NOT NULL,
            buy_date TEXT NOT NULL,
            sell_date TEXT NOT NULL,
            financial_year TEXT NOT NULL,
            matched_qty REAL NOT NULL,
            buy_price_inr REAL NOT NULL,
            sell_price_inr REAL NOT NULL,
            holding_days INTEGER NOT NULL,
            tax_bucket TEXT NOT NULL,
            gross_gain_inr REAL NOT NULL,
            allocated_charges_inr REAL NOT NULL DEFAULT 0.0,
            dp_charge_inr REAL NOT NULL DEFAULT 0.0,
            net_gain_inr REAL NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_real_closed_lot_fy ON real_closed_lot_matches(financial_year, symbol);"
    )
    conn.execute("PRAGMA user_version = 20;")


def _migration_0021(conn: sqlite3.Connection) -> None:
    """Enforce at most ONE CHAMPION model per target_horizon_days in model_registry."""
    # Demote fake .json / /tmp/ champion entries created by legacy TwoStageTournamentRunner
    conn.execute(
        """
        UPDATE model_registry
        SET status = 'RETIRED'
        WHERE status = 'CHAMPION'
          AND (artifact_path IS NULL OR artifact_path LIKE '%.json' OR artifact_path LIKE '/tmp/%')
        """
    )
    # Keep only the newest CHAMPION per COALESCE(target_horizon_days, 20)
    conn.execute(
        """
        UPDATE model_registry
        SET status = 'RETIRED'
        WHERE status = 'CHAMPION'
          AND model_id NOT IN (
              SELECT model_id FROM (
                  SELECT model_id,
                         ROW_NUMBER() OVER (
                             PARTITION BY COALESCE(target_horizon_days, 20)
                             ORDER BY created_at DESC, model_id DESC
                         ) AS rn
                  FROM model_registry
                  WHERE status = 'CHAMPION'
              ) WHERE rn = 1
          )
        """
    )
    conn.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS uq_model_registry_one_champion_per_horizon
        ON model_registry(COALESCE(target_horizon_days, 20))
        WHERE status = 'CHAMPION';
        """
    )
    conn.execute("PRAGMA user_version = 21;")


def _migration_0022(conn: sqlite3.Connection) -> None:
    """Create Feature 1 (Alert Rules + Notification Outbox) and Feature 2 (Saved Screener Presets) tables."""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS alert_rules (
            rule_id TEXT PRIMARY KEY,
            symbol TEXT,
            rule_name TEXT NOT NULL,
            condition_json TEXT NOT NULL,
            cooldown_minutes INTEGER NOT NULL DEFAULT 60,
            is_active INTEGER NOT NULL DEFAULT 1,
            last_triggered_at TEXT,
            created_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS notification_outbox (
            event_id TEXT PRIMARY KEY,
            rule_id TEXT NOT NULL,
            symbol TEXT NOT NULL,
            channel TEXT NOT NULL DEFAULT 'IN_APP',
            payload_json TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'PENDING',
            retry_count INTEGER NOT NULL DEFAULT 0,
            dedupe_key TEXT UNIQUE NOT NULL,
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            dispatched_at TEXT
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS saved_screener_presets (
            preset_id TEXT PRIMARY KEY,
            name TEXT NOT NULL,
            description TEXT,
            predicate_ast_json TEXT NOT NULL,
            sorts_json TEXT NOT NULL DEFAULT '[]',
            created_at TEXT NOT NULL DEFAULT (datetime('now')),
            updated_at TEXT NOT NULL DEFAULT (datetime('now'))
        );
        """
    )
    conn.execute("PRAGMA user_version = 22;")


def _migration_0023(conn: sqlite3.Connection) -> None:
    """Creates shareholding_patterns table for point-in-time promoter/FII/DII ownership."""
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


def _migration_0024(conn: sqlite3.Connection) -> None:
    """Synchronizes SQLite PRAGMA user_version with the numbered migration ledger."""
    conn.execute("PRAGMA user_version = 24;")


def _migration_0025(conn: sqlite3.Connection) -> None:
    """Creates ml_trial_ledger in canonical schema so durable-state restore works on cold start."""
    conn.execute("""
        CREATE TABLE IF NOT EXISTS ml_trial_ledger (
            trial_id TEXT PRIMARY KEY,
            runner TEXT NOT NULL,
            candidate_name TEXT NOT NULL,
            horizon_days INTEGER NOT NULL,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
    """)
    conn.execute("PRAGMA user_version = 25;")


ALL_MIGRATIONS: List[Tuple[str, Callable[[sqlite3.Connection], None]]] = [
    ("0001_baseline_schema", _migration_0001),
    ("0002_truth_layer_invariants", _migration_0002),
    ("0003_adaptive_ml_and_supervisor", _migration_0003),
    ("0004_data_provenance_and_synthetic_quarantine", _migration_0004),
    ("0005_corporate_disclosures_truth_and_eq_reconciliation", _migration_0005),
    ("0006_model_registry_metrics_and_supervisor_invariant", _migration_0006),
    ("0007_durable_job_engine_and_event_stream", _migration_0007),
    ("0008_multi_horizon_models_and_rebalance_ledger", _migration_0008),
    ("0009_allow_nullable_horizon_model", _migration_0009),
    ("0010_portfolio_execution_ledger", _migration_0010),
    ("0011_corporate_actions_and_backfill_checkpoints", _migration_0011),
    ("0012_v8_dynamic_capital_and_telemetry", _migration_0012),
    ("0013_index_optimization_and_covering_indexes", _migration_0013),
    ("0014_canonical_user_and_tr_schema", _migration_0014),
    ("0015_reconcile_canonical_user_tables", _migration_0015),
    ("0016_screener_mv_and_selectivity_metadata", _migration_0016),
    ("0017_consolidate_factors_and_without_rowid", _migration_0017),
    ("0018_restore_volume_spike_flags", _migration_0018),
    ("0019_unify_real_capital_ledger", _migration_0019),
    ("0020_real_tax_lots_and_ca", _migration_0020),
    ("0021_one_champion_per_horizon", _migration_0021),
    ("0022_features_alerts_and_presets", _migration_0022),
    ("0023_shareholding_patterns_table", _migration_0023),
    ("0024_sync_user_version", _migration_0024),
    ("0025_ml_trial_ledger", _migration_0025),
]


def run_all_migrations(conn: sqlite3.Connection) -> int:
    """Runs all unapplied migrations sequentially. Returns number of migrations applied."""
    applied_count = 0
    for mig_id, mig_fn in ALL_MIGRATIONS:
        if apply_migration(conn, mig_id, mig_fn):
            applied_count += 1
    return applied_count
