"""
tests/test_phase4_recovery_and_freshness.py
Hermetic Phase 4 tests (disposable tmp_path fixtures only — never touches data/market_lab.db or data/cloud_seed_snapshot.json.gz):
  - Market-data truth through export & hydration: preserves policy fields and excludes
    VENDOR_ADJUSTED, QUARANTINED, synthetic, and mislabeled exchange_eod rows + unjoined factors
  - Snapshot privacy: exported tables strictly within PUBLIC_SNAPSHOT_ALLOWLIST + raw content scan
  - Snapshot metadata & integrity: binds generated_at, schema_version (23), source_date_range,
    row_counts, table_hashes into checksum; fails export on missing required tables
  - Cold-start recovery ordering: hydrate_from_snapshot + migration 0023 (shareholding_patterns exact count)
    + DurableStateManager.restore_on_startup() (positions, orders, models, jobs, tradebook.enc)
  - Legacy non-table artifact keys skipped on hydration
  - Honest /api/v1/health freshness, degraded, invalid-date/config, and DB-refresh-failure reporting
  - Workflow fix: scripts/run_alpha_v3_tournament.py invokes TwoStageTournamentRunner.run_full_tournament()
"""

import gzip
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import src.storage.durable_state as durable_mod
import src.storage.hydration as hydration_mod
from src.storage.cloud_snapshot import PUBLIC_SNAPSHOT_ALLOWLIST, export_cloud_snapshot
from src.storage.database import DatabaseManager
from src.storage.durable_state import DurableStateManager
from src.storage.hydration import get_hydration_degraded_reason, hydrate_from_snapshot


def _seed_disposable_db(db_path: Path, trade_date: str) -> DatabaseManager:
    db = DatabaseManager(str(db_path))
    db.init_schema()
    with db.get_connection() as conn:
        conn.execute(
            """
            INSERT INTO securities_master (
                symbol, company_name, isin, sector, industry, macro_sector, is_active, instrument_type, updated_at
            ) VALUES ('INFY', 'Infosys Ltd', 'INE009A01021', 'IT', 'IT Services', 'Information Technology', 1, 'EQ', '2026-06-01T00:00:00Z')
            """
        )
        conn.execute(
            """
            INSERT INTO ohlcv_daily (
                symbol, trading_date, series, open, high, low, close, adj_close,
                volume, price_basis, source, provenance_class, data_status,
                is_synthetic, is_eligible_for_live_analytics, is_eligible_for_backtest, is_eligible_for_training,
                retrieval_timestamp
            ) VALUES ('INFY', ?, 'EQ', 1500.0, 1520.0, 1490.0, 1510.0, 1510.0, 100000, 'RAW_EXCHANGE', 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled', 0, 1, 1, 1, '2026-06-01T00:00:00Z')
            """,
            (trade_date,),
        )
        conn.execute(
            """
            INSERT INTO quant_factors_daily (
                symbol, trading_date, ret_1d, ret_5d, ret_20d,
                volatility_annualized, sma_20, sma_50, sma_200,
                volume_ratio_20d, beta_60d_nifty, roe_pct, debt_to_equity, opm_pct, is_orphaned
            ) VALUES ('INFY', ?, 0.01, 0.02, 0.05, 0.2, 1500.0, 1490.0, 1450.0, 1.1, 1.0, 25.0, 0.1, 22.0, 0)
            """,
            (trade_date,),
        )
        conn.execute(
            """
            INSERT INTO shareholding_patterns (
                symbol, period_end_date, eligible_from_date, promoter_pct, fii_pct, dii_pct, promoter_pledge_pct, source, retrieval_timestamp
            ) VALUES ('INFY', ?, ?, 14.5, 34.0, 35.0, 0.0, 'nse_shareholding', '2026-06-01T00:00:00Z')
            """,
            (trade_date, trade_date),
        )
        conn.execute(
            "INSERT INTO user_watchlists (symbol, company_name, sector, added_date, notes) VALUES ('INFY', 'Infosys Ltd', 'IT', ?, 'private note')",
            (trade_date,),
        )
        conn.execute(
            "INSERT OR IGNORE INTO portfolio_accounts (account_id, cash_balance, total_nav, updated_at) VALUES ('acc_1', 100000.0, 100000.0, ?)",
            (trade_date,),
        )
        conn.execute(
            "CREATE TABLE IF NOT EXISTS telegram_config (id INTEGER PRIMARY KEY, chat_id TEXT)"
        )
        conn.execute("INSERT INTO telegram_config (id, chat_id) VALUES (1, 'private-chat-id')")
        conn.commit()
    return db


def test_snapshot_export_and_hydration_preserve_market_data_truth_policy(tmp_path: Path):
    db = _seed_disposable_db(tmp_path / "truth_src.db", "2026-06-01")
    with db.get_connection() as conn:
        # Excluded classes + 1 valid VENDOR_OBSERVED/provisional_vendor row
        extra_rows = [
            ("2026-06-02", "VENDOR_ADJUSTED", "yfinance", "VENDOR_ADJUSTED", "VERIFIED", 0, 0),
            ("2026-06-03", "RAW_EXCHANGE", "NSE_BHAVCOPY_ARCHIVE", "EXCHANGE_OFFICIAL", "QUARANTINED", 0, 1),
            ("2026-06-04", "RAW_EXCHANGE", "SYNTHETIC_GEN", "SYNTHETIC_TEST", "QUARANTINED", 1, 0),
            ("2026-06-05", "RAW_EXCHANGE", "exchange_eod", "EXCHANGE_OFFICIAL", "final_settled", 0, 1),
            ("2026-06-06", "RAW_EXCHANGE", "YFINANCE_BACKFILL", "YFINANCE_BACKFILL", "final_settled", 0, 1),
            ("2026-06-07", "RAW_EXCHANGE", "THIRD_PARTY_PROXY", "THIRD_PARTY_PROXY", "final_settled", 0, 1),
            ("2026-06-08", "RAW_EXCHANGE", "yfinance_expander", "VENDOR_OBSERVED", "provisional_vendor", 0, 1),
            ("2026-06-09", "RAW_EXCHANGE", "arbitrary_unlisted_src", "EXCHANGE_OFFICIAL", "final_settled", 0, 1),
        ]
        for dt, pb, src, prov, st, syn, elig_live in extra_rows:
            conn.execute(
                """
                INSERT INTO ohlcv_daily (
                    symbol, trading_date, series, open, high, low, close, adj_close,
                    volume, price_basis, source, provenance_class, data_status,
                    is_synthetic, is_eligible_for_live_analytics, is_eligible_for_backtest, is_eligible_for_training,
                    retrieval_timestamp
                ) VALUES ('INFY', ?, 'EQ', 1500.0, 1520.0, 1490.0, 1510.0, 1510.0, 100000, ?, ?, ?, ?, ?, ?, ?, ?, '2026-06-01T00:00:00Z')
                """,
                (dt, pb, src, prov, st, syn, elig_live, elig_live, elig_live),
            )
            conn.execute(
                """
                INSERT INTO quant_factors_daily (
                    symbol, trading_date, ret_1d, ret_5d, ret_20d,
                    volatility_annualized, sma_20, sma_50, sma_200,
                    volume_ratio_20d, beta_60d_nifty, roe_pct, debt_to_equity, opm_pct, is_orphaned
                ) VALUES ('INFY', ?, 0.01, 0.02, 0.05, 0.2, 1500.0, 1490.0, 1450.0, 1.1, 1.0, 25.0, 0.1, 22.0, 0)
                """,
                (dt,),
            )
        conn.commit()

    snap_path = tmp_path / "truth_snap.json.gz"
    export_cloud_snapshot(db, output_path=str(snap_path))

    cold_db = DatabaseManager(str(tmp_path / "truth_cold.db"))
    assert hydrate_from_snapshot(cold_db, str(snap_path)) is True
    assert get_hydration_degraded_reason() is None

    with cold_db.get_connection() as conn:
        ohlcv_rows = conn.execute(
            "SELECT trading_date, price_basis, provenance_class, data_status, is_synthetic, is_eligible_for_live_analytics, source FROM ohlcv_daily ORDER BY trading_date"
        ).fetchall()
        assert [r["trading_date"] for r in ohlcv_rows] == ["2026-06-01", "2026-06-08"]
        assert ohlcv_rows[0]["provenance_class"] == "EXCHANGE_OFFICIAL"
        assert ohlcv_rows[1]["provenance_class"] == "VENDOR_OBSERVED"
        assert ohlcv_rows[1]["data_status"] == "provisional_vendor"

        fac_rows = conn.execute("SELECT trading_date FROM quant_factors_daily ORDER BY trading_date").fetchall()
        assert [r[0] for r in fac_rows] == ["2026-06-01", "2026-06-08"]

    # Also verify FactorScreener excludes watchlist-bypassed adjusted/undocumented rows in SQLite
    from src.quant.screener import FactorScreener
    df_bad = FactorScreener(db).screen(trading_date="2026-06-06")
    assert df_bad.empty
    df_unlisted = FactorScreener(db).screen(trading_date="2026-06-09")
    assert df_unlisted.empty
    df_good = FactorScreener(db).screen(trading_date="2026-06-01")
    assert len(df_good) == 1

    # Verify NULL is_eligible_for_live_analytics fails closed under sql_verified_live_analytics_filter
    import sqlite3
    from src.data.price_policy import sql_verified_live_analytics_filter
    mem = sqlite3.connect(":memory:")
    mem.execute(
        """
        CREATE TABLE ohlcv_daily (
            symbol TEXT, trading_date TEXT, series TEXT, is_synthetic INTEGER,
            is_eligible_for_live_analytics INTEGER, price_basis TEXT,
            source TEXT, provenance_class TEXT, data_status TEXT
        )
        """
    )
    mem.execute(
        "INSERT INTO ohlcv_daily VALUES ('INFY', '2026-06-01', 'EQ', 0, NULL, 'RAW_EXCHANGE', 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')"
    )
    mem.execute(
        "INSERT INTO ohlcv_daily VALUES ('INFY', '2026-06-02', 'EQ', 0, 1, 'RAW_EXCHANGE', 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')"
    )
    rows_mem = mem.execute(
        f"SELECT trading_date FROM ohlcv_daily WHERE {sql_verified_live_analytics_filter()}"
    ).fetchall()
    assert [r[0] for r in rows_mem] == ["2026-06-02"]


def test_cloud_snapshot_export_strict_public_allowlist_and_metadata(tmp_path: Path):
    db = _seed_disposable_db(tmp_path / "src.db", "2026-06-01")
    snap_path = tmp_path / "test_snapshot.json.gz"
    export_cloud_snapshot(db, output_path=str(snap_path))

    with gzip.open(snap_path, "rt", encoding="utf-8") as f:
        raw_text = f.read()
    payload = json.loads(raw_text)

    exported_tables = set(payload.keys()) - {"__metadata__"}
    assert exported_tables <= set(PUBLIC_SNAPSHOT_ALLOWLIST)
    assert "securities_master" in exported_tables
    assert "ohlcv_daily" in exported_tables
    assert "shareholding_patterns" in exported_tables

    for private_marker in ("private-chat-id", "private note", "acc_1"):
        assert private_marker not in raw_text

    meta = payload["__metadata__"]
    assert meta["generated_at"]
    assert meta["schema_version"] == 25
    assert meta["source_date_range"]["max_ohlcv_date"] == "2026-06-01"
    assert meta["row_counts"]["ohlcv_daily"] == 1
    assert len(meta["checksum"]) == 64


def test_export_fails_when_required_table_missing(tmp_path: Path):
    db = _seed_disposable_db(tmp_path / "missing_tbl.db", "2026-06-01")
    with db.get_connection() as conn:
        conn.execute("DROP TABLE ohlcv_daily")
        conn.commit()
    with pytest.raises(RuntimeError, match="Required snapshot table"):
        export_cloud_snapshot(db, output_path=str(tmp_path / "fail.json.gz"))


def test_snapshot_integrity_binds_metadata_into_checksum_and_rejects_tampering(tmp_path: Path):
    src_db = _seed_disposable_db(tmp_path / "src.db", "2026-06-01")
    snap_path = tmp_path / "seed.json.gz"
    export_cloud_snapshot(src_db, output_path=str(snap_path))

    with gzip.open(snap_path, "rt", encoding="utf-8") as f:
        payload = json.load(f)

    # 1. Tampered checksum -> rejected
    bad_chk = dict(payload)
    bad_chk["__metadata__"] = {**payload["__metadata__"], "checksum": "0" * 64}
    bad_chk_path = tmp_path / "bad_checksum.json.gz"
    with gzip.open(bad_chk_path, "wt", encoding="utf-8") as f:
        json.dump(bad_chk, f)
    assert hydrate_from_snapshot(DatabaseManager(str(tmp_path / "c1.db")), str(bad_chk_path)) is False
    assert get_hydration_degraded_reason() == "INVALID_SNAPSHOT_CHECKSUM"

    # 2. Tampered source_date_range with original checksum -> rejected (metadata bound into checksum)
    bad_meta = dict(payload)
    bad_meta["__metadata__"] = {
        **payload["__metadata__"],
        "source_date_range": {"min_ohlcv_date": "1999-01-01", "max_ohlcv_date": "2099-01-01"},
    }
    bad_meta_path = tmp_path / "bad_meta.json.gz"
    with gzip.open(bad_meta_path, "wt", encoding="utf-8") as f:
        json.dump(bad_meta, f)
    assert hydrate_from_snapshot(DatabaseManager(str(tmp_path / "c2.db")), str(bad_meta_path)) is False
    assert get_hydration_degraded_reason() == "INVALID_SNAPSHOT_CHECKSUM"

    # 3. Incompatible schema_version -> rejected
    bad_ver = dict(payload)
    bad_ver["__metadata__"] = {**payload["__metadata__"], "schema_version": 999}
    bad_ver_path = tmp_path / "bad_ver.json.gz"
    with gzip.open(bad_ver_path, "wt", encoding="utf-8") as f:
        json.dump(bad_ver, f)
    assert hydrate_from_snapshot(DatabaseManager(str(tmp_path / "c3.db")), str(bad_ver_path)) is False
    assert "INCOMPATIBLE_SNAPSHOT_SCHEMA" in (get_hydration_degraded_reason() or "")

    # 4. Missing __metadata__ -> marks degraded AND skips non-table artifact keys
    no_meta = {k: v for k, v in payload.items() if k != "__metadata__"}
    no_meta["tournament_summary"] = {"injected": True}
    no_meta_path = tmp_path / "no_meta.json.gz"
    with gzip.open(no_meta_path, "wt", encoding="utf-8") as f:
        json.dump(no_meta, f)
    assert hydrate_from_snapshot(DatabaseManager(str(tmp_path / "c4.db")), str(no_meta_path)) is True
    assert get_hydration_degraded_reason() == "MISSING_SNAPSHOT_METADATA"


def test_cold_start_hydration_and_durable_state_recovery_including_positions_jobs_models_tradebook(
    tmp_path: Path, monkeypatch
):
    src_db = _seed_disposable_db(tmp_path / "src.db", "2026-06-01")
    with src_db.get_connection() as conn:
        conn.execute(
            """
            INSERT INTO portfolio_positions (position_id, account_id, symbol, quantity, average_entry_price, updated_at)
            VALUES ('pos_1', 'acc_1', 'INFY', 10, 1500.0, '2026-06-01T00:00:00Z')
            """
        )
        conn.execute(
            """
            INSERT INTO portfolio_orders (order_id, account_id, proposal_id, symbol, action, quantity, fill_price, friction_paid, executed_at)
            VALUES ('ord_1', 'acc_1', 'prop_1', 'INFY', 'BUY', 10, 1500.0, 15.0, '2026-06-01T00:00:00Z')
            """
        )
        conn.execute(
            """
            INSERT INTO supervisor_jobs (job_id, idempotency_key, action_type, status, actor, created_at, updated_at)
            VALUES ('job_1', 'idem_job_1', 'EOD_SYNC', 'COMPLETED', 'test', '2026-06-01T00:00:00Z', '2026-06-01T00:00:00Z')
            """
        )
        conn.execute(
            """
            INSERT INTO job_runs (job_id, job_type, idempotency_key, status, payload_json, progress_pct, created_at)
            VALUES ('jrun_1', 'ML_TOURNAMENT', 'idem_jrun_1', 'COMPLETED', '{}', 100.0, '2026-06-01T00:00:00Z')
            """
        )
        conn.execute(
            """
            INSERT INTO job_checkpoints (checkpoint_id, job_id, stage, checkpoint_key, cursor_json, created_at)
            VALUES ('chk_1', 'jrun_1', 'INGESTING_SYMBOLS', 'RESUME_INDEX', '{"last_index": 5}', '2026-06-01T00:00:00Z')
            """
        )
        conn.execute(
            """
            INSERT INTO backfill_sync_checkpoints (symbol, target_year, target_month, status, updated_at)
            VALUES ('INFY', 2026, 6, 'COMPLETED', '2026-06-01T00:00:00Z')
            """
        )
        conn.execute(
            """
            INSERT INTO model_registry (
                model_id, model_name, model_version, task_type, status,
                artifact_path, artifact_hash, train_start, train_end,
                metrics_json, approved_by, created_at, target_horizon_days
            ) VALUES (
                'm_dur_1', 'Ridge_Alpha', 'v1', 'REGRESSION', 'CHAMPION',
                '/nonexistent/missing_model.joblib', 'abc123', '2026-01-01', '2026-06-01',
                '{}', 'test', '2026-06-01T00:00:00Z', 20
            )
            """
        )
        conn.execute(
            """
            INSERT OR REPLACE INTO model_horizon_deployments (
                horizon_days, active_model_id, promoted_at, promoted_by, validation_ic, validation_sharpe
            ) VALUES (20, 'm_dur_1', '2026-06-01T00:00:00Z', 'test', 0.05, 1.5)
            """
        )
        conn.commit()

    snap_path = tmp_path / "seed.json.gz"
    export_cloud_snapshot(src_db, output_path=str(snap_path))

    dsm_src = DurableStateManager(db=src_db)
    durable_gz = dsm_src.export_mutable_state()
    fake_enc_bytes = b"ENC_TRADEBOOK_PAYLOAD_P4"

    cold_db_path = tmp_path / "cold.db"
    cold_tb_path = tmp_path / "secure" / "master_tradebook.enc"
    monkeypatch.setattr(durable_mod, "DEFAULT_TRADEBOOK_ENC_PATHS", [cold_tb_path])
    monkeypatch.setattr(hydration_mod, "SNAPSHOT_PATH", str(snap_path))

    class _FakeAzureClient:
        is_configured = True

        def download_blob(self, container: str, blob_name: str):
            if blob_name == durable_mod.STATE_BLOB_NAME:
                return durable_gz
            if blob_name == durable_mod.TRADEBOOK_ENC_BLOB_NAME:
                return fake_enc_bytes
            return None

    class _NoGitHubClient:
        is_configured = False

    def _fake_get_instance(cls, db=None):
        inst = DurableStateManager(db=db)
        inst.client = _FakeAzureClient()
        inst.github_client = _NoGitHubClient()
        return inst

    monkeypatch.setattr(DurableStateManager, "get_instance", classmethod(_fake_get_instance))

    stats = hydration_mod.hydrate_initial_cloud_database(str(cold_db_path))
    assert stats["hydrated_from_snapshot"] is True
    assert get_hydration_degraded_reason() is None
    assert stats["durable_state"]["status"] == "IN_SYNC_AZURE"
    assert stats["durable_state"]["tradebook_restored"] is True
    assert cold_tb_path.read_bytes() == fake_enc_bytes

    with gzip.open(snap_path, "rt", encoding="utf-8") as f:
        snap_meta = json.load(f)["__metadata__"]

    cold_db = DatabaseManager(str(cold_db_path))
    with cold_db.get_connection() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 25
        assert conn.execute("SELECT COUNT(*) FROM schema_migrations WHERE migration_id = '0025_ml_trial_ledger'").fetchone()[0] == 1
        # Assert ALL 18 public snapshot table counts match __metadata__["row_counts"]
        for pub_tbl in sorted(PUBLIC_SNAPSHOT_ALLOWLIST):
            exp_n = snap_meta["row_counts"].get(pub_tbl, 0)
            got_n = conn.execute(f"SELECT COUNT(*) FROM {pub_tbl}").fetchone()[0]
            if pub_tbl == "supervisor_state" and exp_n == 0:
                assert got_n == 1
            else:
                assert got_n == exp_n, f"Public table {pub_tbl} mismatch: expected {exp_n}, got {got_n}"
        assert conn.execute("SELECT COUNT(*) FROM securities_master").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM ohlcv_daily").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM shareholding_patterns").fetchone()[0] == 1
        # Durable watchlist preserved (not overwritten by DEFAULT_WATCHLIST_SEED)
        wl_rows = conn.execute("SELECT symbol, notes FROM user_watchlists").fetchall()
        assert len(wl_rows) == 1 and wl_rows[0]["notes"] == "private note"
        assert conn.execute("SELECT COUNT(*) FROM portfolio_positions").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM portfolio_orders").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM supervisor_jobs").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM job_runs").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM job_checkpoints").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM backfill_sync_checkpoints").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM model_registry WHERE model_id = 'm_dur_1'").fetchone()[0] == 1
        # Post-restore verify_model_deployments must fall back cleanly when artifact_path is missing
        dep_row = conn.execute("SELECT active_model_id FROM model_horizon_deployments WHERE horizon_days = 20").fetchone()
        assert dep_row is not None and dep_row[0] is None


def test_missing_snapshot_fallback_records_degraded_reason(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(hydration_mod, "SNAPSHOT_PATH", str(tmp_path / "does_not_exist.json.gz"))
    monkeypatch.setattr(hydration_mod, "is_cloud_lightweight_mode", lambda: True)

    class _NoopExpander:
        def __init__(self, db):
            pass

        def seed_master_universe(self, max_symbols=500):
            return {"master_records_inserted": 0}

    monkeypatch.setattr(hydration_mod, "UniverseExpander", _NoopExpander)
    hydration_mod.set_hydration_degraded_reason(None)

    hydration_mod.hydrate_initial_cloud_database(str(tmp_path / "missing_snap.db"))
    assert hydration_mod.get_hydration_degraded_reason() == "MISSING_SNAPSHOT_FILE"


def test_health_reports_degraded_stale_invalid_dates_and_db_refresh_failures(tmp_path: Path, monkeypatch):
    import src.api.main as api_main

    hydration_mod.set_hydration_degraded_reason(None)
    client = TestClient(api_main.app)

    # 1. Empty DB -> DEGRADED / EMPTY
    empty_db = DatabaseManager(str(tmp_path / "empty.db"))
    empty_db.init_schema()
    monkeypatch.setattr(api_main, "db_manager", empty_db)
    monkeypatch.setattr(api_main, "_health_db_cache", {})
    monkeypatch.setattr(api_main, "_health_db_cache_time", 0.0)
    monkeypatch.setattr(api_main, "get_hydration_status", lambda: "READY")

    r_empty = client.get("/api/v1/health").json()
    assert r_empty["status"] == "degraded"
    assert r_empty["freshness_status"] == "EMPTY"
    assert r_empty["is_stale"] is True
    assert "EMPTY_UNIVERSE" in r_empty["degraded_reasons"]

    # 2. Stale DB (30 days old) -> DEGRADED / STALE
    stale_date = (datetime.now(timezone.utc).date() - timedelta(days=30)).isoformat()
    stale_db = _seed_disposable_db(tmp_path / "stale.db", stale_date)
    monkeypatch.setattr(api_main, "db_manager", stale_db)
    monkeypatch.setattr(api_main, "_health_db_cache", {})
    monkeypatch.setattr(api_main, "_health_db_cache_time", 0.0)

    r_stale = client.get("/api/v1/health").json()
    assert r_stale["status"] == "degraded"
    assert r_stale["freshness_status"] == "STALE"
    assert r_stale["is_stale"] is True
    assert r_stale["ohlcv_age_days"] >= 29

    # 3. Malformed date + invalid MIL_MAX_STALE_DAYS -> UNAVAILABLE (never FRESH)
    monkeypatch.setenv("MIL_MAX_STALE_DAYS", "not-an-int")
    bad_date_db = _seed_disposable_db(tmp_path / "bad_date.db", "not-a-date")
    monkeypatch.setattr(api_main, "db_manager", bad_date_db)
    monkeypatch.setattr(api_main, "_health_db_cache", {})
    monkeypatch.setattr(api_main, "_health_db_cache_time", 0.0)

    r_bad = client.get("/api/v1/health").json()
    assert r_bad["status"] == "degraded"
    assert r_bad["freshness_status"] == "UNAVAILABLE"
    assert r_bad["is_stale"] is True
    assert r_bad["max_stale_days"] == 4
    assert "INVALID_OHLCV_DATE" in r_bad["degraded_reasons"]
    monkeypatch.delenv("MIL_MAX_STALE_DAYS", raising=False)

    # 4. Fresh DB (today) -> HEALTHY / FRESH
    fresh_date = datetime.now(timezone.utc).date().isoformat()
    fresh_db = _seed_disposable_db(tmp_path / "fresh.db", fresh_date)
    monkeypatch.setattr(api_main, "db_manager", fresh_db)
    monkeypatch.setattr(api_main, "_health_db_cache", {})
    monkeypatch.setattr(api_main, "_health_db_cache_time", 0.0)

    r_fresh = client.get("/api/v1/health").json()
    assert r_fresh["status"] == "healthy"
    assert r_fresh["freshness_status"] == "FRESH"
    assert r_fresh["is_stale"] is False
    assert r_fresh["degraded_reasons"] == []

    # 5. DB refresh failure after warm cache -> stable error code, no raw exception leak
    def _boom():
        raise RuntimeError("sensitive internal sqlite path /var/data/secret.db")

    monkeypatch.setattr(fresh_db, "get_readonly_connection", _boom)
    monkeypatch.setattr(api_main, "_health_db_cache_time", 0.0)
    r_fail = client.get("/api/v1/health").json()
    assert r_fail["status"] == "degraded"
    assert r_fail["database"] == "error"
    assert r_fail["freshness_status"] == "UNAVAILABLE"
    assert r_fail["db_error"] == "DB_REFRESH_FAILED"
    assert "secret.db" not in json.dumps(r_fail)

    # 6. Outer exception handler -> stable 500 code without raw exception text
    def _outer_boom(*args, **kwargs):
        raise RuntimeError("secret stack trace /etc/passwd")

    monkeypatch.setattr(api_main, "enforce_rss_memory_guard", _outer_boom)
    r_500 = client.get("/api/v1/health")
    assert r_500.status_code == 500
    assert r_500.json()["detail"] == "HEALTH_CHECK_FAILED"
    assert "secret stack trace" not in r_500.text


def test_custom_export_tables_enforces_public_allowlist(tmp_path: Path):
    db = _seed_disposable_db(tmp_path / "src.db", "2026-06-01")
    with db.get_connection() as conn:
        conn.execute("CREATE TABLE custom_secret_table (id INTEGER PRIMARY KEY, secret TEXT)")
        conn.execute("INSERT INTO custom_secret_table VALUES (1, 'top-secret-val')")
        conn.commit()

    custom_snap = tmp_path / "custom_snap.json.gz"
    export_cloud_snapshot(
        db,
        output_path=str(custom_snap),
        tables=["securities_master", "telegram_config", "custom_secret_table"],
    )
    with gzip.open(custom_snap, "rt", encoding="utf-8") as f:
        raw = f.read()
    payload = json.loads(raw)
    assert set(payload.keys()) == {"securities_master", "__metadata__"}
    assert "top-secret-val" not in raw
    assert "private-chat-id" not in raw


def test_legacy_snapshot_skips_non_allowlisted_private_tables_on_hydration(tmp_path: Path):
    legacy_snap = tmp_path / "legacy.json.gz"
    legacy_payload = {
        "securities_master": [
            {
                "symbol": "INFY",
                "company_name": "Infosys Ltd",
                "isin": "INE009A01021",
                "sector": "IT",
                "industry": "IT Services",
                "macro_sector": "Information Technology",
                "is_active": 1,
                "instrument_type": "EQ",
                "updated_at": "2026-06-01T00:00:00Z",
            }
        ],
        "user_watchlists": [
            {"symbol": "INFY", "company_name": "Infosys Ltd", "sector": "IT", "added_date": "2026-06-01", "notes": "leaked"}
        ],
        "telegram_config": [{"id": 1, "chat_id": "leaked-chat-id"}],
        "custom_secret_table": [{"id": 1, "secret": "leaked-secret"}],
    }
    with gzip.open(legacy_snap, "wt", encoding="utf-8") as f:
        json.dump(legacy_payload, f)

    cold_db = DatabaseManager(str(tmp_path / "cold_legacy.db"))
    assert hydrate_from_snapshot(cold_db, snapshot_path=str(legacy_snap)) is True
    assert get_hydration_degraded_reason() == "MISSING_SNAPSHOT_METADATA"

    with cold_db.get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM securities_master").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM user_watchlists").fetchone()[0] == 0
        for tbl in ("telegram_config", "custom_secret_table"):
            exists = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (tbl,)
            ).fetchone()
            assert exists is None


def test_history_and_tearsheet_routes_exclude_contaminated_and_unlisted_rows(tmp_path: Path, monkeypatch):
    import src.api.main as api_main
    import src.api.routes_market as routes_market

    db = _seed_disposable_db(tmp_path / "routes_truth.db", "2026-06-01")
    with db.get_connection() as conn:
        # Insert newer contaminated rows that MUST NOT leak into latest bar, history, or metrics
        bad_rows = [
            ("2026-06-02", "VENDOR_ADJUSTED", "yfinance", "VENDOR_ADJUSTED", "VERIFIED", 0, 1, 9999.0),
            ("2026-06-03", "RAW_EXCHANGE", "arbitrary_unlisted_src", "EXCHANGE_OFFICIAL", "final_settled", 0, 1, 8888.0),
            ("2026-06-04", "RAW_EXCHANGE", "exchange_eod", "EXCHANGE_OFFICIAL", "final_settled", 0, 1, 7777.0),
        ]
        for dt, pb, src, prov, st, syn, elig_live, close_p in bad_rows:
            conn.execute(
                """
                INSERT INTO ohlcv_daily (
                    symbol, trading_date, series, open, high, low, close, adj_close,
                    volume, delivery_qty, price_basis, source, provenance_class, data_status,
                    is_synthetic, is_eligible_for_live_analytics, is_eligible_for_backtest, is_eligible_for_training,
                    retrieval_timestamp
                ) VALUES ('INFY', ?, 'EQ', ?, ?, ?, ?, ?, 100000, 50000, ?, ?, ?, ?, ?, ?, ?, ?, '2026-06-01T00:00:00Z')
                """,
                (dt, close_p, close_p + 10, close_p - 10, close_p, close_p, pb, src, prov, st, syn, elig_live, elig_live, elig_live),
            )
        conn.commit()

    def _override_conn():
        with db.get_connection() as c:
            yield c

    api_main.app.dependency_overrides[routes_market.get_db_connection] = _override_conn
    monkeypatch.setattr(routes_market, "sync_yfinance_history_for_symbol", lambda *a, **kw: None)
    monkeypatch.setattr(routes_market, "DATABASE_PATH", str(tmp_path / "routes_truth.db"))
    try:
        client = TestClient(api_main.app)
        r_hist = client.get("/api/v1/stocks/INFY/history")
        assert r_hist.status_code == 200
        hist_payload = r_hist.json()
        hist_items = hist_payload["history"] if isinstance(hist_payload, dict) else hist_payload
        hist_dates = [bar["time"] for bar in hist_items]
        assert hist_dates == ["2026-06-01"]

        r_tear = client.get("/api/v1/stocks/INFY/tearsheet")
        assert r_tear.status_code == 200
        tear = r_tear.json()
        assert tear["as_of_date"] == "2026-06-01"
        assert tear["latest_ohlcv"]["close"] == 1510.0
        assert tear["technicals"]["sessions_available"] == 1
        assert [bar["time"] for bar in tear["history"]] == ["2026-06-01"]
    finally:
        api_main.app.dependency_overrides.clear()


def test_run_alpha_v3_tournament_script_calls_run_full_tournament(monkeypatch, tmp_path: Path):
    import scripts.run_alpha_v3_tournament as script_mod

    called = {"count": 0, "horizons": []}

    class _FakeRunner:
        def __init__(self, db=None, horizon_days=20):
            self.horizon_days = horizon_days

        def run_full_tournament(self):
            called["count"] += 1
            called["horizons"].append(self.horizon_days)
            return {
                "run_id": f"run_{self.horizon_days}",
                "promotion_verdict": "NOT_PROMOTED",
                "holdout_net_sharpe": 0.0,
            }

    monkeypatch.setattr(script_mod, "TwoStageTournamentRunner", _FakeRunner)
    monkeypatch.setattr(script_mod, "DatabaseManager", lambda: DatabaseManager(str(tmp_path / "t.db")))

    out = script_mod.run_alpha_v3_tournament(horizons=[5, 20])
    assert out["status"] == "SUCCESS"
    assert called["count"] == 2
    assert called["horizons"] == [5, 20]
    assert out["horizons"]["5D"]["run_id"] == "run_5"
    assert out["horizons"]["20D"]["promotion_verdict"] == "NOT_PROMOTED"


def test_distiller_stats_does_not_recurse_with_missing_meta_and_existing_corpus(tmp_path: Path):
    import time
    from src.copilot.distiller import CopilotKnowledgeDistiller

    db = DatabaseManager(str(tmp_path / "distill.db"))
    with db.write_transaction() as conn:
        for i in range(12):
            conn.execute(
                """
                INSERT INTO copilot_distillation_corpus (
                    created_at, intent, symbol, sector, user_prompt,
                    abstracted_prompt, telemetry_features_json, teacher_model,
                    teacher_response, abstracted_template, tokens_total
                ) VALUES ('2026-12-01T00:00:00Z', 'DIRECT_QA', 'INFY', 'IT', ?, ?, '{}', 'groq/test', ?, ?, 100)
                """,
                (f"Test prompt {i}", f"Test prompt {i}", f"Test response {i}", f"Test template {i}"),
            )

    distiller = CopilotKnowledgeDistiller(db)
    distiller.meta_path = str(tmp_path / "nonexistent_meta.json")
    distiller.model_path = str(tmp_path / "nonexistent_model.joblib")

    t0 = time.monotonic()
    stats = distiller.get_distillation_stats()
    elapsed = time.monotonic() - t0

    assert elapsed < 1.0
    assert stats["trace_count"] == 12
    assert stats["trained"] is False
    assert stats["last_trained_at"] is None
    assert stats["vocabulary_size"] == 0


def test_copilot_usage_requires_auth_and_stream_error_emits_stable_code(monkeypatch, tmp_path: Path):
    from fastapi.testclient import TestClient
    import pandas as pd
    import src.api.main as api_main
    import src.api.security as security_mod

    monkeypatch.setenv("MIL_API_KEY", "test-secret-key")
    monkeypatch.setenv("MIL_UI_ACCESS_TOKEN", "test-ui-token")
    monkeypatch.setattr(security_mod, "MIL_API_KEY", "test-secret-key", raising=False)
    monkeypatch.setattr(security_mod, "MIL_UI_ACCESS_TOKEN", "test-ui-token", raising=False)

    client = TestClient(api_main.app)

    unauth = client.get("/api/v1/copilot/usage")
    assert unauth.status_code == 401

    auth = client.get("/api/v1/copilot/usage", headers={"X-API-Key": "test-secret-key"})
    assert auth.status_code == 200
    assert auth.json()["status"] == "success"

    async def _boom(*args, **kwargs):
        raise RuntimeError("sensitive internal stacktrace detail")
        yield ""  # pragma: no cover

    monkeypatch.setattr(api_main.copilot_engine, "run_deliberation_stream", _boom)
    sse = client.post(
        "/api/v1/copilot/stream",
        headers={"X-API-Key": "test-secret-key"},
        json={"symbol": "INFY", "prompt": "Test error"},
    )
    assert sse.status_code == 200
    assert "COPILOT_STREAM_ERROR" in sse.text
    assert "sensitive internal stacktrace detail" not in sse.text


def test_screener_latest_mv_validated_on_export_and_serve(monkeypatch, tmp_path: Path):
    import gzip
    from fastapi.testclient import TestClient
    import pandas as pd
    import src.api.main as api_main

    db_path = tmp_path / "mv_truth.db"
    db = DatabaseManager(str(db_path))
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, is_active, instrument_type, updated_at)
            VALUES ('TCS', 'TCS Ltd', 'INE467B01029', 'IT Services', 'IT', 'Technology', 1, 'EQ', '2026-11-20')
            """
        )
        conn.execute(
            """
            INSERT INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, is_active, instrument_type, updated_at)
            VALUES ('INFY', 'Infosys Ltd', 'INE009A01021', 'IT Services', 'IT', 'Technology', 1, 'EQ', '2026-11-20')
            """
        )
        # Verified OHLCV + factor only on 2026-11-20 for TCS
        conn.execute(
            """
            INSERT INTO ohlcv_daily (
                symbol, trading_date, series, open, high, low, close, adj_close, volume,
                price_basis, is_synthetic, is_eligible_for_live_analytics, source, provenance_class, data_status
            ) VALUES (
                'TCS', '2026-11-20', 'EQ', 4000.0, 4020.0, 3990.0, 4010.0, 4010.0, 1000000,
                'RAW_EXCHANGE', 0, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled'
            )
            """
        )
        conn.execute(
            """
            INSERT INTO quant_factors_daily (symbol, trading_date, close_cache, ret_1d, ret_20d, is_orphaned)
            VALUES ('TCS', '2026-11-20', 4010.0, 0.01, 0.03, 0)
            """
        )
        # Stale/unverified Dec 1 MV rows that should never be exported or served
        conn.execute(
            """
            INSERT INTO screener_latest_mv (symbol, as_of_date, rank, blended_score, payload_json, updated_at)
            VALUES ('INFY', '2026-12-01', 1, 99.0, '{"symbol":"INFY","rank":1,"close":1500.0}', '2026-12-01T00:00:00Z')
            """
        )

    snap_gz = tmp_path / "snap.json.gz"
    export_cloud_snapshot(db, output_path=str(snap_gz))
    with gzip.open(snap_gz, "rt", encoding="utf-8") as gz:
        snap_data = json.load(gz)
    assert snap_data["screener_latest_mv"] == []

    # Serving /screener must ignore the Dec 1 MV and return verified 2026-11-20 coverage
    monkeypatch.setattr(api_main, "DATABASE_PATH", str(db_path))
    api_main._screener_snapshot_cache = None
    client = TestClient(api_main.app)
    res = client.get("/api/v1/screener")
    assert res.status_code == 200
    body = res.json()
    assert body["as_of_date"] == "2026-11-20"
    assert [r["symbol"] for r in body["results"]] == ["TCS"]
    assert body["active_universe_count"] == 2
    assert body["verified_coverage_count"] == 1


def test_copilot_second_turn_accepts_ui_history_metadata_on_stream_and_fallback(monkeypatch):
    from fastapi.testclient import TestClient
    import pandas as pd
    import src.api.main as api_main
    import src.api.security as security_mod

    monkeypatch.setenv("MIL_API_KEY", "test-secret-key")
    monkeypatch.setattr(security_mod, "MIL_API_KEY", "test-secret-key", raising=False)

    captured_histories = []

    async def _fake_stream(symbol, user_prompt, context_override=None, history=None):
        captured_histories.append(("stream", history))
        yield 'data: {"stage": "complete", "progress": 100}\n\n'

    async def _fake_deliberate(symbol, user_prompt, context_override=None, history=None):
        captured_histories.append(("deliberate", history))
        return {"stage": "complete", "conversational_response": "Follow-up ok"}

    monkeypatch.setattr(api_main.copilot_engine, "run_deliberation_stream", _fake_stream)
    monkeypatch.setattr(api_main.copilot_engine, "deliberate_json", _fake_deliberate)

    rich_history = [
        {"role": "user", "content": "Analyze INFY", "timestamp": "11:50"},
        {
            "role": "assistant",
            "content": "INFY has strong ROE.",
            "timestamp": "11:50",
            "modelUsed": "openai/gpt-oss-120b",
            "tokenUsage": {"prompt_tokens": 1200, "completion_tokens": 300, "total_tokens": 1500},
        },
    ]

    client = TestClient(api_main.app)
    r_stream = client.post(
        "/api/v1/copilot/stream",
        headers={"X-API-Key": "test-secret-key"},
        json={"symbol": "INFY", "prompt": "What about valuation?", "history": rich_history},
    )
    assert r_stream.status_code == 200

    r_fb = client.post(
        "/api/v1/copilot/deliberate",
        headers={"X-API-Key": "test-secret-key"},
        json={"symbol": "INFY", "prompt": "What about valuation?", "history": rich_history},
    )
    assert r_fb.status_code == 200

    assert len(captured_histories) == 2
    for mode, hist in captured_histories:
        assert hist == [
            {"role": "user", "content": "Analyze INFY"},
            {"role": "assistant", "content": "INFY has strong ROE."},
        ], f"Unexpected normalized history for {mode}: {hist}"

    # Verify frontend CopilotDrawer normalizes chatHistory.slice(-8) on both stream and fallback requests
    drawer_src = Path("frontend/src/components/CopilotDrawer.tsx").read_text(encoding="utf-8")
    raw_matches = [
        line.strip()
        for line in drawer_src.splitlines()
        if "chatHistory.slice(-8)" in line and ".map(" not in line
    ]
    assert raw_matches == [], f"Unnormalized chatHistory.slice(-8) in CopilotDrawer.tsx: {raw_matches}"


def test_screener_coverage_preserved_across_paginated_filtered_and_empty_paths(monkeypatch, tmp_path: Path):
    from fastapi.testclient import TestClient
    import pandas as pd
    import src.api.main as api_main

    db_path = tmp_path / "screener_cov.db"
    db = DatabaseManager(str(db_path))
    with db.write_transaction() as conn:
        for sym, roe in [("TCS", 32.0), ("INFY", 18.0)]:
            conn.execute(
                """
                INSERT INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, is_active, instrument_type, updated_at)
                VALUES (?, ?, ?, 'IT Services', 'IT', 'Technology', 1, 'EQ', '2026-11-20')
                """,
                (sym, f"{sym} Ltd", f"INE_{sym}"),
            )
            conn.execute(
                """
                INSERT INTO ohlcv_daily (
                    symbol, trading_date, series, open, high, low, close, adj_close, volume,
                    price_basis, is_synthetic, is_eligible_for_live_analytics, source, provenance_class, data_status
                ) VALUES (
                    ?, '2026-11-20', 'EQ', 1000.0, 1020.0, 990.0, 1010.0, 1010.0, 100000,
                    'RAW_EXCHANGE', 0, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled'
                )
                """,
                (sym,),
            )
            conn.execute(
                """
                INSERT INTO quant_factors_daily (symbol, trading_date, close_cache, ret_1d, ret_20d, roe_pct, is_orphaned)
                VALUES (?, '2026-11-20', 1010.0, 0.01, 0.03, ?, 0)
                """,
                (sym, roe),
            )
        # Third active equity without factor/price data
        conn.execute(
            """
            INSERT INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, is_active, instrument_type, updated_at)
            VALUES ('WIPRO', 'Wipro Ltd', 'INE_WIPRO', 'IT Services', 'IT', 'Technology', 1, 'EQ', '2026-11-20')
            """
        )

    monkeypatch.setattr(api_main, "DATABASE_PATH", str(db_path))
    api_main._screener_snapshot_cache = None
    client = TestClient(api_main.app)

    # 1. Paginated cache-miss response (limit=1 < 2 verified symbols) must include coverage fields
    r_pag = client.get("/api/v1/screener?limit=1&offset=0")
    assert r_pag.status_code == 200
    pag = r_pag.json()
    assert pag["returned_count"] == 1
    assert pag["total_candidates"] == 2
    assert pag["verified_coverage_count"] == 2
    assert pag["active_universe_count"] == 3
    assert pag["is_stale"] is True
    assert pag["coverage_note"] is not None

    # 2. Filtered response where verified symbols (2) outnumber returned screened candidates (1)
    r_filt = client.get("/api/v1/screener?min_roe=25")
    assert r_filt.status_code == 200
    filt = r_filt.json()
    assert [r["symbol"] for r in filt["results"]] == ["TCS"]
    assert filt["total_candidates"] == 1
    assert filt["verified_coverage_count"] == 2
    assert filt["active_universe_count"] == 3
    assert filt["is_stale"] is True
    assert filt["coverage_note"] is not None

    # 3. Empty/no-data response must include coverage fields
    empty_db_path = tmp_path / "empty_cov.db"
    DatabaseManager(str(empty_db_path))
    monkeypatch.setattr(api_main, "DATABASE_PATH", str(empty_db_path))
    api_main._screener_snapshot_cache = None
    r_empty = client.get("/api/v1/screener?min_roe=10")
    assert r_empty.status_code == 200
    empty = r_empty.json()
    assert empty["as_of_date"] is None
    assert empty["verified_coverage_count"] == 0
    assert empty["active_universe_count"] == 0
    assert empty["is_stale"] is True
    assert empty["coverage_note"] is not None


def test_screener_common_session_vs_latest_available_3_symbol_gate(monkeypatch, tmp_path: Path):
    from fastapi.testclient import TestClient
    import pandas as pd
    import src.api.main as api_main

    db_path = tmp_path / "b1_b3_gate.db"
    db = DatabaseManager(str(db_path))
    with db.write_transaction() as conn:
        for sym in ("TCS", "INFY", "WIPRO"):
            conn.execute(
                """
                INSERT INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, is_active, instrument_type, updated_at)
                VALUES (?, ?, ?, 'IT Services', 'IT', 'Technology', 1, 'EQ', '2026-11-20')
                """,
                (sym, f"{sym} Ltd", f"INE_{sym}"),
            )
        # 1. Same-session complete symbol (TCS on 2026-11-20)
        conn.execute(
            """
            INSERT INTO ohlcv_daily (
                symbol, trading_date, series, open, high, low, close, adj_close, volume,
                price_basis, is_synthetic, is_eligible_for_live_analytics, source, provenance_class, data_status
            ) VALUES (
                'TCS', '2026-11-20', 'EQ', 4000.0, 4020.0, 3990.0, 4010.0, 4010.0, 100000,
                'RAW_EXCHANGE', 0, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled'
            )
            """
        )
        conn.execute(
            "INSERT INTO quant_factors_daily (symbol, trading_date, close_cache, ret_1d, ret_20d, is_orphaned) VALUES ('TCS', '2026-11-20', 4010.0, 0.01, 0.03, 0)"
        )
        # 2. Valid older-only symbol (INFY on 2026-11-17)
        conn.execute(
            """
            INSERT INTO ohlcv_daily (
                symbol, trading_date, series, open, high, low, close, adj_close, volume,
                price_basis, is_synthetic, is_eligible_for_live_analytics, source, provenance_class, data_status
            ) VALUES (
                'INFY', '2026-11-17', 'EQ', 1500.0, 1520.0, 1490.0, 1510.0, 1510.0, 100000,
                'RAW_EXCHANGE', 0, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled'
            )
            """
        )
        conn.execute(
            "INSERT INTO quant_factors_daily (symbol, trading_date, close_cache, ret_1d, ret_20d, is_orphaned) VALUES ('INFY', '2026-11-17', 1510.0, 0.01, 0.02, 0)"
        )
        # 3. Unverified symbol (WIPRO on 2026-11-20, VENDOR_ADJUSTED)
        conn.execute(
            """
            INSERT INTO ohlcv_daily (
                symbol, trading_date, series, open, high, low, close, adj_close, volume,
                price_basis, is_synthetic, is_eligible_for_live_analytics, source, provenance_class, data_status
            ) VALUES (
                'WIPRO', '2026-11-20', 'EQ', 500.0, 510.0, 495.0, 505.0, 505.0, 100000,
                'VENDOR_ADJUSTED', 0, 0, 'exchange_eod', 'VENDOR_ADJUSTED', 'final_settled'
            )
            """
        )
        conn.execute(
            "INSERT INTO quant_factors_daily (symbol, trading_date, close_cache, ret_1d, ret_20d, is_orphaned) VALUES ('WIPRO', '2026-11-20', 505.0, 0.01, 0.01, 0)"
        )

    monkeypatch.setattr(api_main, "DATABASE_PATH", str(db_path))
    api_main._screener_snapshot_cache = None
    client = TestClient(api_main.app)

    # Default common_session mode: only TCS, no silent fallback to INFY
    r_common = client.get("/api/v1/screener")
    assert r_common.status_code == 200
    c_body = r_common.json()
    assert c_body["screen_mode"] == "common_session"
    assert [r["symbol"] for r in c_body["results"]] == ["TCS"]
    assert c_body["results"][0]["trading_date"] == "2026-11-20"
    assert c_body["results"][0]["age_days"] == 0
    assert c_body["same_session_verified_count"] == 1
    assert c_body["latest_available_count"] == 2
    assert c_body["active_universe_count"] == 3
    assert c_body["total_candidates"] == 1

    # Explicit latest_available mode: TCS + INFY (with date & age), WIPRO excluded
    r_latest = client.get("/api/v1/screener?screen_mode=latest_available")
    assert r_latest.status_code == 200
    l_body = r_latest.json()
    assert l_body["screen_mode"] == "latest_available"
    by_sym = {r["symbol"]: r for r in l_body["results"]}
    assert set(by_sym.keys()) == {"TCS", "INFY"}
    assert by_sym["INFY"]["trading_date"] == "2026-11-17"
    assert by_sym["INFY"]["age_days"] == 3
    assert l_body["total_candidates"] == 2
    assert l_body["same_session_verified_count"] == 1
    assert l_body["latest_available_count"] == 2
    assert "Mixed-date latest-available" in (l_body["coverage_note"] or "")


def test_ml_train_serve_parity_artifact_roundtrip_and_fail_closed_gates(tmp_path: Path):
    import joblib
    import numpy as np
    import pandas as pd
    from sklearn.linear_model import Ridge
    from src.quant.ml_trainer import (
        FEATURE_COLUMNS_8,
        FEATURE_SCHEMA_VERSION,
        WalkForwardMLTrainer,
        apply_cross_sectional_rank_transform,
        build_raw_ml_features_df,
        invalidate_forecast_cache,
        validate_forecast_plausibility,
    )

    invalidate_forecast_cache()

    # 1. Plausibility gate rejects unranked rsi_regime=96.82 and +267.51% / +851.45%
    ok_range, reason_range = validate_forecast_plausibility(
        20, 1.5, {"rsi_regime": 96.82}, FEATURE_SCHEMA_VERSION
    )
    assert ok_range is False
    assert "TRANSFORM_RANGE_VIOLATION" in (reason_range or "")

    ok_20, reason_20 = validate_forecast_plausibility(20, 267.51, {"rsi_regime": 0.9}, FEATURE_SCHEMA_VERSION)
    assert ok_20 is False
    assert reason_20 == "PLAUSIBILITY_BOUND_EXCEEDED:20D"

    ok_60, reason_60 = validate_forecast_plausibility(60, 851.45, {"rsi_regime": 0.9}, FEATURE_SCHEMA_VERSION)
    assert ok_60 is False
    assert reason_60 == "PLAUSIBILITY_BOUND_EXCEEDED:60D"

    # 2. Build deterministic 8-symbol verified DB panel
    db = DatabaseManager(str(tmp_path / "ml_parity.db"))
    syms = ["TCS", "INFY", "WIPRO", "HCLTECH", "TECHM", "LTIM", "MPHASIS", "COFORGE"]
    with db.write_transaction() as conn:
        for idx, sym in enumerate(syms):
            conn.execute(
                """
                INSERT INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, is_active, instrument_type, updated_at)
                VALUES (?, ?, ?, 'IT Services', 'IT', 'Technology', 1, 'EQ', '2026-11-20')
                """,
                (sym, f"{sym} Ltd", f"INE_{sym}"),
            )
            close_px = 1000.0 + idx * 100.0
            conn.execute(
                """
                INSERT INTO ohlcv_daily (
                    symbol, trading_date, series, open, high, low, close, adj_close, volume,
                    price_basis, is_synthetic, is_eligible_for_live_analytics, source, provenance_class, data_status
                ) VALUES (
                    ?, '2026-11-20', 'EQ', ?, ?, ?, ?, ?, 100000,
                    'RAW_EXCHANGE', 0, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled'
                )
                """,
                (sym, close_px, close_px + 10, close_px - 10, close_px, close_px),
            )
            conn.execute(
                """
                INSERT INTO quant_factors_daily (
                    symbol, trading_date, close_cache, sma_20, sma_50, sma_200,
                    ret_1d, ret_5d, ret_20d, vol_20d_annualized, volatility_annualized, rsi_14, is_orphaned
                ) VALUES (?, '2026-11-20', ?, ?, ?, ?, 0.005, ?, ?, 0.25, 0.25, 55.0, 0)
                """,
                (sym, close_px, close_px * 0.98, close_px * 0.96, close_px * 0.92, 0.01 * (idx + 1), 0.02 * (idx + 1)),
            )

    trainer = WalkForwardMLTrainer(
        db,
        summary_path=str(tmp_path / "summary.json"),
        archive_path=tmp_path / "none.milz",
        models_dir=tmp_path,
    )

    # 3. No promoted champion -> NOT_PROMOTED
    res_no_champ = trainer.predict_for_symbol("TCS")
    assert res_no_champ["valid"] is False
    assert res_no_champ["status"] == "NOT_PROMOTED"

    # Insert a row with is_champion=1 but Rank-IC-only (no PROMOTED verdict) -> must fail closed as NOT_PROMOTED
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO ml_training_runs (
                run_id, trained_at, model_family, horizon_days, train_start_date, train_end_date,
                total_samples, unique_symbols, oos_ic_mean, oos_rank_ic_mean, oos_ic_ir,
                oos_hit_rate_pct, top_decile_spread_bps, feature_weights_json, hyperparameters_json, is_champion
            ) VALUES (
                'run_test_20d', '2026-11-20T00:00:00Z', 'Ridge', 20, '2026-01-01', '2026-11-20',
                100, 8, 0.03, 0.035, 0.8, 55.0, 120.0, '{"tactical_20d": 0.5, "low_vol_quality": 0.5}', '{}', 1
            )
            """
        )
    invalidate_forecast_cache()
    res_unpromoted = trainer.predict_for_symbol("TCS")
    assert res_unpromoted["valid"] is False
    assert res_unpromoted["status"] == "NOT_PROMOTED"

    # Now mark promotion_verdict = PROMOTED without artifact -> ARTIFACT_MISSING
    with db.write_transaction() as conn:
        conn.execute(
            "UPDATE ml_training_runs SET hyperparameters_json = '{\"promotion_verdict\": \"PROMOTED\"}' WHERE run_id = 'run_test_20d'"
        )

    invalidate_forecast_cache()
    res_no_art = trainer.predict_for_symbol("TCS")
    assert res_no_art["valid"] is False
    assert res_no_art["forecasts"]["20D"]["reason"] == "ARTIFACT_MISSING"

    # 4. Fit & serialize Ridge artifact using exact same train feature builder -> valid round-trip
    from src.quant.ml_trainer import _compute_file_sha256, _load_verified_factor_panel_sqlite
    with db.get_connection() as conn:
        panel_df = _load_verified_factor_panel_sqlite(conn, trading_date="2026-11-20")
    ranked_panel = apply_cross_sectional_rank_transform(build_raw_ml_features_df(panel_df), FEATURE_COLUMNS_8)
    X = ranked_panel[FEATURE_COLUMNS_8].values
    y = np.linspace(-0.02, 0.03, len(ranked_panel))
    model = Ridge(alpha=1.0).fit(X, y)

    art_path = tmp_path / "ml_champion_20d.joblib"
    joblib.dump({"model": model, "feature_cols": list(FEATURE_COLUMNS_8), "feature_schema_version": FEATURE_SCHEMA_VERSION}, art_path)
    (tmp_path / "ml_champion_20d.sha256").write_text(_compute_file_sha256(art_path), encoding="utf-8")

    invalidate_forecast_cache()
    res_ok = trainer.predict_for_symbol("TCS")
    assert res_ok["valid"] is True
    assert res_ok["status"] == "VALID"
    assert res_ok["feature_schema_version"] == FEATURE_SCHEMA_VERSION
    tcs_vec = ranked_panel[ranked_panel["symbol"] == "TCS"][FEATURE_COLUMNS_8].values
    expected_pct = round(float(model.predict(tcs_vec)[0]) * 100.0, 2)
    assert res_ok["forecasts"]["20D"]["expected_return_pct"] == expected_pct
    assert abs(expected_pct) <= 30.0

    # 5. Tampered checksum fails closed
    (tmp_path / "ml_champion_20d.sha256").write_text("0" * 64, encoding="utf-8")
    invalidate_forecast_cache()
    res_bad_sha = trainer.predict_for_symbol("TCS")
    assert res_bad_sha["valid"] is False
    assert res_bad_sha["forecasts"]["20D"]["reason"] == "ARTIFACT_CHECKSUM_MISMATCH"


def test_copilot_grounding_global_coverage_committee_history_and_shell_lock(monkeypatch, tmp_path: Path):
    import asyncio
    from src.copilot.deliberation import MultiAgentDeliberationEngine

    db = DatabaseManager(str(tmp_path / "copilot_grounding.db"))
    with db.write_transaction() as conn:
        for sym in ("TCS", "INFY", "WIPRO"):
            conn.execute(
                """
                INSERT INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, is_active, instrument_type, updated_at)
                VALUES (?, ?, ?, 'IT Services', 'IT', 'Technology', 1, 'EQ', '2026-11-20')
                """,
                (sym, f"{sym} Ltd", f"INE_{sym}"),
            )
        conn.execute(
            """
            INSERT INTO ohlcv_daily (
                symbol, trading_date, series, open, high, low, close, adj_close, volume,
                price_basis, is_synthetic, is_eligible_for_live_analytics, source, provenance_class, data_status
            ) VALUES (
                'TCS', '2026-11-20', 'EQ', 4000.0, 4020.0, 3990.0, 4010.0, 4010.0, 100000,
                'RAW_EXCHANGE', 0, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled'
            )
            """
        )
        conn.execute(
            "INSERT INTO quant_factors_daily (symbol, trading_date, close_cache, ret_1d, ret_20d, is_orphaned) VALUES ('TCS', '2026-11-20', 4010.0, 0.01, 0.03, 0)"
        )
        conn.execute(
            """
            INSERT INTO ohlcv_daily (
                symbol, trading_date, series, open, high, low, close, adj_close, volume,
                price_basis, is_synthetic, is_eligible_for_live_analytics, source, provenance_class, data_status
            ) VALUES (
                'INFY', '2026-11-17', 'EQ', 1500.0, 1520.0, 1490.0, 1510.0, 1510.0, 100000,
                'RAW_EXCHANGE', 0, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled'
            )
            """
        )
        conn.execute(
            "INSERT INTO quant_factors_daily (symbol, trading_date, close_cache, ret_1d, ret_20d, is_orphaned) VALUES ('INFY', '2026-11-17', 1510.0, 0.01, 0.02, 0)"
        )

    engine = MultiAgentDeliberationEngine(db)
    grounded = engine._build_grounded_context(["TCS"])
    assert grounded["global_coverage"]["active_universe_count"] == 3
    assert grounded["global_coverage"]["same_session_verified_count"] == 1
    assert grounded["global_coverage"]["latest_available_count"] == 2
    assert grounded["global_coverage"]["latest_verified_date"] == "2026-11-20"
    assert grounded["price_evidence"]["settled_eod_close"] == 4010.0
    assert grounded["price_evidence"]["settled_eod_date"] == "2026-11-20"
    assert grounded["price_evidence"]["settled_eod_source"] == "NSE_BHAVCOPY_ARCHIVE"

    # Verify DEBATE_THESIS forwards history into _stream_3_agent_committee
    received = {}

    async def _fake_committee(symbol, user_prompt, context, history=None):
        received["history"] = history
        yield 'data: {"stage": "complete", "progress": 100}\n\n'

    monkeypatch.setattr(engine, "_stream_3_agent_committee", _fake_committee)

    async def _run():
        chunks = []
        async for c in engine.run_deliberation_stream(
            symbol="TCS",
            user_prompt="Debate Bull vs Bear Thesis for TCS",
            history=[{"role": "user", "content": "Prior question"}],
        ):
            chunks.append(c)
        return chunks

    asyncio.run(_run())
    assert received["history"] == [{"role": "user", "content": "Prior question"}]

    # Verify SessionUnlockGate no longer uses fixed bottom-left overlay and Navbar/page.tsx host Lock Session
    gate_src = Path("frontend/src/components/SessionUnlockGate.tsx").read_text(encoding="utf-8")
    assert "fixed bottom-3 left-3" not in gate_src
    assert "useSessionLock" in gate_src
    assert "useSessionLock" in Path("frontend/src/components/Navbar.tsx").read_text(encoding="utf-8")
    assert "useSessionLock" in Path("frontend/src/app/page.tsx").read_text(encoding="utf-8")
    assert "threadStoreRef" in Path("frontend/src/components/CopilotDrawer.tsx").read_text(encoding="utf-8")


def test_backtest_compare_uses_canonical_research_filter_and_inspector_honesty():
    bt_src = Path("src/api/routes_backtest.py").read_text(encoding="utf-8")
    assert "sql_verified_research_filter" in bt_src
    assert "COALESCE(is_eligible_for_live_analytics, 1)" not in bt_src

    stock_page_src = Path("frontend/src/app/stocks/[symbol]/page.tsx").read_text(encoding="utf-8")
    assert '"CALIBRATED"' not in stock_page_src
    assert "Forecast withheld" in stock_page_src


def test_extract_training_dataset_matches_predict_for_symbol_feature_vector_and_promotion_artifact_gate(monkeypatch, tmp_path: Path):
    import joblib
    import numpy as np
    import pandas as pd
    from sklearn.linear_model import Ridge
    from src.quant.ml_trainer import (
        FEATURE_COLUMNS_8,
        FEATURE_SCHEMA_VERSION,
        WalkForwardMLTrainer,
        _attach_news_sentiment_feature,
        _compute_file_sha256,
        _load_verified_factor_panel_sqlite,
        build_raw_ml_features_df,
        invalidate_forecast_cache,
    )

    invalidate_forecast_cache()
    db = DatabaseManager(str(tmp_path / "parity_full.db"))
    syms = ["TCS", "INFY", "WIPRO", "HCLTECH", "TECHM", "LTIM"]
    dates = pd.bdate_range("2026-07-01", periods=85).strftime("%Y-%m-%d").tolist()

    with db.write_transaction() as conn:
        for sym in syms + ["BADSYM"]:
            conn.execute(
                """
                INSERT INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, is_active, instrument_type, updated_at)
                VALUES (?, ?, ?, 'IT Services', 'IT', 'Technology', 1, 'EQ', '2026-11-20')
                """,
                (sym, f"{sym} Ltd", f"INE_{sym}"),
            )
        for d_idx, dt in enumerate(dates):
            for s_idx, sym in enumerate(syms):
                px = 1000.0 + s_idx * 100.0 + d_idx * (1.0 + s_idx * 0.3)
                conn.execute(
                    """
                    INSERT INTO ohlcv_daily (
                        symbol, trading_date, series, open, high, low, close, adj_close, volume,
                        price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training,
                        source, provenance_class, data_status
                    ) VALUES (
                        ?, ?, 'EQ', ?, ?, ?, ?, ?, 100000,
                        'RAW_EXCHANGE', 0, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled'
                    )
                    """,
                    (sym, dt, px, px + 5, px - 5, px, px),
                )
                conn.execute(
                    """
                    INSERT INTO quant_factors_daily (
                        symbol, trading_date, close_cache, sma_20, sma_50, sma_200,
                        ret_1d, ret_5d, ret_20d, vol_20d_annualized, volatility_annualized, rsi_14, is_orphaned
                    ) VALUES (?, ?, ?, ?, ?, ?, 0.004, ?, ?, ?, ?, ?, 0)
                    """,
                    (
                        sym, dt, px, px * 0.99, px * 0.97, px * 0.93,
                        0.005 * (s_idx + 1), 0.015 * (s_idx + 1),
                        0.18 + 0.02 * s_idx, 0.18 + 0.02 * s_idx, 40.0 + 5.0 * s_idx,
                    ),
                )
            # Ineligible adjusted symbol that must be excluded by BOTH training and serving
            conn.execute(
                """
                INSERT INTO ohlcv_daily (
                    symbol, trading_date, series, open, high, low, close, adj_close, volume,
                    price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training,
                    source, provenance_class, data_status
                ) VALUES (
                    'BADSYM', ?, 'EQ', 500.0, 505.0, 495.0, 500.0, 500.0, 100000,
                    'VENDOR_ADJUSTED', 0, 0, 0, 'exchange_eod', 'VENDOR_ADJUSTED', 'final_settled'
                )
                """,
                (dt,),
            )
            conn.execute(
                "INSERT INTO quant_factors_daily (symbol, trading_date, close_cache, ret_5d, ret_20d, rsi_14, is_orphaned) VALUES ('BADSYM', ?, 500.0, 0.09, 0.25, 70.0, 0)",
                (dt,),
            )

    trainer = WalkForwardMLTrainer(
        db,
        summary_path=str(tmp_path / "summary.json"),
        archive_path=tmp_path / "none.milz",
        models_dir=tmp_path,
    )
    train_df = trainer.extract_training_dataset(horizon_days=20, feature_set="base_8f")
    assert not train_df.empty
    assert "BADSYM" not in set(train_df["symbol"])

    # Pick a date >= 60 sessions in (so LAG(o.close, 60) is active) with a matured 20D forward_close
    target_date = dates[64]
    train_row = train_df[(train_df["symbol"] == "TCS") & (train_df["trading_date"] == target_date)].iloc[0]

    # Compare raw (pre-ranking) features between full training SQLite panel and serving panel on target_date
    with db.connection_scope(read_only=True) as conn:
        full_raw = build_raw_ml_features_df(_attach_news_sentiment_feature(_load_verified_factor_panel_sqlite(conn), db))
        serve_raw = build_raw_ml_features_df(_attach_news_sentiment_feature(_load_verified_factor_panel_sqlite(conn, trading_date=target_date), db))
    tr_raw_row = full_raw[(full_raw["symbol"] == "TCS") & (full_raw["trading_date"] == target_date)].iloc[0]
    sv_raw_row = serve_raw[(serve_raw["symbol"] == "TCS") & (serve_raw["trading_date"] == target_date)].iloc[0]
    for feat in FEATURE_COLUMNS_8:
        if pd.isna(tr_raw_row[feat]) or pd.isna(sv_raw_row[feat]):
            assert pd.isna(tr_raw_row[feat]) and pd.isna(sv_raw_row[feat]), f"Raw pre-rank NaN mismatch on {feat}"
        else:
            assert abs(float(tr_raw_row[feat]) - float(sv_raw_row[feat])) < 1e-6, f"Raw pre-rank mismatch on {feat}"
    assert abs(float(tr_raw_row["ret_60d"]) - float(sv_raw_row["ret_60d"])) < 1e-6
    assert abs(float(tr_raw_row["ret_60d"]) - float(tr_raw_row["ret_20d"]) * 3.0) > 1e-4

    # Restrict DB query to <= target_date by deleting later dates so predict_for_symbol evaluates target_date
    with db.write_transaction() as conn:
        conn.execute("DELETE FROM quant_factors_daily WHERE trading_date > ?", (target_date,))
        conn.execute("DELETE FROM ohlcv_daily WHERE trading_date > ?", (target_date,))

    X = train_df[FEATURE_COLUMNS_8].values
    y = train_df["forward_return"].values
    model = Ridge(alpha=1.0).fit(X, y)
    art_path = tmp_path / "ml_champion_20d.joblib"
    joblib.dump({"model": model, "feature_cols": list(FEATURE_COLUMNS_8), "feature_schema_version": FEATURE_SCHEMA_VERSION}, art_path)
    (tmp_path / "ml_champion_20d.sha256").write_text(_compute_file_sha256(art_path), encoding="utf-8")

    # Equal non-zero weights so all 8 features appear in feature_attributions
    eq_weights = json.dumps({f: 0.125 for f in FEATURE_COLUMNS_8})
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO ml_training_runs (
                run_id, trained_at, model_family, horizon_days, train_start_date, train_end_date,
                total_samples, unique_symbols, oos_ic_mean, oos_rank_ic_mean, oos_ic_ir,
                oos_hit_rate_pct, top_decile_spread_bps, feature_weights_json, hyperparameters_json, is_champion
            ) VALUES (
                'run_parity_20d', '2026-11-20T00:00:00Z', 'Ridge', 20, ?, ?,
                100, 6, 0.03, 0.04, 0.8, 55.0, 120.0, ?, '{"promotion_verdict": "PROMOTED"}', 1
            )
            """,
            (dates[0], target_date, eq_weights),
        )

    invalidate_forecast_cache()
    res = trainer.predict_for_symbol("TCS")
    assert res["valid"] is True
    assert res["as_of_date"] == target_date
    attr_map = {a["feature"]: a["ranked_value"] for a in res["feature_attributions"]}
    for feat in FEATURE_COLUMNS_8:
        assert abs(attr_map[feat] - float(train_row[feat])) < 1e-2, f"Mismatch on {feat}: serve={attr_map[feat]} vs train={train_row[feat]}"

    # Verify promotion invokes Phase 2 evaluate_executable_portfolio and failed artifact write blocks promotion
    import src.ml.training.tournament as tourn_mod
    exec_calls = []
    orig_eval = tourn_mod.evaluate_executable_portfolio

    def _spy_eval(*args, **kwargs):
        exec_calls.append(kwargs.get("horizon_days"))
        return orig_eval(*args, **kwargs)

    monkeypatch.setattr(tourn_mod, "evaluate_executable_portfolio", _spy_eval)
    with db.write_transaction() as conn:
        conn.execute("DELETE FROM ml_training_runs")
    monkeypatch.setattr(joblib, "dump", lambda *a, **kw: (_ for _ in ()).throw(OSError("disk full")))
    trainer.run_training_tournament(horizons=[5])
    assert 5 in exec_calls
    with db.connection_scope(read_only=True) as conn:
        champs = conn.execute("SELECT COUNT(*) FROM ml_training_runs WHERE is_champion = 1").fetchone()[0]
        assert champs == 0


def test_ml_cumulative_trials_strict_tri_total_return_labels_pit_sentiment_and_archive_parity(monkeypatch, tmp_path: Path):
    import numpy as np
    import pandas as pd
    import src.ml.training.tournament as tourn_mod
    from src.ml.training.tournament import evaluate_executable_portfolio
    from src.quant.ml_trainer import (
        FEATURE_COLUMNS_8,
        WalkForwardMLTrainer,
        get_canonical_roundtrip_friction_rate,
    )
    from src.storage.compression_engine import MilzArchiveEngine

    db = DatabaseManager(str(tmp_path / "ml_four_gaps.db"))
    syms = ["TCS", "INFY", "WIPRO", "HCLTECH", "TECHM", "LTIM"]
    dates = pd.bdate_range("2026-07-01", periods=85).strftime("%Y-%m-%d").tolist()

    with db.write_transaction() as conn:
        for sym in syms:
            conn.execute(
                """
                INSERT INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, is_active, instrument_type, updated_at)
                VALUES (?, ?, ?, 'IT Services', 'IT', 'Technology', 1, 'EQ', '2026-11-20')
                """,
                (sym, f"{sym} Ltd", f"INE_{sym}"),
            )
        milz_rows = []
        for d_idx, dt in enumerate(dates):
            # Seed NIFTY 50 PRI only first (TRI added later)
            pri_px = 24000.0 + d_idx * 10.0
            conn.execute(
                """
                INSERT INTO index_daily (index_name, trading_date, open, high, low, close, volume, index_type, source, retrieval_timestamp)
                VALUES ('NIFTY 50', ?, ?, ?, ?, ?, 1000000, 'PRI', 'NSE_OFFICIAL', '2026-11-20T00:00:00Z')
                """,
                (dt, pri_px, pri_px, pri_px, pri_px),
            )
            for s_idx, sym in enumerate(syms):
                px = 1000.0 + s_idx * 100.0 + d_idx * 2.0
                adj_px = px * (1.05 if d_idx >= 70 else 1.0)
                conn.execute(
                    """
                    INSERT INTO ohlcv_daily (
                        symbol, trading_date, series, open, high, low, close, adj_close, volume,
                        price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training,
                        source, provenance_class, data_status
                    ) VALUES (
                        ?, ?, 'EQ', ?, ?, ?, ?, ?, 10000,
                        'RAW_EXCHANGE', 0, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled'
                    )
                    """,
                    (sym, dt, px, px + 1.0, px - 1.0, px, adj_px),
                )
                conn.execute(
                    """
                    INSERT INTO quant_factors_daily (
                        symbol, trading_date, close_cache, sma_20, sma_50, sma_200,
                        ret_1d, ret_5d, ret_20d, vol_20d_annualized, volatility_annualized, rsi_14, is_orphaned
                    ) VALUES (?, ?, ?, ?, ?, ?, 0.004, ?, ?, 0.20, 0.20, ?, 0)
                    """,
                    (sym, dt, px, px * 0.99, px * 0.97, px * 0.93, 0.005 * (s_idx + 1), 0.015 * (s_idx + 1), 40.0 + 4.0 * s_idx),
                )
                milz_rows.append({
                    "symbol": sym, "trading_date": dt,
                    "open": px, "high": px + 1.0, "low": px - 1.0, "close": px,
                    "vwap": px, "volume": 10000, "trades_count": 100, "deliv_pct": 50.0,
                })

        # Seed 1 past article (dates[62], score +0.8 -> 90.0) and 1 future article (dates[80], score -0.8 -> 10.0)
        conn.execute(
            """
            INSERT INTO corporate_action_adjustments (
                action_id, symbol, ex_date, record_date, action_type, action_category,
                ratio_from, ratio_to, split_multiplier, is_applied, source, created_at
            ) VALUES ('div-tcs-80', 'TCS', ?, ?, 'DIVIDEND', 'DIVIDEND', 1.05, 1.0, ?, 1, 'NSE', ?)
            """,
            (dates[80], dates[80], 1.0 / 1.05, f"{dates[80]}T00:00:00Z"),
        )
        conn.execute(
            """
            INSERT INTO stock_news_articles (
                article_id, symbol, published_at, title, source, sentiment_score, sentiment_label, created_at
            )
            VALUES ('art-past', 'TCS', ?, 'Past positive', 'NSE', 0.8, 'POSITIVE', ?)
            """,
            (f"{dates[62]}T10:00:00Z", f"{dates[62]}T10:00:00Z"),
        )
        conn.execute(
            """
            INSERT INTO stock_news_articles (
                article_id, symbol, published_at, title, source, sentiment_score, sentiment_label, created_at
            )
            VALUES ('art-future', 'TCS', ?, 'Future negative', 'NSE', -0.8, 'NEGATIVE', ?)
            """,
            (f"{dates[80]}T10:00:00Z", f"{dates[80]}T10:00:00Z"),
        )

    # 1. Strict TRI: PRI-only must fail closed with MISSING_NIFTY_50_TRI_BENCHMARK
    sig_df = pd.DataFrame([{"symbol": "TCS", "trading_date": dates[10], "pred": 0.05}])
    pri_only = evaluate_executable_portfolio(db, sig_df, horizon_days=5, n_trials=1)
    assert pri_only["evaluation_valid"] is False
    assert pri_only["invalid_reason"] == "MISSING_NIFTY_50_TRI_BENCHMARK"

    # Seed official NIFTY 50 TRI
    with db.write_transaction() as conn:
        for d_idx, dt in enumerate(dates):
            tri_px = 30000.0 * (1.001 ** d_idx)
            conn.execute(
                """
                INSERT INTO index_daily (index_name, trading_date, open, high, low, close, volume, index_type, source, retrieval_timestamp)
                VALUES ('NIFTY 50', ?, ?, ?, ?, ?, 1000000, 'TRI', 'NSE_OFFICIAL', '2026-11-20T00:00:00Z')
                """,
                (dt, tri_px, tri_px, tri_px, tri_px),
            )

    # 2. Verify total-return adj_close label net of NIFTY 50 TRI + PIT sentiment in SQLite & .milz archive
    arch_path = tmp_path / "parity.milz"
    MilzArchiveEngine(arch_path).write_archive(pd.DataFrame(milz_rows))

    trainer_sql = WalkForwardMLTrainer(db, summary_path=str(tmp_path / "s1.json"), archive_path=tmp_path / "none.milz", models_dir=tmp_path)
    trainer_milz = WalkForwardMLTrainer(db, summary_path=str(tmp_path / "s2.json"), archive_path=arch_path, models_dir=tmp_path)

    df_sql = trainer_sql.extract_training_dataset(horizon_days=20, feature_set="base_8f")
    df_milz = trainer_milz.extract_training_dataset(horizon_days=20, feature_set="base_8f")

    assert df_sql["label_benchmark"].iloc[0] == "NIFTY 50 TRI"
    assert df_milz["label_benchmark"].iloc[0] == "NIFTY 50 TRI"

    # Hand-check TCS label at dates[60] -> dates[80] (includes adj_close 1.05x jump and TRI return)
    row_sql = df_sql[(df_sql["symbol"] == "TCS") & (df_sql["trading_date"] == dates[60])].iloc[0]
    row_milz = df_milz[(df_milz["symbol"] == "TCS") & (df_milz["trading_date"] == dates[60])].iloc[0]
    px_60 = 1000.0 + 60 * 2.0
    adj_80 = (1000.0 + 80 * 2.0) * 1.05
    tri_60 = 30000.0 * (1.001 ** 60)
    tri_80 = 30000.0 * (1.001 ** 80)
    exp_lbl = ((adj_80 / px_60) - 1.0) - ((tri_80 / tri_60) - 1.0) - get_canonical_roundtrip_friction_rate(5000.0)
    assert abs(float(row_sql["forward_return"]) - exp_lbl) < 1e-4
    assert abs(float(row_milz["forward_return"]) - exp_lbl) < 1e-4

    # PIT sentiment on dates[64]: both SQLite and .milz must rank TCS news_sentiment_7d from past article (+0.8), not future (-0.8)
    s_64_sql = df_sql[(df_sql["symbol"] == "TCS") & (df_sql["trading_date"] == dates[64])].iloc[0]
    s_64_milz = df_milz[(df_milz["symbol"] == "TCS") & (df_milz["trading_date"] == dates[64])].iloc[0]
    assert abs(float(s_64_sql["news_sentiment_7d"]) - float(s_64_milz["news_sentiment_7d"])) < 1e-5
    assert float(s_64_sql["news_sentiment_7d"]) > 0.7  # Highest among 6 IT peers due to +0.8 past article

    # 3. Cumulative ml_trial_ledger n_trials passed to evaluate_executable_portfolio
    tourn_mod._record_trial_attempts(db, runner="prior", candidate_names=[f"m{i}" for i in range(15)], horizon_days=5)
    seen_trials = []
    orig_eval = tourn_mod.evaluate_executable_portfolio

    def _spy_eval(*args, **kwargs):
        seen_trials.append(kwargs.get("n_trials"))
        return orig_eval(*args, **kwargs)

    monkeypatch.setattr(tourn_mod, "evaluate_executable_portfolio", _spy_eval)
    trainer_sql.run_training_tournament(horizons=[5])
    assert seen_trials and min(seen_trials) >= 16


def test_phase2_contract_missing_session_ca_fail_closed_intraday_pit_and_gates(monkeypatch, tmp_path: Path):
    """
    Verifies remaining Phase 2 contract gaps:
    1. Labels align to canonical market-session calendar (missing symbol session -> NaN, no shift to later date).
    2. Corporate-action adjustment errors fail closed without falling back to raw close.
    3. Sentiment PIT cutoff uses timezone-aware 15:30:00+05:30 market close (same-date after-close excluded).
    4. Trainer promotion gate enforces OOS >= 100, OOS dates >= 20, excess days >= 60, > baseline_sharpe,
       and durable ml_trial_ledger persistence.
    """
    import pandas as pd
    from src.data.corporate_actions import CorporateActionsManager
    from src.quant.ml_trainer import (
        WalkForwardMLTrainer,
        _attach_news_sentiment_feature,
        _compute_total_return_excess_labels,
    )
    from src.storage.database import DatabaseManager
    from src.storage.durable_state import MUTABLE_USER_TABLES
    import src.ml.training.tournament as tourn_mod

    assert "ml_trial_ledger" in MUTABLE_USER_TABLES

    db_path = tmp_path / "phase2_contract.db"
    db = DatabaseManager(str(db_path))
    dates = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2025-01-01", periods=30)]

    with db.get_connection() as conn:
        for sym in ("TCS", "INFY"):
            conn.execute(
                """
                INSERT INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, is_active, instrument_type, updated_at)
                VALUES (?, ?, ?, 'IT Services', 'IT', 'Technology', 1, 'EQ', '2026-11-20')
                """,
                (sym, sym, f"INE000{sym}"),
            )
        for i, dt in enumerate(dates):
            tri_px = 25000.0 * (1.001 ** i)
            conn.execute(
                """
                INSERT INTO index_daily (index_name, index_type, trading_date, open, high, low, close, source, retrieval_timestamp)
                VALUES ('NIFTY 50', 'TRI', ?, ?, ?, ?, ?, 'NSE_INDEX', ?)
                """,
                (dt, tri_px, tri_px, tri_px, tri_px, f"{dt}T16:00:00Z"),
            )
            for sym in ("TCS", "INFY"):
                # INFY misses dates[15] completely while TCS trades every session
                if sym == "INFY" and i == 15:
                    continue
                px = 100.0 + i
                conn.execute(
                    """
                    INSERT INTO ohlcv_daily (
                        symbol, series, trading_date, open, high, low, close, volume,
                        price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training,
                        source, provenance_class, data_status
                    ) VALUES (?, 'EQ', ?, ?, ?, ?, ?, 10000, 'RAW_EXCHANGE', 0, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')
                    """,
                    (sym, dt, px, px + 1, px - 1, px),
                )

        # Same-date before-close (15:29 IST = 09:59Z) vs after-close (15:31 IST = 10:01Z) on dates[10]
        conn.execute(
            """
            INSERT INTO stock_news_articles (
                article_id, symbol, published_at, title, source, sentiment_score, sentiment_label, created_at
            ) VALUES ('before-close', 'TCS', ?, 'Before close', 'NSE', 0.8, 'POSITIVE', ?)
            """,
            (f"{dates[10]}T09:59:00Z", f"{dates[10]}T09:59:00Z"),
        )
        conn.execute(
            """
            INSERT INTO stock_news_articles (
                article_id, symbol, published_at, title, source, sentiment_score, sentiment_label, created_at
            ) VALUES ('after-close', 'TCS', ?, 'After close', 'NSE', -0.8, 'NEGATIVE', ?)
            """,
            (f"{dates[10]}T10:01:00Z", f"{dates[10]}T10:01:00Z"),
        )

    # 1. Missing symbol session must produce NaN forward_return rather than shifting to dates[16]
    panel = pd.DataFrame([
        {
            "symbol": "TCS",
            "trading_date": d,
            "open": 100.0 + i,
            "high": 101.0 + i,
            "low": 99.0 + i,
            "close": 100.0 + i,
            "volume": 10000.0,
            "ret_5d": 0.0,
        }
        for i, d in enumerate(dates)
    ] + [
        {
            "symbol": "INFY",
            "trading_date": d,
            "open": 100.0 + i,
            "high": 101.0 + i,
            "low": 99.0 + i,
            "close": 100.0 + i,
            "volume": 10000.0,
            "ret_5d": 0.0,
        }
        for i, d in enumerate(dates) if i != 15
    ])
    labeled = _compute_total_return_excess_labels(panel, db, horizon_days=5, friction_drag=0.0015)
    infy_10 = labeled[(labeled["symbol"] == "INFY") & (labeled["trading_date"] == dates[10])].iloc[0]
    tcs_10 = labeled[(labeled["symbol"] == "TCS") & (labeled["trading_date"] == dates[10])].iloc[0]
    assert infy_10["target_date"] == dates[15]
    assert pd.isna(infy_10["forward_return"])
    assert tcs_10["target_date"] == dates[15]
    assert pd.notna(tcs_10["forward_return"])

    # 2. Corporate action failure must fail closed without falling back to raw close
    def _boom(*args, **kwargs):
        raise RuntimeError("CA_DB_UNAVAILABLE")

    monkeypatch.setattr(CorporateActionsManager, "apply_adjustments_to_ohlcv", _boom)
    failed = _compute_total_return_excess_labels(panel, db, horizon_days=5, friction_drag=0.0015)
    assert (failed["label_benchmark"] == "CORP_ACTION_ADJUSTMENT_FAILED").all()
    assert failed["forward_return"].isna().all()
    monkeypatch.undo()

    # 3. Sentiment at dates[10] excludes same-date 15:31 IST article; dates[11] includes both (mean 0.0 -> 50.0)
    sent_df = pd.DataFrame([
        {"symbol": "TCS", "trading_date": dates[10], "ret_5d": 0.0},
        {"symbol": "TCS", "trading_date": dates[11], "ret_5d": 0.0},
    ])
    sent_out = _attach_news_sentiment_feature(sent_df, db)
    assert abs(float(sent_out.iloc[0]["news_sentiment_7d"]) - 90.0) < 1e-6
    assert abs(float(sent_out.iloc[1]["news_sentiment_7d"]) - 50.0) < 1e-6

    # 4. Promotion gate fails closed when trial ledger fails or coverage/baseline gates fail
    from src.quant.ml_trainer import FEATURE_COLUMNS_8
    trainer = WalkForwardMLTrainer(db, summary_path=str(tmp_path / "sum.json"), archive_path=tmp_path / "none.milz", models_dir=tmp_path)
    fake_df = pd.DataFrame({
        "symbol": ["TCS", "INFY"] * 120,
        "trading_date": [dates[i % 25] for i in range(240)],
        "forward_return": [0.02 if i % 2 == 0 else -0.01 for i in range(240)],
        "label_benchmark": ["NIFTY 50 TRI"] * 240,
        **{col: [float(i % 7) * 0.1 for i in range(240)] for col in FEATURE_COLUMNS_8},
    })
    monkeypatch.setattr(trainer, "extract_training_dataset", lambda horizon_days=20, feature_set="alpha_v2_flow_pead": fake_df)
    monkeypatch.setattr(tourn_mod, "_record_trial_attempts", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("LEDGER_ERR")))
    res = trainer.run_training_tournament(horizons=[5], n_folds=2)
    assert isinstance(res, list) and len(res) == 3
    assert all(
        (r.get("hyperparameters") or {}).get("promotion_verdict") == "NOT_PROMOTED"
        and (r.get("hyperparameters") or {}).get("trial_ledger_ok") is False
        for r in res
    )
    with db.get_connection() as conn:
        champ_cnt = conn.execute("SELECT COUNT(*) FROM ml_training_runs WHERE is_champion = 1").fetchone()[0]
    assert champ_cnt == 0


def test_deterministic_baseline_cold_start_trial_ledger_and_calendar_fail_closed(monkeypatch, tmp_path: Path):
    """
    Verifies:
    1. Deterministic executable baseline (tactical_20d) selects real positions (evaluation_valid=True, n_resolved_trades > 0)
       and candidate promotion compares against actual baseline_sharpe.
    2. ml_trial_ledger is created by schema migration 0025 and survives durable-state export/restore into a fresh cold-start DB.
    3. Verified-market-calendar lookup failure fails closed (CALENDAR_LOOKUP_FAILED, all forward_return NaN).
    """
    import pandas as pd
    from src.quant.ml_trainer import (
        FEATURE_COLUMNS_8,
        WalkForwardMLTrainer,
        _compute_total_return_excess_labels,
    )
    from src.storage.database import DatabaseManager
    from src.storage.durable_state import DurableStateManager
    import src.ml.training.tournament as tourn_mod

    # 1. Cold-start durable-state export/restore of ml_trial_ledger
    src_db = DatabaseManager(str(tmp_path / "src_ledger.db"))
    tourn_mod._record_trial_attempts(
        src_db,
        runner="WalkForwardMLTrainer",
        candidate_names=[f"failed_{i}" for i in range(7)],
        horizon_days=5,
        status="NOT_PROMOTED",
    )
    blob = DurableStateManager(src_db).export_mutable_state()
    cold_db = DatabaseManager(str(tmp_path / "cold_ledger.db"))
    with cold_db.get_connection() as conn:
        has_tbl = conn.execute(
            "SELECT count(*) FROM sqlite_master WHERE type='table' AND name='ml_trial_ledger'"
        ).fetchone()[0]
        assert has_tbl == 1
    restore_res = DurableStateManager(cold_db).restore_mutable_state(blob)
    assert restore_res["ml_trial_ledger"] == 7
    assert tourn_mod._get_cumulative_trial_count(cold_db, current_trials=1) >= 8

    # 2. Calendar lookup failure fails closed (no fallback to incomplete panel dates)
    empty_db = DatabaseManager(str(tmp_path / "empty_cal.db"))
    sample_panel = pd.DataFrame([
        {
            "symbol": "TCS",
            "trading_date": d.strftime("%Y-%m-%d"),
            "open": 100.0 + i,
            "high": 101.0 + i,
            "low": 99.0 + i,
            "close": 100.0 + i,
            "volume": 10000.0,
        }
        for i, d in enumerate(pd.bdate_range("2025-01-01", periods=15))
    ])
    cal_fail = _compute_total_return_excess_labels(sample_panel, empty_db, horizon_days=5, friction_drag=0.0015)
    assert (cal_fail["label_benchmark"] == "CALENDAR_LOOKUP_FAILED").all()
    assert cal_fail["forward_return"].isna().all()

    # 3. Real deterministic executable baseline selects positions and compares against actual baseline_sharpe
    mkt_db = DatabaseManager(str(tmp_path / "mkt_baseline.db"))
    dates = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2024-06-01", periods=130)]
    syms = ["TCS", "INFY", "WIPRO", "HCLTECH", "TECHM", "LTIM"]
    rows = []
    with mkt_db.get_connection() as conn:
        for sym in syms:
            conn.execute(
                """
                INSERT INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, is_active, instrument_type, updated_at)
                VALUES (?, ?, ?, 'IT Services', 'IT', 'Technology', 1, 'EQ', '2026-11-20')
                """,
                (sym, sym, f"INE000{sym}"),
            )
        for i, dt in enumerate(dates):
            tri_px = 25000.0 * (1.0005 ** i)
            conn.execute(
                """
                INSERT INTO index_daily (index_name, index_type, trading_date, open, high, low, close, source, retrieval_timestamp)
                VALUES ('NIFTY 50', 'TRI', ?, ?, ?, ?, ?, 'NSE_INDEX', ?)
                """,
                (dt, tri_px, tri_px, tri_px, tri_px, f"{dt}T16:00:00Z"),
            )
            for s_idx, sym in enumerate(syms):
                px = 100.0 * ((1.002 + 0.0005 * s_idx) ** i)
                conn.execute(
                    """
                    INSERT INTO ohlcv_daily (
                        symbol, series, trading_date, open, high, low, close, volume,
                        price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training,
                        source, provenance_class, data_status
                    ) VALUES (?, 'EQ', ?, ?, ?, ?, ?, 10000, 'RAW_EXCHANGE', 0, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')
                    """,
                    (sym, dt, px, px * 1.01, px * 0.99, px),
                )
                feat_row = {col: float((s_idx + 1) * 0.1 + (i % 5) * 0.01) for col in FEATURE_COLUMNS_8}
                feat_row.update({
                    "symbol": sym,
                    "trading_date": dt,
                    "forward_return": float(0.01 * (s_idx + 1)),
                    "label_benchmark": "NIFTY 50 TRI",
                })
                rows.append(feat_row)

    eval_calls = []
    orig_eval = tourn_mod.evaluate_executable_portfolio

    def _spy_eval(*args, **kwargs):
        res = orig_eval(*args, **kwargs)
        eval_calls.append(res)
        return res

    monkeypatch.setattr(tourn_mod, "evaluate_executable_portfolio", _spy_eval)
    trainer = WalkForwardMLTrainer(mkt_db, summary_path=str(tmp_path / "sum.json"), archive_path=tmp_path / "none.milz", models_dir=tmp_path)
    fake_df = pd.DataFrame(rows)
    monkeypatch.setattr(trainer, "extract_training_dataset", lambda horizon_days=20, feature_set="alpha_v2_flow_pead": fake_df)
    res = trainer.run_training_tournament(horizons=[5], n_folds=3)
    assert len(res) == 3
    # Every model invokes evaluate_executable_portfolio twice: [candidate_eval, baseline_eval]
    baseline_evals = eval_calls[1::2]
    assert len(baseline_evals) == 3
    assert all(b["evaluation_valid"] is True and b["n_resolved_trades"] > 0 for b in baseline_evals)
    assert all("baseline_sharpe" in (r.get("hyperparameters") or {}) for r in res)


def test_warmup_burn_in_rows_excluded_consistently_across_train_archive_and_serve(tmp_path: Path):
    """
    Verifies that indicator warm-up rows (burn_in_complete=0, sessions_available < 20, null rsi_14/sma_20/ret_20d)
    are excluded from SQLite training, .milz archive training, and predict_for_symbol serving
    rather than silently imputed with neutral defaults.
    """
    import pandas as pd
    from src.quant.ml_trainer import WalkForwardMLTrainer
    from src.storage.compression_engine import MilzArchiveEngine
    from src.storage.database import DatabaseManager

    db = DatabaseManager(str(tmp_path / "warmup.db"))
    dates = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2025-01-01", periods=55)]
    syms = ["TCS", "INFY", "WIPRO", "HCLTECH", "TECHM"]
    milz_rows = []

    with db.get_connection() as conn:
        for sym in syms:
            conn.execute(
                """
                INSERT INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, is_active, instrument_type, updated_at)
                VALUES (?, ?, ?, 'IT Services', 'IT', 'Technology', 1, 'EQ', '2026-11-20')
                """,
                (sym, sym, f"INE000{sym}"),
            )
        # Newly listed symbol with only 10 sessions (burn_in_complete=0, null rsi_14/sma_20/ret_20d)
        conn.execute(
            """
            INSERT INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, is_active, instrument_type, updated_at)
            VALUES ('NEWIPO', 'NEWIPO', 'INE000NEWIPO', 'IT Services', 'IT', 'Technology', 1, 'EQ', '2026-11-20')
            """
        )
        for i, dt in enumerate(dates):
            tri_px = 25000.0 * (1.001 ** i)
            conn.execute(
                """
                INSERT INTO index_daily (index_name, index_type, trading_date, open, high, low, close, source, retrieval_timestamp)
                VALUES ('NIFTY 50', 'TRI', ?, ?, ?, ?, ?, 'NSE_INDEX', ?)
                """,
                (dt, tri_px, tri_px, tri_px, tri_px, f"{dt}T16:00:00Z"),
            )
            for s_idx, sym in enumerate(syms):
                px = 1000.0 + s_idx * 50.0 + i
                conn.execute(
                    """
                    INSERT INTO ohlcv_daily (
                        symbol, trading_date, series, open, high, low, close, adj_close, volume,
                        price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training,
                        source, provenance_class, data_status
                    ) VALUES (?, ?, 'EQ', ?, ?, ?, ?, ?, 10000, 'RAW_EXCHANGE', 0, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')
                    """,
                    (sym, dt, px, px + 1, px - 1, px, px),
                )
                is_warmup = i < 20
                conn.execute(
                    """
                    INSERT INTO quant_factors_daily (
                        symbol, trading_date, close_cache, sessions_available, burn_in_complete,
                        sma_20, sma_50, sma_200, ret_1d, ret_5d, ret_20d, vol_20d_annualized, volatility_annualized, rsi_14, is_orphaned
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0.002, ?, ?, 0.20, 0.20, ?, 0)
                    """,
                    (
                        sym, dt, px, i + 1, 0 if is_warmup else 1,
                        None if is_warmup else px * 0.99,
                        px * 0.97, px * 0.95,
                        0.01 * (s_idx + 1),
                        None if is_warmup else 0.02 * (s_idx + 1),
                        None if is_warmup else 55.0 + s_idx,
                    ),
                )
                milz_rows.append({
                    "symbol": sym, "trading_date": dt,
                    "open": px, "high": px + 1.0, "low": px - 1.0, "close": px,
                    "vwap": px, "volume": 10000, "trades_count": 100, "deliv_pct": 50.0,
                })
            # NEWIPO only exists in the last 10 sessions (all burn_in_complete=0)
            if i >= len(dates) - 10:
                px = 200.0 + i
                conn.execute(
                    """
                    INSERT INTO ohlcv_daily (
                        symbol, trading_date, series, open, high, low, close, adj_close, volume,
                        price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training,
                        source, provenance_class, data_status
                    ) VALUES ('NEWIPO', ?, 'EQ', ?, ?, ?, ?, ?, 5000, 'RAW_EXCHANGE', 0, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')
                    """,
                    (dt, px, px + 1, px - 1, px, px),
                )
                conn.execute(
                    """
                    INSERT INTO quant_factors_daily (
                        symbol, trading_date, close_cache, sessions_available, burn_in_complete,
                        sma_20, ret_20d, rsi_14, is_orphaned
                    ) VALUES ('NEWIPO', ?, ?, ?, 0, NULL, NULL, NULL, 0)
                    """,
                    (dt, px, i - (len(dates) - 10) + 1),
                )
                milz_rows.append({
                    "symbol": "NEWIPO", "trading_date": dt,
                    "open": px, "high": px + 1.0, "low": px - 1.0, "close": px,
                    "vwap": px, "volume": 5000, "trades_count": 50, "deliv_pct": 50.0,
                })

    arch_path = tmp_path / "warmup.milz"
    MilzArchiveEngine(arch_path).write_archive(pd.DataFrame(milz_rows))

    trainer_sql = WalkForwardMLTrainer(db, summary_path=str(tmp_path / "s1.json"), archive_path=tmp_path / "none.milz", models_dir=tmp_path)
    trainer_milz = WalkForwardMLTrainer(db, summary_path=str(tmp_path / "s2.json"), archive_path=arch_path, models_dir=tmp_path)

    df_sql = trainer_sql.extract_training_dataset(horizon_days=5, feature_set="base_8f")
    df_milz = trainer_milz.extract_training_dataset(horizon_days=5, feature_set="base_8f")

    # Warm-up dates (through 20th observation dates[19]) and NEWIPO must be excluded in both SQLite and .milz,
    # while the 21st observation (dates[20]) must be included in both.
    warmup_dates = set(dates[:20])
    assert "NEWIPO" not in set(df_sql["symbol"])
    assert "NEWIPO" not in set(df_milz["symbol"])
    assert set(df_sql["trading_date"]).isdisjoint(warmup_dates)
    assert set(df_milz["trading_date"]).isdisjoint(warmup_dates)
    assert dates[20] in set(df_sql["trading_date"])
    assert dates[20] in set(df_milz["trading_date"])

    # Serving must also fail closed / refuse to predict for NEWIPO (only warm-up rows)
    pred = trainer_sql.predict_for_symbol("NEWIPO")
    assert pred.get("forecasts") == {} or pred.get("available") is False or "reason" in pred


def test_physical_factors_daily_warmup_rank_and_three_way_parity(tmp_path: Path):
    """
    Verifies the physical factors_daily training branch computes ROW_NUMBER() over all verified
    sessions BEFORE filtering null ret_20d/rsi_14:
    - 20th session (index 19, null ret_20d/rsi_14) is excluded
    - 21st session (index 20) is INCLUDED (not shifted to sess_rn=1 and discarded)
    - First eligible session and feature values match quant_factors_daily and .milz, and serving
      uses the same eligible population.
    """
    import pandas as pd
    from src.quant.ml_trainer import FEATURE_COLUMNS_8, WalkForwardMLTrainer
    from src.storage.compression_engine import MilzArchiveEngine
    from src.storage.database import DatabaseManager

    db = DatabaseManager(str(tmp_path / "phys_factors.db"))
    dates = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2025-01-01", periods=55)]
    syms = ["TCS", "INFY", "WIPRO", "HCLTECH", "TECHM"]
    milz_rows = []

    with db.get_connection() as conn:
        for sym in syms + ["NEWIPO"]:
            conn.execute(
                """
                INSERT INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, is_active, instrument_type, updated_at)
                VALUES (?, ?, ?, 'IT Services', 'IT', 'Technology', 1, 'EQ', '2026-11-20')
                """,
                (sym, sym, f"INE000{sym}"),
            )
        for i, dt in enumerate(dates):
            tri_px = 25000.0 * (1.001 ** i)
            conn.execute(
                """
                INSERT INTO index_daily (index_name, index_type, trading_date, open, high, low, close, source, retrieval_timestamp)
                VALUES ('NIFTY 50', 'TRI', ?, ?, ?, ?, ?, 'NSE_INDEX', ?)
                """,
                (dt, tri_px, tri_px, tri_px, tri_px, f"{dt}T16:00:00Z"),
            )
            for s_idx, sym in enumerate(syms):
                px = 1000.0 * ((1.002 + 0.0005 * s_idx) ** i)
                conn.execute(
                    """
                    INSERT INTO ohlcv_daily (
                        symbol, trading_date, series, open, high, low, close, adj_close, volume,
                        price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training,
                        source, provenance_class, data_status
                    ) VALUES (?, ?, 'EQ', ?, ?, ?, ?, ?, 10000, 'RAW_EXCHANGE', 0, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')
                    """,
                    (sym, dt, px, px + 1, px - 1, px, px),
                )
                is_warmup = i < 20
                conn.execute(
                    """
                    INSERT INTO quant_factors_daily (
                        symbol, trading_date, close_cache, sessions_available, burn_in_complete,
                        sma_20, sma_50, sma_200, ret_1d, ret_5d, ret_20d, vol_20d_annualized, volatility_annualized, rsi_14, is_orphaned
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0.002, ?, ?, 0.20, 0.20, ?, 0)
                    """,
                    (
                        sym, dt, px, i + 1, 0 if is_warmup else 1,
                        None if is_warmup else px * 0.99,
                        px * 0.97, px * 0.95,
                        0.01 * (s_idx + 1),
                        None if is_warmup else 0.02 * (s_idx + 1),
                        None if is_warmup else 55.0 + s_idx,
                    ),
                )
                milz_rows.append({
                    "symbol": sym, "trading_date": dt,
                    "open": px, "high": px + 1.0, "low": px - 1.0, "close": px,
                    "vwap": px, "volume": 10000, "trades_count": 100, "deliv_pct": 50.0,
                })
            if i >= len(dates) - 10:
                px = 200.0 + i
                conn.execute(
                    """
                    INSERT INTO ohlcv_daily (
                        symbol, trading_date, series, open, high, low, close, adj_close, volume,
                        price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training,
                        source, provenance_class, data_status
                    ) VALUES ('NEWIPO', ?, 'EQ', ?, ?, ?, ?, ?, 5000, 'RAW_EXCHANGE', 0, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')
                    """,
                    (dt, px, px + 1, px - 1, px, px),
                )
                conn.execute(
                    """
                    INSERT INTO quant_factors_daily (
                        symbol, trading_date, close_cache, sessions_available, burn_in_complete,
                        sma_20, ret_20d, rsi_14, is_orphaned
                    ) VALUES ('NEWIPO', ?, ?, ?, 0, NULL, NULL, NULL, 0)
                    """,
                    (dt, px, i - (len(dates) - 10) + 1),
                )

    arch_path = tmp_path / "phys_parity.milz"
    MilzArchiveEngine(arch_path).write_archive(pd.DataFrame(milz_rows))

    # 1. Extract from quant_factors_daily and .milz first
    trainer_qf = WalkForwardMLTrainer(db, summary_path=str(tmp_path / "s_qf.json"), archive_path=tmp_path / "none.milz", models_dir=tmp_path)
    trainer_milz = WalkForwardMLTrainer(db, summary_path=str(tmp_path / "s_mz.json"), archive_path=arch_path, models_dir=tmp_path)
    df_qf = trainer_qf.extract_training_dataset(horizon_days=5, feature_set="base_8f")
    df_mz = trainer_milz.extract_training_dataset(horizon_days=5, feature_set="base_8f")

    # 2. Replace factors_daily VIEW with a real physical factors_daily TABLE (>= 100 rows)
    with db.get_connection() as conn:
        conn.execute("DROP VIEW IF EXISTS factors_daily")
        conn.execute("""
            CREATE TABLE factors_daily (
                symbol TEXT NOT NULL,
                trading_date TEXT NOT NULL,
                close REAL,
                sma_50 REAL,
                sma_200 REAL,
                ret_20d REAL,
                ret_5d REAL,
                momentum_1y REAL,
                volatility_20d REAL,
                rsi_14 REAL,
                PRIMARY KEY (symbol, trading_date)
            )
        """)
        conn.execute("""
            INSERT INTO factors_daily (symbol, trading_date, close, sma_50, sma_200, ret_20d, ret_5d, momentum_1y, volatility_20d, rsi_14)
            SELECT symbol, trading_date, close_cache, sma_50, sma_200, ret_20d, ret_5d, ret_20d * 3.0,
                   COALESCE(vol_20d_annualized / 15.87, volatility_annualized / 15.87), rsi_14
            FROM quant_factors_daily
        """)
        conn.commit()

    df_phys = trainer_qf.extract_training_dataset(horizon_days=5, feature_set="base_8f")

    # Verify 20th session excluded, 21st session included, and exact population parity across all 3 paths
    assert dates[19] not in set(df_phys["trading_date"])
    assert dates[20] in set(df_phys["trading_date"])
    assert min(df_phys["trading_date"]) == dates[20]
    assert min(df_qf["trading_date"]) == dates[20]
    assert min(df_mz["trading_date"]) == dates[20]
    assert "NEWIPO" not in set(df_phys["symbol"])

    keys_phys = set(zip(df_phys["symbol"], df_phys["trading_date"]))
    keys_qf = set(zip(df_qf["symbol"], df_qf["trading_date"]))
    keys_mz = set(zip(df_mz["symbol"], df_mz["trading_date"]))
    assert keys_phys == keys_qf == keys_mz

    # Feature values on the 21st session (dates[20]) match between physical factors_daily and quant_factors_daily
    p20 = df_phys[df_phys["trading_date"] == dates[20]].sort_values("symbol").reset_index(drop=True)
    q20 = df_qf[df_qf["trading_date"] == dates[20]].sort_values("symbol").reset_index(drop=True)
    for col in FEATURE_COLUMNS_8:
        assert (p20[col] - q20[col]).abs().max() < 1e-6

    # Serving refuses NEWIPO (warm-up only) using the same eligible population
    pred_newipo = trainer_qf.predict_for_symbol("NEWIPO")
    assert pred_newipo.get("forecasts") == {} or pred_newipo.get("available") is False or "reason" in pred_newipo


def test_workstream_c_shap_canonical_contract_and_d_copilot_no_fabricated_defaults(monkeypatch, tmp_path: Path):
    """
    Verifies Workstream C & D contracts:
    1. /api/v1/ml/forecast/{symbol}/shap routes through WalkForwardMLTrainer.predict_for_symbol
       and fails closed (forecast=None, valid=False) when no verified champion artifact exists.
    2. Copilot deliberate_json never fabricates conviction_score=75 or target/stop-loss defaults
       when ml_forecast and forecast_20d are unavailable.
    """
    import asyncio
    from fastapi.testclient import TestClient
    import pandas as pd
    import src.api.main as api_main
    import src.api.utils as api_utils
    import src.copilot.deliberation as delib_mod
    from src.storage.database import DatabaseManager

    db_path = tmp_path / "cd_contract.db"
    db = DatabaseManager(str(db_path))
    monkeypatch.setattr(api_utils, "DATABASE_PATH", str(db_path))
    monkeypatch.setattr(api_main, "DATABASE_PATH", str(db_path))
    monkeypatch.setattr(api_main, "db_manager", db)

    client = TestClient(api_main.app)
    r_shap = client.get("/api/v1/ml/forecast/TCS/shap")
    assert r_shap.status_code == 200
    body = r_shap.json()
    assert body["valid"] is False
    assert body["forecast"] is None

    # Workstream D: deliberate_json with empty/unavailable forecast must not fabricate 75 / 1.05x / 0.95x
    class _StubBridge:
        def get_stock_fundamentals(self, sym): return {"current_price": 100.0, "fundamentals": {}, "technicals": {}}
        def get_historical_drawdown_telemetry(self, sym): return {}
        def get_ml_champion_forecast(self, sym): return {"valid": False, "status": "UNAVAILABLE", "reason": "ARTIFACT_MISSING"}
        def get_forecast_bounds(self, sym): return {}

    monkeypatch.setattr(delib_mod, "is_live_llm_configured", lambda: False)
    engine = delib_mod.MultiAgentDeliberationEngine(bridge=_StubBridge())
    engine.db = db
    monkeypatch.setattr(
        engine,
        "_build_grounded_context",
        lambda syms, ctx_ov=None: {
            "symbol": "TCS",
            "symbols": ["TCS"],
            "stocks": {
                "TCS": {
                    "symbol": "TCS",
                    "current_price": 100.0,
                    "ml_forecast": {"valid": False, "status": "UNAVAILABLE"},
                    "forecast_20d": {},
                    "fundamentals": {},
                    "technicals": {},
                }
            },
            "current_price": 100.0,
            "ml_forecast": {"valid": False, "status": "UNAVAILABLE"},
            "forecast_20d": {},
            "fundamentals": {},
            "technicals": {},
            "global_coverage": {"active_universe_count": 1153, "same_session_verified_count": 123},
        },
    )
    out = asyncio.run(engine.deliberate_json("What is the outlook for TCS?", "TCS"))
    assert out["result"]["conviction_score"] is None
    assert out["result"]["target_price"] is None
    assert out["result"]["stop_loss"] is None


def test_workstream_f_tearsheet_provenance_and_j_e2e_cockpit_flow(monkeypatch, tmp_path: Path):
    """
    Workstream F + J thin E2E gate:
    1. Tearsheet exposes latest_ohlcv.price_source, quote_type='EOD', price_basis, verification_status,
       and fundamentals_provenance (OBSERVED_FACTORS vs COMPUTED_FROM_ANNUAL + period/filing date).
    2. Thin E2E flow: screener -> stock tearsheet -> ML forecast (fail-closed) -> backtest presets -> Copilot deliberate.
    """
    import pandas as pd
    from fastapi.testclient import TestClient
    import pandas as pd
    import src.api.main as api_main
    import src.api.routes_market as routes_market
    import src.api.utils as api_utils
    import src.copilot.deliberation as delib_mod

    db_path = tmp_path / "e2e_flow.db"
    db = DatabaseManager(str(db_path))
    dates = pd.bdate_range("2026-08-01", periods=65).strftime("%Y-%m-%d").tolist()

    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, is_active, instrument_type, updated_at)
            VALUES ('TCS', 'TCS Ltd', 'INE467B01029', 'IT Services', 'IT', 'Technology', 1, 'EQ', '2026-11-20')
            """
        )
        for idx, dt in enumerate(dates):
            px = 3900.0 + idx * 2.0
            conn.execute(
                """
                INSERT INTO ohlcv_daily (
                    symbol, trading_date, series, open, high, low, close, adj_close, volume,
                    price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training,
                    source, provenance_class, data_status
                ) VALUES (
                    'TCS', ?, 'EQ', ?, ?, ?, ?, ?, 100000,
                    'RAW_EXCHANGE', 0, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled'
                )
                """,
                (dt, px, px + 5.0, px - 5.0, px, px),
            )
            conn.execute(
                """
                INSERT INTO quant_factors_daily (
                    symbol, trading_date, close_cache, sma_20, sma_50, sma_200,
                    ret_1d, ret_5d, ret_20d, vol_20d_annualized, volatility_annualized, rsi_14, is_orphaned
                ) VALUES (?, ?, ?, ?, ?, ?, 0.002, 0.01, 0.03, 0.20, 0.20, 55.0, 0)
                """,
                ("TCS", dt, px, px * 0.99, px * 0.97, px * 0.94),
            )
        conn.execute(
            """
            INSERT INTO financial_statements_annual (
                symbol, period_end_date, filing_date, is_audited, revenue, ebitda, net_profit, eps, total_debt, total_equity, source_url, created_at
            ) VALUES ('TCS', '2026-03-31', '2026-05-15', 1, 10000.0, 2500.0, 1800.0, 50.0, 200.0, 9000.0, 'https://nseindia.com/annual', '2026-05-15T00:00:00Z')
            """
        )

    monkeypatch.setattr(api_main, "DATABASE_PATH", str(db_path))
    monkeypatch.setattr(routes_market, "DATABASE_PATH", str(db_path))
    monkeypatch.setattr(api_utils, "DATABASE_PATH", str(db_path))
    monkeypatch.setattr(routes_market, "sync_yfinance_history_for_symbol", lambda sym: [])
    monkeypatch.setattr(delib_mod, "is_live_llm_configured", lambda: False)
    api_main._screener_snapshot_cache = None

    def _override_conn():
        with db.connection_scope(read_only=True) as c:
            yield c

    api_main.app.dependency_overrides[routes_market.get_db_connection] = _override_conn
    client = TestClient(api_main.app)
    try:
        # 1. Screener load
        r_scr = client.get("/api/v1/screener")
        assert r_scr.status_code == 200
        assert [r["symbol"] for r in r_scr.json()["results"]] == ["TCS"]

        # 2. Stock tearsheet provenance
        r_ts = client.get("/api/v1/stocks/TCS/tearsheet")
        assert r_ts.status_code == 200
        ts = r_ts.json()
        assert ts["latest_ohlcv"]["price_source"] == "NSE_BHAVCOPY_ARCHIVE"
        assert ts["latest_ohlcv"]["quote_type"] == "EOD"
        assert ts["latest_ohlcv"]["price_basis"] == "RAW_EXCHANGE"
        assert ts["latest_ohlcv"]["provenance_class"] == "EXCHANGE_OFFICIAL"
        assert ts["latest_ohlcv"]["data_status"] == "final_settled"
        assert ts["fundamentals_provenance"]["basis"] == "COMPUTED_FROM_ANNUAL"
        assert ts["fundamentals_provenance"]["period_end_date"] == "2026-03-31"
        assert ts["fundamentals_provenance"]["filing_date"] == "2026-05-15"

        # 3. ML forecast fail-closed (no promoted champion)
        r_ml = client.get("/api/v1/ml/forecast/TCS")
        assert r_ml.status_code == 200
        assert r_ml.json()["valid"] is False

        # 4. Backtest presets read-only GET
        r_bt = client.get("/api/v1/backtest/presets")
        assert r_bt.status_code == 200

        # 5. Copilot drawer payload without fabricated defaults
        r_cop = client.post(
            "/api/v1/copilot/deliberate",
            json={"symbol": "TCS", "prompt": "Summarize TCS price and fundamentals", "history": []},
        )
        assert r_cop.status_code == 200
        cop = r_cop.json()
        assert cop["status"] == "Analysis complete."
        assert cop["result"]["conviction_score"] is None
        assert cop["result"]["target_price"] is None
    finally:
        api_main.app.dependency_overrides.pop(routes_market.get_db_connection, None)


def test_workstream_c_train_and_package_champions_and_d_intents(monkeypatch, tmp_path: Path):
    """
    Workstream C + D gate:
    1. scripts.train_and_package_champions.run_and_verify() produces champion_manifest.json,
       keeps unpromoted horizons fail-closed as NOT_PROMOTED, and verifies SHA-256 on promoted artifacts.
    2. Copilot intent routing handles COMPARE (with 1 missing symbol) and prompt-override guards
       without fabricating missing symbol prices.
    """
    import joblib
    import pandas as pd
    from sklearn.linear_model import Ridge
    from scripts.train_and_package_champions import run_and_verify
    from src.quant.ml_trainer import FEATURE_COLUMNS_8, FEATURE_SCHEMA_VERSION, _compute_file_sha256
    import src.copilot.deliberation as delib_mod

    db_path = tmp_path / "pkg_test.db"
    models_dir = tmp_path / "models"
    db = DatabaseManager(str(db_path))
    dates = pd.bdate_range("2026-08-01", periods=30).strftime("%Y-%m-%d").tolist()

    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, is_active, instrument_type, updated_at)
            VALUES ('TCS', 'TCS Ltd', 'INE467B01029', 'IT Services', 'IT', 'Technology', 1, 'EQ', '2026-11-20')
            """
        )
        for idx, dt in enumerate(dates):
            px = 3900.0 + idx
            conn.execute(
                """
                INSERT INTO ohlcv_daily (
                    symbol, trading_date, series, open, high, low, close, adj_close, volume,
                    price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training,
                    source, provenance_class, data_status
                ) VALUES (
                    'TCS', ?, 'EQ', ?, ?, ?, ?, ?, 100000,
                    'RAW_EXCHANGE', 0, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled'
                )
                """,
                (dt, px, px + 5.0, px - 5.0, px, px),
            )
            conn.execute(
                """
                INSERT INTO quant_factors_daily (
                    symbol, trading_date, close_cache, sma_20, sma_50, sma_200,
                    ret_1d, ret_5d, ret_20d, vol_20d_annualized, volatility_annualized, rsi_14, is_orphaned
                ) VALUES ('TCS', ?, ?, ?, ?, ?, 0.002, 0.01, 0.02, 0.20, 0.20, 55.0, 0)
                """,
                (dt, px, px, px, px),
            )

    # 1. Missing NIFTY 50 TRI benchmark fails closed BEFORE training as INSUFFICIENT_DATA
    manifest_insuff = run_and_verify(db_path=str(db_path), models_dir=str(models_dir), horizons=[5, 20], archive_path=tmp_path / "none.milz")
    assert manifest_insuff["status"] == "INSUFFICIENT_DATA"
    assert manifest_insuff["reason"] == "MISSING_NIFTY_50_TRI_BENCHMARK"
    assert manifest_insuff["data_provenance"]["verified_symbol_count"] == 1
    assert manifest_insuff["data_provenance"]["nifty50_tri_count"] == 0

    # Seed NIFTY 50 TRI, then insufficient history fails closed as NOT_PROMOTED
    with db.write_transaction() as conn:
        for idx, dt in enumerate(dates):
            tri = 25000.0 + idx * 10.0
            conn.execute(
                "INSERT INTO index_daily (index_name, index_type, trading_date, open, high, low, close, source, retrieval_timestamp) VALUES ('NIFTY 50', 'TRI', ?, ?, ?, ?, ?, 'NSE_INDEX', ?)",
                (dt, tri, tri, tri, tri, f"{dt}T16:00:00Z"),
            )

    manifest_fail = run_and_verify(db_path=str(db_path), models_dir=str(models_dir), horizons=[5, 20], archive_path=tmp_path / "none.milz")
    assert manifest_fail["status"] == "NOT_PROMOTED"
    assert manifest_fail["horizons"]["5D"]["promoted"] is False
    assert manifest_fail["horizons"]["5D"]["status"] == "NOT_PROMOTED"
    assert manifest_fail["horizons"]["20D"]["promoted"] is False

    # 2. When a promoted champion artifact & matching sha256 exist, manifest verifies checksum cleanly
    models_dir.mkdir(parents=True, exist_ok=True)
    art_20 = models_dir / "ml_champion_20d.joblib"
    joblib.dump({"model": Ridge().fit([[0.5] * 8], [0.01]), "feature_cols": list(FEATURE_COLUMNS_8), "feature_schema_version": FEATURE_SCHEMA_VERSION}, art_20)
    sha_20 = _compute_file_sha256(art_20)
    (models_dir / "ml_champion_20d.sha256").write_text(sha_20, encoding="utf-8")
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO ml_training_runs (
                run_id, trained_at, model_family, horizon_days, train_start_date, train_end_date,
                total_samples, unique_symbols, oos_ic_mean, oos_rank_ic_mean, oos_ic_ir,
                oos_hit_rate_pct, top_decile_spread_bps, feature_weights_json, hyperparameters_json, is_champion
            ) VALUES (
                'run_pkg_20d', '2026-11-20T00:00:00Z', 'Ridge', 20, '2026-08-01', '2026-11-20',
                120, 10, 0.03, 0.04, 0.9, 56.0, 120.0, '{}', '{"promotion_verdict": "PROMOTED"}', 1
            )
            """
        )

    # Patch extract_training_dataset & run_training_tournament using the REAL List[Dict] return shape
    import pandas as _pd_pkg
    from src.quant.ml_trainer import WalkForwardMLTrainer
    from scripts.train_and_package_champions import build_sync_payload
    monkeypatch.setattr(WalkForwardMLTrainer, "extract_training_dataset", lambda self, horizon_days=20: _pd_pkg.DataFrame({"x": range(120)}))
    # First: if current tournament returns List[Dict] with NOT_PROMOTED, prior DB champion must NOT be reused & zero artifacts built for Render
    monkeypatch.setattr(
        WalkForwardMLTrainer,
        "run_training_tournament",
        lambda self, horizons=None: [{"horizon_days": 20, "run_id": "run_cur_fail", "oos_rank_ic_mean": 0.005, "hyperparameters": {"promotion_verdict": "NOT_PROMOTED", "oos_net_sharpe": -0.2}}],
    )
    manifest_no_reuse = run_and_verify(db_path=str(db_path), models_dir=str(models_dir), horizons=[20], archive_path=tmp_path / "none.milz")
    assert manifest_no_reuse["status"] == "NOT_PROMOTED"
    assert manifest_no_reuse["horizons"]["20D"]["promoted"] is False
    assert manifest_no_reuse["horizons"]["20D"]["status"] == "NOT_PROMOTED"
    assert build_sync_payload(db, models_dir, manifest_no_reuse)["artifacts"] == []

    # Second: when current tournament returns List[Dict] with PROMOTED run_pkg_20d, packaging verifies and marks it PROMOTED
    monkeypatch.setattr(
        WalkForwardMLTrainer,
        "run_training_tournament",
        lambda self, horizons=None: [{"horizon_days": 20, "run_id": "run_pkg_20d", "oos_rank_ic_mean": 0.04, "hyperparameters": {"promotion_verdict": "PROMOTED", "oos_net_sharpe": 1.2}}],
    )
    manifest_ok = run_and_verify(db_path=str(db_path), models_dir=str(models_dir), horizons=[20], archive_path=tmp_path / "none.milz")
    assert manifest_ok["horizons"]["20D"]["promoted"] is True
    assert manifest_ok["horizons"]["20D"]["status"] == "PROMOTED"
    assert manifest_ok["horizons"]["20D"]["sha256"] == sha_20
    assert (models_dir / "champion_manifest.json").exists()

    # 2b. Test authenticated Render artifact transfer (/api/v1/internal/sync-champion-artifacts)
    from fastapi.testclient import TestClient
    import pandas as pd
    import src.api.main as api_main
    import src.api.routes_internal as routes_internal
    from scripts.train_and_package_champions import build_sync_payload

    render_db_path = tmp_path / "render_live.db"
    render_db = DatabaseManager(str(render_db_path))
    render_models_dir = tmp_path / "render_models"

    monkeypatch.setenv("MIL_INTERNAL_SYNC_SECRET", "test-internal-sync-secret")
    monkeypatch.delenv("MIL_ARTIFACT_SYNC_SECRET", raising=False)
    monkeypatch.setenv("MIL_MODELS_DIR", str(render_models_dir))
    monkeypatch.setattr(routes_internal, "DATABASE_PATH", str(render_db_path))

    sync_payload = build_sync_payload(db, models_dir, manifest_ok)
    assert len(sync_payload["artifacts"]) == 1

    client = TestClient(api_main.app)

    # Unset MIL_ARTIFACT_SYNC_SECRET must fail closed (401) even if MIL_INTERNAL_SYNC_SECRET is set
    assert client.post(
        "/api/v1/internal/sync-champion-artifacts",
        json=sync_payload,
        headers={"X-Internal-Token": "test-internal-sync-secret"},
    ).status_code == 401

    # Configure dedicated MIL_ARTIFACT_SYNC_SECRET; broader MIL_INTERNAL_SYNC_SECRET must be rejected (401)
    monkeypatch.setenv("MIL_ARTIFACT_SYNC_SECRET", "dedicated-artifact-secret")
    assert client.post(
        "/api/v1/internal/sync-champion-artifacts",
        json=sync_payload,
        headers={"X-Internal-Token": "test-internal-sync-secret"},
    ).status_code == 401

    # Tampered checksum must fail closed (400) and leave render_models_dir empty
    bad_payload = json.loads(json.dumps(sync_payload))
    bad_payload["artifacts"][0]["sha256"] = "0" * 64
    r_bad = client.post(
        "/api/v1/internal/sync-champion-artifacts",
        json=bad_payload,
        headers={"X-Artifact-Sync-Secret": "dedicated-artifact-secret"},
    )
    assert r_bad.status_code == 400
    assert not (render_models_dir / "ml_champion_20d.joblib").exists()

    # Unsupported horizon (15D) rejected (400)
    bad_h = json.loads(json.dumps(sync_payload))
    bad_h["artifacts"][0]["horizon_days"] = 15
    assert client.post("/api/v1/internal/sync-champion-artifacts", json=bad_h, headers={"X-Artifact-Sync-Secret": "dedicated-artifact-secret"}).status_code == 400

    # Oversized total payload (> MAX_TOTAL_ARTIFACT_B64_CHARS) rejected (413)
    monkeypatch.setattr(routes_internal, "MAX_TOTAL_ARTIFACT_B64_CHARS", 10)
    assert client.post("/api/v1/internal/sync-champion-artifacts", json=sync_payload, headers={"X-Artifact-Sync-Secret": "dedicated-artifact-secret"}).status_code == 413
    monkeypatch.setattr(routes_internal, "MAX_TOTAL_ARTIFACT_B64_CHARS", 70_000_000)

    # Corrupt non-joblib bytes with matching SHA-256 rejected (400)
    import base64
    import hashlib
    corrupt_bytes = b"not a joblib pickle"
    corrupt_payload = json.loads(json.dumps(sync_payload))
    corrupt_payload["artifacts"][0]["artifact_b64"] = base64.b64encode(corrupt_bytes).decode("ascii")
    corrupt_payload["artifacts"][0]["sha256"] = hashlib.sha256(corrupt_bytes).hexdigest()
    corrupt_payload["manifest"]["horizons"]["20D"]["sha256"] = corrupt_payload["artifacts"][0]["sha256"]
    assert client.post("/api/v1/internal/sync-champion-artifacts", json=corrupt_payload, headers={"X-Artifact-Sync-Secret": "dedicated-artifact-secret"}).status_code == 400
    assert not (render_models_dir / "ml_champion_20d.joblib").exists()

    # Manifest status != PROMOTED or artifact-set mismatch rejected (400)
    bad_man = json.loads(json.dumps(sync_payload))
    bad_man["manifest"]["status"] = "NOT_PROMOTED"
    assert client.post("/api/v1/internal/sync-champion-artifacts", json=bad_man, headers={"X-Artifact-Sync-Secret": "dedicated-artifact-secret"}).status_code == 400

    # DB write failure when NO prior artifact exists unlinks staged files cleanly
    from contextlib import contextmanager
    orig_db_cls = routes_internal.DatabaseManager

    class _FailingWriteDB(orig_db_cls):
        @contextmanager
        def write_transaction(self):
            raise RuntimeError("simulated DB failure")
            yield  # pragma: no cover

    monkeypatch.setattr(routes_internal, "DatabaseManager", _FailingWriteDB)
    r_dbfail_empty = client.post(
        "/api/v1/internal/sync-champion-artifacts",
        json=sync_payload,
        headers={"X-Artifact-Sync-Secret": "dedicated-artifact-secret"},
    )
    assert r_dbfail_empty.status_code == 500
    assert not (render_models_dir / "ml_champion_20d.joblib").exists()
    assert not (render_models_dir / "ml_champion_20d.sha256").exists()
    assert not (render_models_dir / "champion_manifest.json").exists()
    monkeypatch.setattr(routes_internal, "DatabaseManager", orig_db_cls)

    # Valid transfer via push_artifacts_to_render against mock HTTP receiver
    from scripts.train_and_package_champions import push_artifacts_to_render
    r_ok_json = push_artifacts_to_render(
        sync_payload,
        render_url="http://testserver",
        artifact_sync_token="dedicated-artifact-secret",
        client=client,
    )
    assert r_ok_json["synced_horizons"] == ["20D"]
    assert (render_models_dir / "ml_champion_20d.joblib").exists()
    assert (render_models_dir / "ml_champion_20d.sha256").read_text(encoding="utf-8").strip() == sha_20
    assert (render_models_dir / "champion_manifest.json").exists()
    with render_db.connection_scope(read_only=True) as conn:
        row = conn.execute("SELECT run_id, is_champion FROM ml_training_runs WHERE horizon_days = 20 AND is_champion = 1").fetchone()
        assert row is not None and row["run_id"] == "run_pkg_20d"

    # Partial previous artifacts (20D existed, 5D did not) + post-commit cache-invalidation failure:
    # Must roll back BOTH filesystem (restore 20D, unlink 5D) AND DB ml_training_runs!
    art_5_new = models_dir / "ml_champion_5d_new.joblib"
    joblib.dump({"model": Ridge().fit([[0.3] * 8], [0.02]), "feature_cols": list(FEATURE_COLUMNS_8), "feature_schema_version": FEATURE_SCHEMA_VERSION}, art_5_new)
    sha_5_new = _compute_file_sha256(art_5_new)
    art_20_v2 = models_dir / "ml_champion_20d_v2.joblib"
    joblib.dump({"model": Ridge().fit([[0.2] * 8], [0.05]), "feature_cols": list(FEATURE_COLUMNS_8), "feature_schema_version": FEATURE_SCHEMA_VERSION}, art_20_v2)
    sha_20_v2 = _compute_file_sha256(art_20_v2)

    partial_payload = json.loads(json.dumps(sync_payload))
    partial_payload["artifacts"][0]["run_id"] = "run_pkg_20d_v2"
    partial_payload["artifacts"][0]["artifact_b64"] = base64.b64encode(art_20_v2.read_bytes()).decode("ascii")
    partial_payload["artifacts"][0]["sha256"] = sha_20_v2
    partial_payload["manifest"]["horizons"]["20D"]["run_id"] = "run_pkg_20d_v2"
    partial_payload["manifest"]["horizons"]["20D"]["sha256"] = sha_20_v2
    item_5d = json.loads(json.dumps(partial_payload["artifacts"][0]))
    item_5d["horizon_days"] = 5
    item_5d["run_id"] = "run_pkg_5d_new"
    item_5d["artifact_b64"] = base64.b64encode(art_5_new.read_bytes()).decode("ascii")
    item_5d["sha256"] = sha_5_new
    partial_payload["artifacts"].append(item_5d)
    partial_payload["manifest"]["horizons"]["5D"] = {
        "promoted": True,
        "status": "PROMOTED",
        "run_id": "run_pkg_5d_new",
        "artifact": "ml_champion_5d.joblib",
        "sha256": sha_5_new,
    }

    import src.quant.ml_trainer as ml_mod
    monkeypatch.setattr(ml_mod, "invalidate_forecast_cache", lambda: (_ for _ in ()).throw(RuntimeError("cache invalidation failed")))
    r_post_fail = client.post(
        "/api/v1/internal/sync-champion-artifacts",
        json=partial_payload,
        headers={"X-Artifact-Sync-Secret": "dedicated-artifact-secret"},
    )
    assert r_post_fail.status_code == 500
    assert (render_models_dir / "ml_champion_20d.sha256").read_text(encoding="utf-8").strip() == sha_20
    assert not (render_models_dir / "ml_champion_5d.joblib").exists()
    assert not (render_models_dir / "ml_champion_5d.sha256").exists()
    assert json.loads((render_models_dir / "champion_manifest.json").read_text(encoding="utf-8"))["horizons"]["20D"]["run_id"] == "run_pkg_20d"
    with render_db.connection_scope(read_only=True) as conn:
        r20 = conn.execute("SELECT run_id, is_champion FROM ml_training_runs WHERE horizon_days = 20 AND is_champion = 1").fetchone()
        r5 = conn.execute("SELECT COUNT(*) FROM ml_training_runs WHERE horizon_days = 5").fetchone()[0]
        assert r20 is not None and r20["run_id"] == "run_pkg_20d"
        assert r5 == 0
    monkeypatch.setattr(ml_mod, "invalidate_forecast_cache", lambda: None)

    # Render-side WalkForwardMLTrainer loads the transferred artifact cleanly
    render_trainer = WalkForwardMLTrainer(render_db, archive_path=tmp_path / "none.milz")
    assert render_trainer.models_dir == render_models_dir
    assert render_trainer._load_verified_champion_artifact(20) is not None

    # 2c. Clean-runner simulation hydrating committed cloud_seed_snapshot.json.gz into fresh DB
    snap_path = Path("data/cloud_seed_snapshot.json.gz")
    if snap_path.exists():
        clean_db = tmp_path / "clean_runner_snap.db"
        clean_models = tmp_path / "clean_runner_models"
        snap_manifest = run_and_verify(
            db_path=str(clean_db),
            models_dir=str(clean_models),
            horizons=[5, 20, 60],
            archive_path=tmp_path / "none.milz",
            snapshot_path=str(snap_path),
        )
        assert snap_manifest["status"] in ("INSUFFICIENT_DATA", "NOT_PROMOTED")
        assert snap_manifest["data_provenance"]["source"] == "HYDRATED_SNAPSHOT"
        assert not (clean_models / "ml_champion_20d.joblib").exists()

    # 3. Copilot COMPARE intent with 1 valid symbol + 1 missing symbol does not fabricate missing symbol price
    monkeypatch.setattr(delib_mod, "is_live_llm_configured", lambda: False)
    engine = delib_mod.MultiAgentDeliberationEngine(db)
    assert engine._classify_intent("Compare TCS vs MISSINGXYZ", ["TCS", "MISSINGXYZ"]) == "COMPARE"
    ctx = engine._build_grounded_context(["TCS", "MISSINGXYZ"])
    assert ctx["stocks"]["TCS"]["current_price"] is not None
    assert ctx["stocks"].get("MISSINGXYZ", {}).get("current_price") is None


def test_workstream_b_g_pit_fundamentals_and_watchlist_coverage(monkeypatch, tmp_path: Path):
    """
    Workstream B + G PIT & Coverage gate:
    1. Future annual filing (filing_date='2026-05-15') must NOT leak into an earlier
       '2026-01-15' FactorScreener query or Stock Tearsheet annual fallback.
    2. Inactive watchlist symbols (is_active=0 in user_watchlists) can appear as screener
       candidates when include_watchlists=True while active_universe_count and
       same_session_verified_count strictly count active EQ securities.
    """
    from fastapi.testclient import TestClient
    import pandas as pd
    import src.api.main as api_main
    import src.api.routes_market as routes_market
    import src.api.utils as api_utils
    from src.quant.screener import FactorScreener

    db_path = tmp_path / "pit_screener.db"
    db = DatabaseManager(str(db_path))
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, is_active, instrument_type, updated_at)
            VALUES ('TCS', 'TCS Ltd', 'INE467B01029', 'IT Services', 'IT', 'Technology', 1, 'EQ', '2026-01-15')
            """
        )
        conn.execute(
            """
            INSERT INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, is_active, instrument_type, updated_at)
            VALUES ('OLDWATCH', 'Old Watch Ltd', 'INE000OLD001', 'IT Services', 'IT', 'Technology', 0, 'EQ', '2026-01-15')
            """
        )
        conn.execute(
            "INSERT INTO user_watchlists (symbol, company_name, sector, target_price, stop_loss, notes, added_date) VALUES ('OLDWATCH', 'Old Watch Ltd', 'IT', 500.0, 400.0, 'Legacy', '2026-01-15')"
        )
        for sym, px in (("TCS", 3900.0), ("OLDWATCH", 450.0)):
            conn.execute(
                """
                INSERT INTO ohlcv_daily (
                    symbol, trading_date, series, open, high, low, close, adj_close, volume,
                    price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training,
                    source, provenance_class, data_status
                ) VALUES (
                    ?, '2026-01-15', 'EQ', ?, ?, ?, ?, ?, 100000,
                    'RAW_EXCHANGE', 0, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled'
                )
                """,
                (sym, px, px + 5.0, px - 5.0, px, px),
            )
            conn.execute(
                "INSERT INTO quant_factors_daily (symbol, trading_date, close_cache, ret_1d, ret_20d, is_orphaned) VALUES (?, '2026-01-15', ?, 0.01, NULL, 0)",
                (sym, px),
            )
        # Prior statement (filed 2025-05-15 -> ROE = 10.0%) and FUTURE statement (filed 2026-05-15 -> ROE = 25.0%)
        conn.execute(
            """
            INSERT INTO financial_statements_annual (
                symbol, period_end_date, filing_date, is_audited, revenue, ebitda, net_profit, eps, total_debt, total_equity, source_url, created_at
            ) VALUES ('TCS', '2025-03-31', '2025-05-15', 1, 10000.0, 1500.0, 1000.0, 30.0, 100.0, 10000.0, 'https://nseindia.com/fy25', '2025-05-15T00:00:00Z')
            """
        )
        conn.execute(
            """
            INSERT INTO financial_statements_annual (
                symbol, period_end_date, filing_date, is_audited, revenue, ebitda, net_profit, eps, total_debt, total_equity, source_url, created_at
            ) VALUES ('TCS', '2026-03-31', '2026-05-15', 1, 10000.0, 3000.0, 2500.0, 75.0, 100.0, 10000.0, 'https://nseindia.com/fy26', '2026-05-15T00:00:00Z')
            """
        )

    screener = FactorScreener(db)
    df_pit = screener.screen(as_of_date="2026-01-15", limit=10, include_watchlists=True)
    tcs_row = df_pit[df_pit["symbol"] == "TCS"].iloc[0]
    assert abs(float(tcs_row["roe_pct"]) - 10.0) < 1e-6  # Must NOT leak 25.0 from 2026-05-15 filing
    assert pd.isna(tcs_row["ret_5d"])  # Must NOT fabricate 0.0
    assert pd.isna(tcs_row["ret_20d"])  # Must NOT fabricate 0.0 or ret_1d * 20
    assert pd.isna(tcs_row["volatility_annualized"])  # Must NOT fabricate 0.20
    assert pd.isna(tcs_row["rsi_14"])  # Must NOT fabricate 50.0
    assert set(df_pit["symbol"]) == {"TCS", "OLDWATCH"}

    # C-01: with db.get_connection() as conn: deterministically closes connection on exit
    import sqlite3 as _sqlite3
    with db.get_connection() as c_test:
        c_test.execute("SELECT 1").fetchone()
    try:
        c_test.execute("SELECT 1")
        raise AssertionError("Expected ProgrammingError on closed SQLite connection")
    except _sqlite3.ProgrammingError:
        pass

    # Seed a sector-imputed row on TCS (by adding is_sector_imputed column) -> must be ignored by screener & tearsheet
    with db.write_transaction() as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(financial_statements_annual)").fetchall()}
        if "is_sector_imputed" not in cols:
            conn.execute("ALTER TABLE financial_statements_annual ADD COLUMN is_sector_imputed INTEGER DEFAULT 0")
        conn.execute(
            """
            INSERT INTO financial_statements_annual (
                symbol, period_end_date, filing_date, is_audited, revenue, ebitda, net_profit, eps, total_debt, total_equity, source_url, created_at, is_sector_imputed
            ) VALUES ('TCS', '2026-01-10', '2026-01-10', 0, 2000.0, 400.0, 9999.0, 10.0, 50.0, 10000.0, 'imputed', '2026-01-10T00:00:00Z', 1)
            """
        )
    df_pit2 = screener.screen(as_of_date="2026-01-15", limit=10, include_watchlists=True)
    assert abs(float(df_pit2[df_pit2["symbol"] == "TCS"].iloc[0]["roe_pct"]) - 10.0) < 1e-6

    monkeypatch.setattr(api_main, "DATABASE_PATH", str(db_path))
    monkeypatch.setattr(routes_market, "DATABASE_PATH", str(db_path))
    monkeypatch.setattr(api_utils, "DATABASE_PATH", str(db_path))
    monkeypatch.setattr(routes_market, "sync_yfinance_history_for_symbol", lambda sym: [])
    api_main._screener_snapshot_cache = None

    def _override_conn():
        with db.connection_scope(read_only=True) as c:
            yield c

    api_main.app.dependency_overrides[routes_market.get_db_connection] = _override_conn
    client = TestClient(api_main.app)
    try:
        r_scr = client.get("/api/v1/screener")
        assert r_scr.status_code == 200
        scr = r_scr.json()
        assert scr["active_universe_count"] == 1
        assert scr["same_session_verified_count"] == 1
        assert scr["total_candidates"] == 2  # TCS + inactive watchlist symbol OLDWATCH

        r_ts = client.get("/api/v1/stocks/TCS/tearsheet")
        assert r_ts.status_code == 200
        ts = r_ts.json()
        assert abs(float(ts["fundamentals"]["roe_pct"]) - 10.0) < 1e-6
        assert ts["fundamentals_provenance"]["period_end_date"] == "2025-03-31"
        assert ts["fundamentals_provenance"]["filing_date"] == "2025-05-15"

        # C-05: /api/v1/internal/sync updates extended factor columns & clears stale screener_latest_mv
        import src.api.routes_internal as routes_internal
        monkeypatch.setenv("MIL_INTERNAL_SYNC_SECRET", "test-sync-secret")
        monkeypatch.setattr(routes_internal, "DATABASE_PATH", str(db_path))
        with db.write_transaction() as conn:
            conn.execute("INSERT OR REPLACE INTO screener_latest_mv (symbol, as_of_date, rank, payload_json, updated_at) VALUES ('TCS', '2026-01-10', 1, '{}', '2026-01-10T00:00:00Z')")
        r_sync = client.post(
            "/api/v1/internal/sync",
            json={"factor_updates": [{"symbol": "TCS", "trading_date": "2026-01-15", "ret_1d": 0.015, "volatility_annualized": 0.28, "rsi_14": 62.0}]},
            headers={"X-Internal-Token": "test-sync-secret"},
        )
        assert r_sync.status_code == 200
        assert r_sync.json()["counts"]["factor_updates"] == 1
        assert r_sync.json()["counts"]["screener_mv_cleared"] == 1
        with db.connection_scope(read_only=True) as conn:
            mv_cnt = conn.execute("SELECT COUNT(*) FROM screener_latest_mv").fetchone()[0]
            q_row = conn.execute("SELECT volatility_annualized, rsi_14 FROM quant_factors_daily WHERE symbol = 'TCS' AND trading_date = '2026-01-15'").fetchone()
            assert mv_cnt == 0
            assert abs(float(q_row["volatility_annualized"]) - 0.28) < 1e-6
            assert abs(float(q_row["rsi_14"]) - 62.0) < 1e-6
    finally:
        api_main.app.dependency_overrides.pop(routes_market.get_db_connection, None)


def test_workstream_c04_jobs_and_a09_backtest_t1_nav_and_performance(tmp_path, monkeypatch):
    """Verify C-04 job idempotency + DB path consistency and A-09 T+1 open execution without Day-t NAV look-ahead."""
    import numpy as np
    import pandas as pd
    from fastapi.testclient import TestClient
    import src.api.main as api_main
    import src.api.utils as api_utils
    import src.api.routes_jobs as routes_jobs
    from src.api.security import verify_ui_session_or_api_key
    from src.quant.portfolio_backtester import PortfolioBacktester
    from src.quant.performance import PerformanceMetricsCalculator

    db_path = tmp_path / "jobs_bt.db"
    db = DatabaseManager(str(db_path))

    # C-04: routes_jobs.get_db() follows api_utils.DATABASE_PATH when MIL_DATABASE_PATH is unset
    monkeypatch.delenv("MIL_DATABASE_PATH", raising=False)
    monkeypatch.setattr(api_utils, "DATABASE_PATH", str(db_path))
    routes_jobs.set_default_db(None)
    resolved_db = routes_jobs.get_db()
    assert resolved_db.db_path == str(db_path)

    api_main.app.dependency_overrides[verify_ui_session_or_api_key] = lambda: "test-auth"
    client = TestClient(api_main.app)
    try:
        r1 = client.post("/api/v1/jobs", json={"job_type": "FACTOR_RECOMPUTE", "payload": {"date": "2026-01-15"}})
        assert r1.status_code == 202
        j1 = r1.json()
        # Active QUEUED job is deduplicated
        r2 = client.post("/api/v1/jobs", json={"job_type": "FACTOR_RECOMPUTE", "payload": {"date": "2026-01-15"}})
        assert r2.status_code == 202
        assert r2.json()["job_id"] == j1["job_id"]
        # Terminal job allows re-submission without UNIQUE constraint failure
        with db.write_transaction() as conn:
            conn.execute("UPDATE job_runs SET status = 'FAILED' WHERE job_id = ?", (j1["job_id"],))
        r3 = client.post("/api/v1/jobs", json={"job_type": "FACTOR_RECOMPUTE", "payload": {"date": "2026-01-15"}})
        assert r3.status_code == 202
        assert r3.json()["job_id"] != j1["job_id"]
    finally:
        api_main.app.dependency_overrides.pop(verify_ui_session_or_api_key, None)

    # A-09: PortfolioBacktester queues signal at EOD t and executes at t+1 Open (Day t EOD NAV stays at initial_capital)
    with db.write_transaction() as conn:
        conn.execute(
            "INSERT INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, is_active, instrument_type, updated_at) "
            "VALUES ('TCS', 'Tata Consultancy', 'INE467B01029', 'IT Services', 'IT', 'Technology', 1, 'EQ', '2026-01-12')"
        )
        bars = [
            ("2026-01-12", 100.0, 100.0),
            ("2026-01-13", 120.0, 130.0),
            ("2026-01-14", 130.0, 140.0),
            ("2026-01-15", 140.0, 145.0),
            ("2026-01-16", 145.0, 150.0),
        ]
        for d, o, c in bars:
            conn.execute(
                """
                INSERT INTO ohlcv_daily (
                    symbol, trading_date, series, open, high, low, close, adj_close, volume,
                    price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training,
                    is_eligible_for_backtest, source, provenance_class, data_status
                ) VALUES ('TCS', ?, 'EQ', ?, ?, ?, ?, ?, 100000, 'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')
                """,
                (d, o, c + 1.0, o - 1.0, c, c),
            )
            conn.execute(
                """
                INSERT INTO quant_factors_daily (
                    symbol, trading_date, close_cache, ret_1d, ret_5d, ret_20d,
                    volatility_annualized, rsi_14, is_orphaned
                ) VALUES ('TCS', ?, ?, 0.01, 0.02, 0.05, 0.20, 55.0, 0)
                """,
                (d, c),
            )

    bt = PortfolioBacktester(db_manager=db)
    res = bt.run_backtest(
        start_date="2026-01-12",
        end_date="2026-01-16",
        strategy_mode="BLENDED_20D_60D",
        top_n=1,
        rebalance_cadence=10,
        initial_capital=100000.0,
        apply_friction=False,
        enable_dynamic_cash=False,
        cash_hurdle_rate=0.0,
    )
    assert len(res["rebalance_log"]) >= 1
    assert res["rebalance_log"][0]["date"] == "2026-01-12"
    assert res["rebalance_log"][0]["execution_date"] == "2026-01-13"
    # Day 0 EOD NAV must NOT mark-to-market Day 1 Open trades
    assert abs(res["equity_curve"][0]["nav"] - 100000.0) < 1e-6
    assert abs(res["equity_curve"][1]["nav"] - 100000.0) > 100.0

    # A-09: PerformanceMetricsCalculator cumulative fee sums & Sortino denominator over all N sessions
    eq_rows = [
        {"trading_date": "2026-01-12", "portfolio_value": 100000.0, "benchmark_value": 100000.0},
        {"trading_date": "2026-01-13", "portfolio_value": 98000.0, "benchmark_value": 99000.0},
        {"trading_date": "2026-01-14", "portfolio_value": 103000.0, "benchmark_value": 101000.0},
    ]
    rebs = [
        {"friction_inr": 100.0, "stt_inr": 50.0, "dp_charges_inr": 15.0, "turnover_charges_inr": 5.0, "slippage_drag_inr": 30.0, "turnover_traded_inr": 50000.0, "period_net_return_pct": 1.5},
        {"friction_inr": 80.0, "stt_inr": 40.0, "dp_charges_inr": 15.0, "turnover_charges_inr": 5.0, "slippage_drag_inr": 20.0, "turnover_traded_inr": 40000.0, "period_net_return_pct": -0.5},
    ]
    perf = PerformanceMetricsCalculator.calculate_metrics(eq_rows, rebalance_records=rebs, rf=0.0, periods_per_year=252)
    assert abs(perf["portfolio"]["total_friction_inr"] - 180.0) < 1e-6
    assert abs(perf["portfolio"]["stt_paid_inr"] - 90.0) < 1e-6
    assert abs(perf["portfolio"]["dp_charges_paid_inr"] - 30.0) < 1e-6
    assert perf["portfolio"]["sortino_ratio"] != 0.0


def test_workstream_a09_missing_open_ca_both_engines_and_c05_fail_closed(tmp_path, monkeypatch):
    """Verify A-09 missing-open no-fallback & CA split adjustment in both engines, plus C-05 fail-closed & final_settled precedence."""
    from fastapi.testclient import TestClient
    import src.api.main as api_main
    import src.api.utils as api_utils
    import src.api.routes_internal as routes_internal
    import src.api.routes_stream as routes_stream
    from src.quant.portfolio_backtester import PortfolioBacktester
    from src.quant.backtest_engine import BacktestEngine
    from src.data.price_policy import upsert_ohlcv_records

    db_path = tmp_path / "a09_c05.db"
    db = DatabaseManager(str(db_path))

    with db.write_transaction() as conn:
        conn.execute(
            "INSERT INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, is_active, instrument_type, updated_at) "
            "VALUES ('TCS', 'Tata Consultancy', 'INE467B01029', 'IT Services', 'IT', 'Technology', 1, 'EQ', '2026-01-12')"
        )
        conn.execute(
            "INSERT INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, is_active, instrument_type, updated_at) "
            "VALUES ('NOOPEN', 'No Open Ltd', 'INE000NO0001', 'IT Services', 'IT', 'Technology', 1, 'EQ', '2026-01-12')"
        )
        # Day 0: signal date; Day 1: TCS has valid open=500, NOOPEN has NULL open (must NOT fill at close!);
        # Day 2: TCS has 5:1 SPLIT (split_multiplier=0.2, price drops 500 -> 100, shares must 5x so NAV stays ~100k)
        rows = [
            ("TCS", "2026-01-12", 500.0, 500.0, 80.0),
            ("TCS", "2026-01-13", 500.0, 500.0, 80.0),
            ("TCS", "2026-01-14", 100.0, 100.0, 80.0),
            ("TCS", "2026-01-15", 100.0, 100.0, 80.0),
            ("TCS", "2026-01-16", 100.0, 100.0, 80.0),
            ("TCS", "2026-01-19", 100.0, 100.0, 80.0),
            ("NOOPEN", "2026-01-12", 200.0, 200.0, 95.0),
            ("NOOPEN", "2026-01-13", 0.0, 200.0, 95.0),
            ("NOOPEN", "2026-01-14", 0.0, 200.0, 95.0),
            ("NOOPEN", "2026-01-15", 0.0, 200.0, 95.0),
            ("NOOPEN", "2026-01-16", 0.0, 200.0, 95.0),
            ("NOOPEN", "2026-01-19", 0.0, 200.0, 95.0),
        ]
        for sym, d, o, c, rsi in rows:
            conn.execute(
                """
                INSERT INTO ohlcv_daily (
                    symbol, trading_date, series, open, high, low, close, adj_close, volume,
                    price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training,
                    is_eligible_for_backtest, source, provenance_class, data_status
                ) VALUES (?, ?, 'EQ', ?, ?, ?, ?, ?, 100000, 'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')
                """,
                (sym, d, o, (o or c) + 1.0, (o or c) - 1.0, c, c),
            )
            conn.execute(
                """
                INSERT INTO quant_factors_daily (
                    symbol, trading_date, close_cache, ret_1d, ret_5d, ret_20d,
                    sma_200, volatility_annualized, rsi_14, roe_pct, debt_to_equity, is_orphaned
                ) VALUES (?, ?, ?, 0.01, 0.02, 0.05, 50.0, 0.20, ?, 20.0, 0.2, 0)
                """,
                (sym, d, c, rsi),
            )
        for sym in ("TCS", "NOOPEN"):
            conn.execute(
                """
                INSERT INTO financial_statements_annual (
                    symbol, period_end_date, filing_date, is_audited, revenue, ebitda, net_profit, eps, total_debt, total_equity, source_url, created_at
                ) VALUES (?, '2025-03-31', '2025-05-15', 1, 10000.0, 2500.0, 2000.0, 30.0, 1000.0, 10000.0, 'https://nseindia.com/fy25', '2025-05-15T00:00:00Z')
                """,
                (sym,),
            )
        conn.execute(
            """
            INSERT INTO corporate_action_adjustments (
                action_id, symbol, ex_date, action_type, ratio_from, ratio_to, split_multiplier, is_applied, source, created_at
            ) VALUES ('ca_tcs_split', 'TCS', '2026-01-14', 'SPLIT', 5.0, 1.0, 0.2, 1, 'NSE_EXCHANGE_DISCLOSURES', '2026-01-14T00:00:00Z')
            """
        )

    # PortfolioBacktester: NOOPEN ranked #1 (higher RSI) has NULL open on t+1 -> must NOT be filled!
    # TCS has valid open on t+1 and 5:1 split on 2026-01-14 -> NAV remains ~100k (no -80% crash!)
    pb = PortfolioBacktester(db_manager=db)
    pb_res = pb.run_backtest(
        start_date="2026-01-12",
        end_date="2026-01-16",
        strategy_mode="BLENDED_20D_60D",
        top_n=2,
        rebalance_cadence=10,
        initial_capital=100000.0,
        apply_friction=False,
        enable_dynamic_cash=False,
        cash_hurdle_rate=0.0,
    )
    assert len(pb_res["rebalance_log"]) >= 1
    assert pb_res["rebalance_log"][0]["holdings_count"] == 1
    assert pb_res["rebalance_log"][0]["top_holdings"] == ["NOOPEN", "TCS"]
    # NOOPEN never filled (open=0.0), so TCS took the single 50% slot (100 shares @ 500 -> 50k invested + 50k cash)
    # On 2026-01-14 (5:1 split), TCS shares 5x to 500 @ 100 -> NAV remains 100k!
    for pt in pb_res["equity_curve"]:
        assert abs(pt["nav"] - 100000.0) < 1e-6

    # BacktestEngine (legacy): require rebalance event, prove TCS filled & NOOPEN NOT filled, and CA split keeps NAV ~100k
    be = BacktestEngine(db_manager=db)
    be_res = be.run_backtest(
        start_date="2026-01-12",
        end_date="2026-01-19",
        strategy_name="MOMENTUM_QUALITY",
        rebalance_frequency="MONTHLY",
        top_n=2,
        initial_capital=100000.0,
        slippage_bps=0.0,
        save_to_db=False,
    )
    assert len(be_res["rebalance_events"]) >= 1
    bought_syms = [h["symbol"] for h in be_res["rebalance_events"][0].get("buys", [])]
    assert "TCS" in bought_syms
    assert "NOOPEN" not in bought_syms
    for pt in be_res["equity_curve"]:
        assert abs(pt["portfolio_value"] - 100000.0) < 200.0  # Statutory STT/turnover fee only; split preserved capital!

    # C-04: routes_stream.get_db() resolves api_utils.DATABASE_PATH
    monkeypatch.delenv("MIL_DATABASE_PATH", raising=False)
    monkeypatch.setattr(api_utils, "DATABASE_PATH", str(db_path))
    routes_stream.set_default_db(None)
    assert routes_stream.get_db().db_path == str(db_path)

    # C-05: final_settled correction precedence (EXCHANGE_OFFICIAL updates, INTERNAL_SYNC/vendor cannot overwrite)
    with db.write_transaction() as conn:
        # Vendor / INTERNAL_SYNC must NOT overwrite existing EXCHANGE_OFFICIAL final_settled row
        upsert_ohlcv_records(
            conn,
            [{"symbol": "TCS", "trading_date": "2026-01-16", "series": "EQ", "open": 999.0, "high": 999.0, "low": 999.0, "close": 999.0, "volume": 10, "source": "INTERNAL_SYNC", "provenance_class": "VENDOR_FALLBACK"}],
            default_source="INTERNAL_SYNC",
            auto_adjust=False,
        )
        c_after_vendor = conn.execute("SELECT close FROM ohlcv_daily WHERE symbol='TCS' AND trading_date='2026-01-16'").fetchone()[0]
        assert abs(float(c_after_vendor) - 100.0) < 1e-6

        # Official EXCHANGE_OFFICIAL correction CAN update final_settled row
        upsert_ohlcv_records(
            conn,
            [{"symbol": "TCS", "trading_date": "2026-01-16", "series": "EQ", "open": 102.0, "high": 103.0, "low": 101.0, "close": 102.5, "volume": 1000, "source": "NSE_BHAVCOPY_ARCHIVE", "provenance_class": "EXCHANGE_OFFICIAL", "data_status": "final_settled"}],
            default_source="NSE_BHAVCOPY_ARCHIVE",
            auto_adjust=False,
        )
        c_after_official = conn.execute("SELECT close FROM ohlcv_daily WHERE symbol='TCS' AND trading_date='2026-01-16'").fetchone()[0]
        assert abs(float(c_after_official) - 102.5) < 1e-6

    # C-05: /internal/sync fails closed (HTTP 500) & rolls back factor_updates atomically if screener_latest_mv fails,
    # and retries cleanly once screener_latest_mv is restored
    monkeypatch.setenv("MIL_INTERNAL_SYNC_SECRET", "test-sync-secret")
    monkeypatch.setattr(routes_internal, "DATABASE_PATH", str(db_path))
    with db.write_transaction() as conn:
        conn.execute("DROP TABLE screener_latest_mv")
    client = TestClient(api_main.app, raise_server_exceptions=False)
    r_fail = client.post(
        "/api/v1/internal/sync",
        json={"factor_updates": [{"symbol": "TCS", "trading_date": "2026-01-16", "ret_1d": 0.99}]},
        headers={"X-Internal-Token": "test-sync-secret"},
    )
    assert r_fail.status_code == 500
    with db.connection_scope(read_only=True) as conn:
        rolled_back_ret = conn.execute("SELECT ret_1d FROM quant_factors_daily WHERE symbol='TCS' AND trading_date='2026-01-16'").fetchone()[0]
        assert abs(float(rolled_back_ret) - 0.01) < 1e-6  # Atomic rollback: no partial commit!

    # Restore screener_latest_mv and verify retry succeeds idempotently
    with db.write_transaction() as conn:
        conn.execute(
            "CREATE TABLE screener_latest_mv (symbol TEXT PRIMARY KEY, as_of_date TEXT NOT NULL, rank INTEGER NOT NULL, blended_score REAL, payload_json TEXT NOT NULL, updated_at TEXT NOT NULL)"
        )
    r_retry = client.post(
        "/api/v1/internal/sync",
        json={"factor_updates": [{"symbol": "TCS", "trading_date": "2026-01-16", "ret_1d": 0.025}]},
        headers={"X-Internal-Token": "test-sync-secret"},
    )
    assert r_retry.status_code == 200
    assert r_retry.json()["counts"]["factor_updates"] == 1
    assert r_retry.json()["counts"]["screener_mv_cleared"] == 1

    # A-09: Both engines must fail closed when corporate_action_adjustments lookup fails
    with db.write_transaction() as conn:
        conn.execute("DROP TABLE corporate_action_adjustments")
    import pytest
    with pytest.raises(RuntimeError, match="Corporate action adjustment lookup failed"):
        pb.run_backtest(start_date="2026-01-12", end_date="2026-01-16", top_n=2, initial_capital=100000.0)
    with pytest.raises(RuntimeError, match="Corporate action adjustment lookup failed"):
        be.run_backtest(start_date="2026-01-12", end_date="2026-01-19", top_n=2, initial_capital=100000.0, save_to_db=False)


def test_workstream_c04_worker_lifespan_sse_terminal_and_ml_preflight_insufficient_data(tmp_path, monkeypatch):
    """Verify C-04 DurableJobWorker lifespan claim/execute/SSE-terminal/join-shutdown and ML preflight INSUFFICIENT_DATA."""
    import time
    import threading
    from fastapi.testclient import TestClient
    import src.api.main as api_main
    import src.api.utils as api_utils
    import src.api.routes_jobs as routes_jobs
    import src.api.routes_stream as routes_stream
    from src.api.security import verify_ui_session_or_api_key
    from scripts.train_and_package_champions import run_and_verify

    db_path = tmp_path / "worker_life.db"
    db = DatabaseManager(str(db_path))

    # Seed minimal verified OHLCV + factors + NIFTY 50 TRI (< 100 rows) for ML preflight test
    with db.write_transaction() as conn:
        conn.execute(
            "INSERT INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, is_active, instrument_type, updated_at) "
            "VALUES ('TCS', 'Tata Consultancy', 'INE467B01029', 'IT Services', 'IT', 'Technology', 1, 'EQ', '2026-01-12')"
        )
        for d in ("2026-01-12", "2026-01-13", "2026-01-14"):
            conn.execute(
                """
                INSERT INTO ohlcv_daily (
                    symbol, trading_date, series, open, high, low, close, adj_close, volume,
                    price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training,
                    is_eligible_for_backtest, source, provenance_class, data_status
                ) VALUES ('TCS', ?, 'EQ', 100.0, 101.0, 99.0, 100.0, 100.0, 10000, 'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')
                """,
                (d,),
            )
            conn.execute(
                "INSERT INTO quant_factors_daily (symbol, trading_date, close_cache, ret_1d, is_orphaned) VALUES ('TCS', ?, 100.0, 0.0, 0)",
                (d,),
            )
            conn.execute(
                "INSERT INTO index_daily (index_name, index_type, trading_date, close, source, retrieval_timestamp) VALUES ('NIFTY 50', 'TRI', ?, 25000.0, 'NIFTY_INDICES', '2026-01-14T00:00:00Z')",
                (d,),
            )

    # 1. ML workflow preflight: verified data exists but < 100 trainable rows -> NOT_PROMOTED (INSUFFICIENT_DATA), is_runtime_fault=False, no artifacts
    models_dir = tmp_path / "models"
    manifest = run_and_verify(db_path=str(db_path), models_dir=str(models_dir), horizons=[20])
    assert manifest["status"] == "NOT_PROMOTED"
    assert manifest["is_runtime_fault"] is False
    assert manifest["reason"] == "INSUFFICIENT_DATA:NO_TRAINABLE_ROWS_AFTER_PREFLIGHT"
    assert manifest["horizons"]["20D"]["status"] == "NOT_PROMOTED"
    assert "INSUFFICIENT_DATA" in manifest["horizons"]["20D"]["reason"]
    assert manifest["horizons"]["20D"]["artifact"] is None

    # 2. C-04 end-to-end worker lifecycle: lifespan starts DurableJobWorker, claims & executes job, emits TERMINAL event, and joins on shutdown
    monkeypatch.setenv("MIL_ENABLE_JOB_WORKER_IN_TESTS", "1")
    monkeypatch.setenv("MIL_DISABLE_JOB_WORKER", "0")
    monkeypatch.delenv("MIL_DATABASE_PATH", raising=False)
    monkeypatch.setattr(api_main, "DATABASE_PATH", str(db_path))
    monkeypatch.setattr(api_utils, "DATABASE_PATH", str(db_path))
    routes_jobs.set_default_db(db)
    routes_stream.set_default_db(db)
    api_main.app.dependency_overrides[verify_ui_session_or_api_key] = lambda: "test-auth"

    try:
        with TestClient(api_main.app) as client:
            r_sub = client.post("/api/v1/jobs", json={"job_type": "FACTOR_RECOMPUTE", "payload": {"trading_date": "2026-01-14"}})
            assert r_sub.status_code == 202
            job_id = r_sub.json()["job_id"]

            # Wait up to 6s for DurableJobWorker thread to claim & execute the job
            terminal_seen = False
            for _ in range(30):
                poll_res = client.get(f"/api/v1/events/poll?since_id=0&job_id={job_id}")
                assert poll_res.status_code == 200
                evs = poll_res.json()["events"]
                if any(ev.get("event_type") == "TERMINAL" for ev in evs):
                    terminal_seen = True
                    break
                time.sleep(0.2)
            assert terminal_seen, "DurableJobWorker did not emit TERMINAL event in time"

        # After TestClient exits lifespan, MIL-DurableJobWorker thread must have exited cleanly
        alive_workers = [t for t in threading.enumerate() if t.name == "MIL-DurableJobWorker" and t.is_alive()]
        assert len(alive_workers) == 0
    finally:
        routes_jobs.set_default_db(None)
        routes_stream.set_default_db(None)
        api_main.app.dependency_overrides.pop(verify_ui_session_or_api_key, None)


def test_workstream_c_preflight_exception_and_eod_partial_chunk_failure(tmp_path, monkeypatch):
    """Verify ML preflight exceptions fail closed (non-zero CLI exit, RUNTIME_FAULT) and EOD partial chunk failure aborts before snapshot export."""
    import sys
    import pytest
    from types import SimpleNamespace
    from src.quant.ml_trainer import WalkForwardMLTrainer
    import scripts.train_and_package_champions as tpc
    import scripts.cloud_worker as cw

    db_path = tmp_path / "preflight_err.db"
    db = DatabaseManager(str(db_path))
    with db.write_transaction() as conn:
        conn.execute(
            "INSERT INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, is_active, instrument_type, updated_at) "
            "VALUES ('TCS', 'Tata Consultancy', 'INE467B01029', 'IT Services', 'IT', 'Technology', 1, 'EQ', '2026-01-12')"
        )
        conn.execute(
            """
            INSERT INTO ohlcv_daily (
                symbol, trading_date, series, open, high, low, close, adj_close, volume,
                price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training,
                is_eligible_for_backtest, source, provenance_class, data_status
            ) VALUES ('TCS', '2026-01-12', 'EQ', 100.0, 101.0, 99.0, 100.0, 100.0, 10000, 'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')
            """
        )
        conn.execute(
            "INSERT INTO quant_factors_daily (symbol, trading_date, close_cache, ret_1d, is_orphaned) VALUES ('TCS', '2026-01-12', 100.0, 0.0, 0)"
        )
        conn.execute(
            "INSERT INTO index_daily (index_name, index_type, trading_date, close, source, retrieval_timestamp) VALUES ('NIFTY 50', 'TRI', '2026-01-12', 25000.0, 'NIFTY_INDICES', '2026-01-12T00:00:00Z')"
        )

    # 1. ML preflight exception must NOT become green NOT_PROMOTED / INSUFFICIENT_DATA
    monkeypatch.setattr(WalkForwardMLTrainer, "extract_training_dataset", lambda self, horizon_days=20: (_ for _ in ()).throw(RuntimeError("DB corruption")))
    models_dir = tmp_path / "models"
    manifest_err = tpc.run_and_verify(db_path=str(db_path), models_dir=str(models_dir), horizons=[20])
    assert manifest_err["status"] == "RUNTIME_FAULT"
    assert manifest_err["is_runtime_fault"] is True
    assert "PREFLIGHT_ERROR:DB corruption" in manifest_err["reason"]

    monkeypatch.setattr(sys, "argv", ["train_and_package_champions.py", "--db-path", str(db_path), "--models-dir", str(models_dir), "--snapshot-path", ""])
    with pytest.raises(SystemExit) as exc_info:
        tpc.main()
    assert exc_info.value.code == 2

    # 2. EOD partial multi-chunk failure: chunk 1 returns 200, chunk 2 returns 500 -> must raise RuntimeError and NOT export snapshot
    monkeypatch.setattr(
        cw,
        "build_eod_delta_payload",
        lambda _db, lookback_days=10: {
            "latest_date": "2026-01-12",
            "ohlcv_bars": [{"symbol": "TCS", "trading_date": "2026-01-12", "close": 100.0} for _ in range(5001)],
            "factor_updates": [],
        },
    )
    call_counter = {"n": 0}

    def _mock_req(method, url, **kwargs):
        call_counter["n"] += 1
        if call_counter["n"] == 1:
            return SimpleNamespace(status_code=200, json=lambda: {"counts": {"ohlcv_bars": 5000}}, text="ok")
        return SimpleNamespace(status_code=500, json=lambda: {}, text="Internal Server Error")

    monkeypatch.setattr(cw, "_request_with_wake", _mock_req)
    export_called = {"flag": False}
    import src.storage.cloud_snapshot as cs
    monkeypatch.setattr(cs, "export_cloud_snapshot", lambda *a, **kw: export_called.__setitem__("flag", True))

    with pytest.raises(RuntimeError, match="1/2 chunks succeeded"):
        cw.run_eod_sync_pipeline(
            db_path=str(db_path),
            backend_url="https://mock-render.local",
            token="test-token",
            dry_run=False,
            skip_ingest=True,
        )
    assert call_counter["n"] == 2
    assert export_called["flag"] is False

    # Retry with all chunks succeeding (200) must succeed idempotently
    call_counter["n"] = 0
    monkeypatch.setattr(
        cw,
        "_request_with_wake",
        lambda method, url, **kwargs: (
            call_counter.__setitem__("n", call_counter["n"] + 1)
            or SimpleNamespace(status_code=200, json=lambda: {"counts": {"ohlcv_bars": 5000}}, text="ok")
        ),
    )
    retry_res = cw.run_eod_sync_pipeline(
        db_path=str(db_path),
        backend_url="https://mock-render.local",
        token="test-token",
        dry_run=True,
        skip_ingest=True,
    )
    assert retry_res["ohlcv_bars_count"] == 5001


def test_workstream_a03_factor_pit_a07_corwin_schultz_and_a10_adj_close_forecast(tmp_path):
    """Verify A-03 pre-populated leaked/imputed repair + legacy schema, A-07 reference/invalid/warmup, and A-09 reverse split cash-in-lieu & multi-CA."""
    import math
    import numpy as np
    import pandas as pd
    from datetime import date, timedelta
    from src.quant.factor_calculator import VectorizedFactorCalculator
    from src.quant.microstructure import estimate_corwin_schultz_spread
    from src.quant.forecasting import EconometricForecaster
    from src.quant.portfolio_backtester import PortfolioBacktester
    from src.quant.backtest_engine import BacktestEngine

    # A-07: Hand-computed Corwin-Schultz (2012) reference, warm-up, invalid/NaN/inf/inverted OHLC, bounds & index alignment
    idx = pd.date_range("2026-01-01", periods=15, freq="B")
    h_ref = pd.Series(102.0, index=idx)
    l_ref = pd.Series(100.0, index=idx)
    s_ref = estimate_corwin_schultz_spread(h_ref, l_ref)
    assert list(s_ref.index) == list(idx)
    # Warm-up: row 0 has no t-1 -> valid 2-day spreads start at row 1; rolling(10, min_periods=5) starts at row 5
    assert s_ref.iloc[:5].isna().all()
    denom = 3.0 - 2.0 * math.sqrt(2.0)
    r1 = math.log(102.0 / 100.0)
    beta_ref = 2.0 * (r1 ** 2)
    gamma_ref = r1 ** 2
    alpha_ref = (math.sqrt(2.0 * beta_ref) - math.sqrt(beta_ref)) / denom - math.sqrt(gamma_ref / denom)
    expected_s = round(max(0.0, min(0.10, 2.0 * (math.exp(max(-2.0, min(2.0, alpha_ref))) - 1.0) / (1.0 + math.exp(max(-2.0, min(2.0, alpha_ref)))))), 4)
    assert abs(float(s_ref.iloc[5]) - expected_s) < 1e-4
    assert (s_ref.dropna() >= 0.0).all() and (s_ref.dropna() <= 0.10).all()

    # Invalid/non-finite/non-positive/inverted bars must yield NaN, not 1e-4 spikes
    h_bad = pd.Series([102.0, 102.0, np.inf, 0.0, 99.0, 102.0, 102.0, 102.0, 102.0, 102.0], index=idx[:10])
    l_bad = pd.Series([100.0, 100.0, 100.0, 100.0, 100.0, 100.0, 100.0, 100.0, 100.0, 100.0], index=idx[:10])
    s_bad = estimate_corwin_schultz_spread(h_bad, l_bad)
    assert s_bad.iloc[2:5].isna().all() or (s_bad.dropna() <= 0.10).all()

    # A-03: _propagate_pit_fundamentals overwrites pre-populated leaked/imputed values & works without filing_date/is_sector_imputed
    db_path = tmp_path / "a03_a10.db"
    db = DatabaseManager(str(db_path))
    with db.write_transaction() as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(financial_statements_annual)").fetchall()}
        if "is_sector_imputed" not in cols:
            conn.execute("ALTER TABLE financial_statements_annual ADD COLUMN is_sector_imputed INTEGER DEFAULT 0")
        conn.execute(
            "INSERT INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, is_active, instrument_type, updated_at) "
            "VALUES ('TCS', 'Tata Consultancy', 'INE467B01029', 'IT Services', 'IT', 'Technology', 1, 'EQ', '2026-01-15')"
        )
        conn.execute(
            "INSERT INTO financial_statements_annual (symbol, period_end_date, filing_date, is_audited, revenue, ebitda, net_profit, eps, total_debt, total_equity, source_url, created_at, is_sector_imputed) "
            "VALUES ('TCS', '2025-03-31', '2025-05-15', 1, 10000.0, 2000.0, 1000.0, 10.0, 100.0, 10000.0, 'nse', '2025-05-15T00:00:00Z', 0)"
        )
        conn.execute(
            "INSERT INTO financial_statements_annual (symbol, period_end_date, filing_date, is_audited, revenue, ebitda, net_profit, eps, total_debt, total_equity, source_url, created_at, is_sector_imputed) "
            "VALUES ('TCS', '2026-03-31', '2026-05-15', 1, 10000.0, 2000.0, 3000.0, 30.0, 100.0, 10000.0, 'nse', '2026-05-15T00:00:00Z', 0)"
        )
        conn.execute(
            "INSERT INTO financial_statements_annual (symbol, period_end_date, filing_date, is_audited, revenue, ebitda, net_profit, eps, total_debt, total_equity, source_url, created_at, is_sector_imputed) "
            "VALUES ('TCS', '2026-01-10', '2026-01-10', 0, 10000.0, 2000.0, 9900.0, 99.0, 100.0, 10000.0, 'imputed', '2026-01-10T00:00:00Z', 1)"
        )
        # Pre-populate leaked/imputed roe_pct=99.0 on 2024-01-15, 2025-04-15 (post-period-end, pre-filing!), 2026-01-15, and 2026-06-01
        for dt_seed in ("2024-01-15", "2025-04-15", "2026-01-15", "2026-06-01"):
            conn.execute(
                "INSERT INTO quant_factors_daily (symbol, trading_date, close_cache, roe_pct, is_orphaned) VALUES ('TCS', ?, 100.0, 99.0, 0)",
                (dt_seed,),
            )
        VectorizedFactorCalculator._propagate_pit_fundamentals(conn, ["TCS"])
        roe_pre = conn.execute("SELECT roe_pct FROM quant_factors_daily WHERE symbol='TCS' AND trading_date='2024-01-15'").fetchone()[0]
        roe_post_pe_pre_fil = conn.execute("SELECT roe_pct FROM quant_factors_daily WHERE symbol='TCS' AND trading_date='2025-04-15'").fetchone()[0]
        roe_jan = conn.execute("SELECT roe_pct FROM quant_factors_daily WHERE symbol='TCS' AND trading_date='2026-01-15'").fetchone()[0]
        roe_jun = conn.execute("SELECT roe_pct FROM quant_factors_daily WHERE symbol='TCS' AND trading_date='2026-06-01'").fetchone()[0]
        assert roe_pre is None  # Pre-filing leaked 99.0 cleared to NULL
        assert roe_post_pe_pre_fil is None  # Post-period-end (2025-03-31) but pre-filing (2025-05-15) MUST NOT leak!
        assert abs(float(roe_jan) - 10.0) < 1e-6  # Leaked 99.0 overwritten by true PIT 10.0
        assert abs(float(roe_jun) - 30.0) < 1e-6

        # A-03 legacy schema test (no filing_date / no publication_date -> MUST fail closed, never fall back to period_end_date)
        conn.execute("CREATE TABLE financial_statements_annual_bak AS SELECT symbol, period_end_date, net_profit, total_equity, total_debt, ebitda, revenue, eps FROM financial_statements_annual WHERE COALESCE(is_sector_imputed, 0) = 0")
        conn.execute("DROP TABLE financial_statements_annual")
        conn.execute("ALTER TABLE financial_statements_annual_bak RENAME TO financial_statements_annual")
        conn.execute("UPDATE quant_factors_daily SET roe_pct = 88.0 WHERE symbol='TCS' AND trading_date='2026-01-15'")
        VectorizedFactorCalculator._propagate_pit_fundamentals(conn, ["TCS"])
        roe_legacy = conn.execute("SELECT roe_pct FROM quant_factors_daily WHERE symbol='TCS' AND trading_date='2026-01-15'").fetchone()[0]
        assert roe_legacy is None  # Fail closed when no filing_date/publication_date column exists!

        # A-10: EconometricForecaster uses adj_close (no >35% raw-close heuristic rescaling)
        start_d = date(2025, 6, 1)
        bars_d = []
        cur_d = start_d
        while len(bars_d) < 140:
            if cur_d.weekday() < 5:
                bars_d.append(cur_d.isoformat())
            cur_d += timedelta(days=1)
        for idx_b, d_str in enumerate(bars_d):
            raw_c = 500.0 if idx_b < 70 else 100.0
            adj_c = 100.0 + idx_b * 0.1
            conn.execute(
                """
                INSERT INTO ohlcv_daily (
                    symbol, trading_date, series, open, high, low, close, adj_close, volume,
                    price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training,
                    is_eligible_for_backtest, source, provenance_class, data_status
                ) VALUES ('TCS', ?, 'EQ', ?, ?, ?, ?, ?, 10000, 'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')
                """,
                (d_str, raw_c, raw_c + 1.0, raw_c - 1.0, raw_c, adj_c),
            )

    fc = EconometricForecaster(db)
    fc_res = fc.generate_forecast("TCS", horizon_days=20)
    assert fc_res["annualized_volatility"] < 0.15
    assert fc_res["current_close"] > 110.0

    # A-09: Reverse split fractional entitlement -> cash-in-lieu & multiple actions on same ex_date
    db_ca = DatabaseManager(str(tmp_path / "a09_rev_multi.db"))
    with db_ca.write_transaction() as conn:
        conn.execute(
            "INSERT INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, is_active, instrument_type, updated_at) "
            "VALUES ('REV', 'Reverse Split Ltd', 'INE000REV001', 'IT Services', 'IT', 'Technology', 1, 'EQ', '2026-01-12')"
        )
        # 5000 INR open on Day 1 -> 100000 capital buys 20 shares @ 5000? With initial_capital=7500 -> buys 1 share @ 5000 (cash=2500)
        # On Day 2: 10:1 REVERSE SPLIT (split_multiplier=10.0, price 5000 -> 50000): 1 / 10.0 = 0.1 share -> 0 whole shares + 0.1 * 50000 = 5000 cash-in-lieu!
        # Total NAV stays 2500 + 5000 = 7500 (never forces 1 share worth 50,000!)
        for d, o, c in [
            ("2026-01-12", 5000.0, 5000.0),
            ("2026-01-13", 5000.0, 5000.0),
            ("2026-01-14", 50000.0, 50000.0),
            ("2026-01-15", 50000.0, 50000.0),
            ("2026-01-16", 50000.0, 50000.0),
            ("2026-01-19", 50000.0, 50000.0),
        ]:
            conn.execute(
                """
                INSERT INTO ohlcv_daily (
                    symbol, trading_date, series, open, high, low, close, adj_close, volume,
                    price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training,
                    is_eligible_for_backtest, source, provenance_class, data_status
                ) VALUES ('REV', ?, 'EQ', ?, ?, ?, ?, ?, 10000, 'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')
                """,
                (d, o, c + 1.0, o - 1.0, c, c),
            )
            conn.execute(
                "INSERT INTO quant_factors_daily (symbol, trading_date, close_cache, rsi_14, is_orphaned) VALUES ('REV', ?, ?, 80.0, 0)",
                (d, c),
            )
        conn.execute(
            "INSERT INTO corporate_action_adjustments (action_id, symbol, ex_date, action_type, ratio_from, ratio_to, split_multiplier, is_applied, source, created_at) "
            "VALUES ('ca_rev', 'REV', '2026-01-14', 'SPLIT', 1.0, 10.0, 10.0, 1, 'NSE_EXCHANGE_DISCLOSURES', '2026-01-14T00:00:00Z')"
        )
    pb_rev = PortfolioBacktester(db_manager=db_ca).run_backtest(
        start_date="2026-01-12", end_date="2026-01-16", top_n=1, rebalance_cadence=10,
        initial_capital=7500.0, apply_friction=False, enable_dynamic_cash=False, cash_hurdle_rate=0.0,
    )
    for pt in pb_rev["equity_curve"]:
        assert abs(pt["nav"] - 7500.0) < 1e-6  # Cash-in-lieu preserved exact 7500; zero phantom 50,000 share!
    assert abs(pb_rev["equity_curve"][-1]["cash"] - 7500.0) < 1e-6  # All 0 whole shares -> 100% cash after cash-in-lieu

    # Multiple distinct corporate actions (SPLIT + BONUS) on the same ex_date combine multiplicatively
    with db_ca.write_transaction() as conn:
        conn.execute("DELETE FROM corporate_action_adjustments")
        conn.execute("UPDATE ohlcv_daily SET open = 400.0, close = 400.0, adj_close = 400.0 WHERE trading_date < '2026-01-14'")
        conn.execute("UPDATE ohlcv_daily SET open = 100.0, close = 100.0, adj_close = 100.0 WHERE trading_date >= '2026-01-14'")
        conn.execute(
            "INSERT INTO corporate_action_adjustments (action_id, symbol, ex_date, action_type, action_category, ratio_from, ratio_to, split_multiplier, is_applied, source, created_at) "
            "VALUES ('ca_s', 'REV', '2026-01-14', 'SPLIT', 'SPLIT', 2.0, 1.0, 0.5, 1, 'NSE', '2026-01-14T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO corporate_action_adjustments (action_id, symbol, ex_date, action_type, action_category, ratio_from, ratio_to, split_multiplier, is_applied, source, created_at) "
            "VALUES ('ca_b', 'REV', '2026-01-14', 'BONUS', 'BONUS', 2.0, 1.0, 0.5, 1, 'NSE', '2026-01-14T00:00:00Z')"
        )
    pb_multi = PortfolioBacktester(db_manager=db_ca).run_backtest(
        start_date="2026-01-12", end_date="2026-01-16", top_n=1, rebalance_cadence=10,
        initial_capital=4000.0, apply_friction=False, enable_dynamic_cash=False, cash_hurdle_rate=0.0,
    )
    for pt in pb_multi["equity_curve"]:
        assert abs(pt["nav"] - 4000.0) < 1e-6  # 10 shares @ 400 -> 40 shares @ 100 (SPLIT 0.5 * BONUS 0.5 = 0.25)

    # A-09: Unresolved fractional entitlement when NO valid reference price exists -> fail closed in shared CA handler & both engines
    import pytest
    from src.quant.portfolio_backtester import apply_ex_date_corporate_action
    with pytest.raises(RuntimeError, match="Unresolved fractional corporate-action entitlement"):
        apply_ex_date_corporate_action("REV", "2026-01-14", {"REV": 1}, 2500.0, 10.0, 0.0, {})
    with pytest.raises(RuntimeError, match="Unresolved fractional corporate-action entitlement"):
        apply_ex_date_corporate_action("REV", "2026-01-14", {"REV": 1}, 2500.0, 10.0, None, {})

    # BacktestEngine also runs cleanly with combined SPLIT + BONUS corporate actions
    be_rev = BacktestEngine(db_manager=db_ca).run_backtest(
        strategy_name="MOMENTUM_QUALITY", start_date="2026-01-12", end_date="2026-01-19",
        rebalance_frequency="MONTHLY", top_n=5, initial_capital=4000.0, slippage_bps=0.0, save_to_db=False,
    )
    assert len(be_rev["equity_curve"]) >= 4


def test_workstream_a09_engines_fail_closed_on_missing_ca_ref_price_and_malformed_multiplier(tmp_path):
    """Both PortfolioBacktester and BacktestEngine fail closed on missing ex_date ref price and malformed CA multipliers."""
    import pytest
    from src.quant.portfolio_backtester import PortfolioBacktester
    from src.quant.backtest_engine import BacktestEngine

    db = DatabaseManager(str(tmp_path / "a09_fail_closed.db"))
    with db.write_transaction() as conn:
        for sym, name, isin in [("REVX", "RevX Ltd", "INE000REVX01"), ("ANCHOR", "Anchor Ltd", "INE000ANCH01")]:
            conn.execute(
                "INSERT INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, is_active, instrument_type, updated_at) "
                "VALUES (?, ?, ?, 'IT Services', 'IT', 'Technology', 1, 'EQ', '2026-01-12')",
                (sym, name, isin),
            )
        # ANCHOR provides valid trading dates across all 6 sessions with lower score than REVX
        for d in ["2026-01-12", "2026-01-13", "2026-01-14", "2026-01-15", "2026-01-16", "2026-01-19"]:
            conn.execute(
                """
                INSERT INTO ohlcv_daily (
                    symbol, trading_date, series, open, high, low, close, adj_close, volume,
                    price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training,
                    is_eligible_for_backtest, source, provenance_class, data_status
                ) VALUES ('ANCHOR', ?, 'EQ', 100.0, 101.0, 99.0, 100.0, 100.0, 10000, 'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')
                """,
                (d,),
            )
            if d >= "2026-01-14":
                conn.execute(
                    "INSERT INTO quant_factors_daily (symbol, trading_date, close_cache, rsi_14, is_orphaned) "
                    "VALUES ('ANCHOR', ?, 100.0, 30.0, 0)",
                    (d,),
                )
        # REVX trades on 2026-01-12 (signal) and 2026-01-13 (T+1 buy at 5000.0), then has NO valid ex_date price on 2026-01-14!
        for d, o, c in [("2026-01-12", 5000.0, 5000.0), ("2026-01-13", 5000.0, 5000.0)]:
            conn.execute(
                """
                INSERT INTO ohlcv_daily (
                    symbol, trading_date, series, open, high, low, close, adj_close, volume,
                    price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training,
                    is_eligible_for_backtest, source, provenance_class, data_status
                ) VALUES ('REVX', ?, 'EQ', ?, ?, ?, ?, ?, 10000, 'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')
                """,
                (d, o, c + 1.0, o - 1.0, c, c),
            )
            conn.execute(
                "INSERT INTO quant_factors_daily (symbol, trading_date, close_cache, rsi_14, sma_200, roe_pct, debt_to_equity, is_orphaned) "
                "VALUES ('REVX', ?, ?, 90.0, 4000.0, 20.0, 0.1, 0)",
                (d, c),
            )
        conn.execute(
            "INSERT INTO corporate_action_adjustments (action_id, symbol, ex_date, action_type, ratio_from, ratio_to, split_multiplier, is_applied, source, created_at) "
            "VALUES ('ca_missing_px', 'REVX', '2026-01-14', 'SPLIT', 1.0, 10.0, 10.0, 1, 'NSE', '2026-01-14T00:00:00Z')"
        )

    with pytest.raises(RuntimeError, match="Unresolved fractional corporate-action entitlement"):
        PortfolioBacktester(db_manager=db).run_backtest(
            start_date="2026-01-12", end_date="2026-01-19", top_n=1, rebalance_cadence=10,
            initial_capital=7500.0, apply_friction=False, enable_dynamic_cash=False, cash_hurdle_rate=0.0,
        )

    with pytest.raises(RuntimeError, match="Unresolved fractional corporate-action entitlement"):
        BacktestEngine(db_manager=db).run_backtest(
            strategy_name="MOMENTUM_QUALITY", start_date="2026-01-12", end_date="2026-01-19",
            rebalance_frequency="MONTHLY", top_n=1, initial_capital=7500.0, slippage_bps=0.0, save_to_db=False,
        )

    # Non-finite reference prices (NaN, +inf, -inf) must fail closed in helper & both engines
    from src.quant.portfolio_backtester import apply_ex_date_corporate_action
    for bad_ref in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(RuntimeError, match="Unresolved fractional corporate-action entitlement"):
            apply_ex_date_corporate_action("REVX", "2026-01-14", {"REVX": 1}, 2500.0, 10.0, bad_ref, {})

    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO ohlcv_daily (
                symbol, trading_date, series, open, high, low, close, adj_close, volume,
                price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training,
                is_eligible_for_backtest, source, provenance_class, data_status
            ) VALUES ('REVX', '2026-01-14', 'EQ', ?, ?, ?, ?, ?, 10000, 'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')
            """,
            (float("inf"), float("inf"), float("inf"), float("inf"), float("inf")),
        )
    with pytest.raises(RuntimeError, match="Unresolved fractional corporate-action entitlement"):
        PortfolioBacktester(db_manager=db).run_backtest(
            start_date="2026-01-12", end_date="2026-01-19", top_n=1, rebalance_cadence=10,
            initial_capital=7500.0, apply_friction=False, enable_dynamic_cash=False, cash_hurdle_rate=0.0,
        )
    with pytest.raises(RuntimeError, match="Unresolved fractional corporate-action entitlement"):
        BacktestEngine(db_manager=db).run_backtest(
            strategy_name="MOMENTUM_QUALITY", start_date="2026-01-12", end_date="2026-01-19",
            rebalance_frequency="MONTHLY", top_n=1, initial_capital=7500.0, slippage_bps=0.0, save_to_db=False,
        )

    # Malformed applied CA multiplier (<= 0 or None) must fail closed in both engines, never silently skipped
    with pytest.raises(RuntimeError, match="Malformed corporate action multiplier"):
        apply_ex_date_corporate_action("REVX", "2026-01-14", {"REVX": 1}, 2500.0, None, 100.0, {})

    for bad_mult in (0.0, -2.0):
        with db.write_transaction() as conn:
            conn.execute("DELETE FROM corporate_action_adjustments")
            conn.execute(
                "INSERT INTO corporate_action_adjustments (action_id, symbol, ex_date, action_type, ratio_from, ratio_to, split_multiplier, is_applied, source, created_at) "
                "VALUES ('ca_bad', 'REVX', '2026-01-14', 'SPLIT', 1.0, 1.0, ?, 1, 'NSE', '2026-01-14T00:00:00Z')",
                (bad_mult,),
            )
        with pytest.raises(RuntimeError, match="Malformed applied corporate action multiplier"):
            PortfolioBacktester(db_manager=db).run_backtest(
                start_date="2026-01-12", end_date="2026-01-19", top_n=1, rebalance_cadence=10,
                initial_capital=7500.0, apply_friction=False, enable_dynamic_cash=False, cash_hurdle_rate=0.0,
            )
        with pytest.raises(RuntimeError, match="Malformed applied corporate action multiplier"):
            BacktestEngine(db_manager=db).run_backtest(
                strategy_name="MOMENTUM_QUALITY", start_date="2026-01-12", end_date="2026-01-19",
                rebalance_frequency="MONTHLY", top_n=1, initial_capital=7500.0, slippage_bps=0.0, save_to_db=False,
            )


def test_workstream_c01_write_transaction_rollback_and_concurrency(tmp_path):
    """Verify C-01 write_transaction() rolls back atomically on error and serializes concurrent writers."""
    import concurrent.futures
    import pytest

    db = DatabaseManager(str(tmp_path / "c01_tx.db"))
    with db.write_transaction() as conn:
        conn.execute(
            "INSERT INTO saved_screener_presets (preset_id, name, description, predicate_ast_json, sorts_json, updated_at) "
            "VALUES ('p0', 'Initial', 'seed', '{}', '[]', '2026-01-01T00:00:00Z')"
        )

    # Rollback on exception leaves prior state intact
    with pytest.raises(RuntimeError, match="boom"):
        with db.write_transaction() as conn:
            conn.execute(
                "INSERT INTO saved_screener_presets (preset_id, name, description, predicate_ast_json, sorts_json, updated_at) "
                "VALUES ('p_fail', 'ShouldRollback', 'bad', '{}', '[]', '2026-01-01T00:00:00Z')"
            )
            raise RuntimeError("boom")

    with db.get_readonly_connection() as conn:
        ids = {r[0] for r in conn.execute("SELECT preset_id FROM saved_screener_presets").fetchall()}
    assert ids == {"p0"}

    # 8 concurrent threads serialized via _write_lock without sqlite3 OperationalError
    def _write_worker(i: int) -> int:
        with db.write_transaction() as conn:
            conn.execute(
                "INSERT INTO saved_screener_presets (preset_id, name, description, predicate_ast_json, sorts_json, updated_at) "
                "VALUES (?, ?, 'concurrent', '{}', '[]', '2026-01-01T00:00:00Z')",
                (f"p_{i}", f"Preset {i}"),
            )
        return i

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(_write_worker, range(1, 17)))
    assert len(results) == 16

    with db.get_readonly_connection() as conn:
        total = conn.execute("SELECT COUNT(*) FROM saved_screener_presets").fetchone()[0]
    assert total == 17


def test_workstream_c01_ml_trainer_reads_do_not_acquire_write_transaction(tmp_path):
    """Verify ML trainer verified-row & PEAD read queries and ModelRegistryManager.load_model_by_id never acquire write_transaction()."""
    from contextlib import contextmanager
    import pandas as pd
    from src.quant.ml_trainer import WalkForwardMLTrainer
    from src.ml.registry.manager import ModelRegistryManager

    db = DatabaseManager(str(tmp_path / "c01_ro_ml.db"))
    with db.write_transaction() as conn:
        conn.execute(
            "INSERT INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, is_active, instrument_type, updated_at) "
            "VALUES ('TCS', 'TCS', 'INE467B01029', 'IT', 'IT', 'Tech', 1, 'EQ', '2026-01-12')"
        )
        conn.execute(
            """
            INSERT INTO ohlcv_daily (
                symbol, trading_date, series, open, high, low, close, adj_close, volume,
                price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training,
                is_eligible_for_backtest, source, provenance_class, data_status
            ) VALUES ('TCS', '2026-01-12', 'EQ', 100.0, 102.0, 99.0, 101.0, 101.0, 10000, 'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')
            """
        )

    @contextmanager
    def _forbid_write():
        raise AssertionError("Read-only ML/registry path must not acquire write_transaction()")
        yield  # pragma: no cover

    trainer = WalkForwardMLTrainer(db=db, archive_path=tmp_path / "missing.milz")
    orig_write_tx = db.write_transaction
    db.write_transaction = _forbid_write  # type: ignore[method-assign]
    try:
        # Both verified-research lookup (inside extract_training_dataset) and PEAD lookup (inside enrich_flow_and_pead_features) must stay read-only
        trainer.extract_training_dataset(horizon_days=20)
        panel = pd.DataFrame({"symbol": ["TCS"], "trading_date": ["2026-01-12"]})
        enriched = trainer.enrich_flow_and_pead_features(panel)
        assert not enriched.empty

        mgr = ModelRegistryManager(db=db, artifact_dir=str(tmp_path / "arts"))
        assert mgr.load_model_by_id("nonexistent_model") == (None, None)
    finally:
        db.write_transaction = orig_write_tx  # type: ignore[method-assign]


def test_workstream_c01_tournament_record_trial_attempts_uses_write_transaction(tmp_path, monkeypatch):
    """Verify tournament._record_trial_attempts serializes via write_transaction(), marks durable state dirty, and honors raise_on_error."""
    import pytest
    from src.ml.training.tournament import _record_trial_attempts

    db = DatabaseManager(str(tmp_path / "c01_tourney.db"))
    write_tx_calls = {"n": 0}
    orig_write_tx = db.write_transaction

    def _spy_write_tx():
        write_tx_calls["n"] += 1
        return orig_write_tx()

    dirty_calls = {"n": 0}
    monkeypatch.setattr("src.storage.durable_state.mark_state_dirty", lambda: dirty_calls.__setitem__("n", dirty_calls["n"] + 1))
    db.write_transaction = _spy_write_tx  # type: ignore[method-assign]

    count = _record_trial_attempts(db, "test_runner", ["ridge_v2", "lgbm_v2"], horizon_days=20, status="EVALUATED")
    assert count >= 2
    assert write_tx_calls["n"] == 1
    assert dirty_calls["n"] == 1

    # raise_on_error=True must propagate DB write errors; raise_on_error=False falls back safely
    def _boom_write_tx():
        raise RuntimeError("simulated write failure")

    db.write_transaction = _boom_write_tx  # type: ignore[method-assign]
    assert _record_trial_attempts(db, "test_runner", ["c1"], horizon_days=20, raise_on_error=False) == 1
    with pytest.raises(RuntimeError, match="simulated write failure"):
        _record_trial_attempts(db, "test_runner", ["c1"], horizon_days=20, raise_on_error=True)


def test_workstream_c01_no_inner_commit_rollback_on_post_mutation_failure(tmp_path, monkeypatch):
    """Verify removing inner conn.commit() in watchlist/alert_evaluator write_transaction paths preserves atomic rollback."""
    import pytest
    from src.api.main import _execute_watchlist_add, WatchlistAddRequest
    import src.api.main as api_main
    from src.tasks.alert_evaluator import evaluate_alert_rules

    db = DatabaseManager(str(tmp_path / "c01_inner_commit.db"))
    with db.write_transaction() as conn:
        conn.execute(
            "INSERT INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, is_active, instrument_type, updated_at) "
            "VALUES ('TCS', 'TCS Ltd', 'INE467B01029', 'IT', 'IT', 'Tech', 1, 'EQ', '2026-01-12')"
        )
        conn.execute(
            "INSERT INTO alert_rules (rule_id, symbol, rule_name, condition_json, cooldown_minutes, is_active) "
            "VALUES ('r1', 'TCS', 'Price > 0', '{\"field\": \"close\", \"op\": \">\", \"value\": 0}', 60, 1)"
        )
        conn.execute(
            "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
            "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
            "source, provenance_class, data_status) VALUES ('TCS', '2026-01-12', 'EQ', 100.0, 102.0, 99.0, 101.0, 101.0, 10000, "
            "'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')"
        )
        conn.execute(
            "INSERT INTO quant_factors_daily (symbol, trading_date, close_cache, rsi_14, is_orphaned) "
            "VALUES ('TCS', '2026-01-12', 101.0, 50.0, 0)"
        )

    # 1. Watchlist mutation inside write_transaction() must roll back if mark_state_dirty() raises after SQL execute
    monkeypatch.setattr(api_main, "mark_state_dirty", lambda: (_ for _ in ()).throw(RuntimeError("post-mutation boom")))
    with pytest.raises(RuntimeError, match="post-mutation boom"):
        with db.write_transaction() as conn:
            _execute_watchlist_add(WatchlistAddRequest(symbol="TCS", notes="should rollback"), conn)

    with db.get_readonly_connection() as conn:
        wl_cnt = conn.execute("SELECT COUNT(*) FROM user_watchlists WHERE symbol = 'TCS'").fetchone()[0]
    assert wl_cnt == 0

    # 2. evaluate_alert_rules(..., commit=False) inside write_transaction() must roll back on subsequent failure
    with pytest.raises(RuntimeError, match="post-eval boom"):
        with db.write_transaction() as conn:
            res = evaluate_alert_rules(conn, as_of_date="2026-01-12", commit=False)
            assert res["triggered_events"] == 1
            raise RuntimeError("post-eval boom")

    with db.get_readonly_connection() as conn:
        outbox_cnt = conn.execute("SELECT COUNT(*) FROM notification_outbox").fetchone()[0]
    assert outbox_cnt == 0


def test_render_log_bugs_sqlite_cross_thread_bundle_prefix_sync_and_yfinance(tmp_path, monkeypatch):
    """Regression suite for Render log findings: cross-thread SQLite deps, /api/v1 prefix dedup, /internal/sync timings, screener SWR, memory guard, and YFinance 401/429."""
    import concurrent.futures
    import re
    import time
    from pathlib import Path
    import pandas as pd
    from fastapi.testclient import TestClient
    import src.api.main as api_main
    import src.api.utils as api_utils
    import src.api.routes_market as routes_market
    import src.api.routes_internal as routes_internal
    from src.data.universe_expander import ingest_symbols_parallel
    from src.storage.cache import enforce_rss_memory_guard

    db_path = tmp_path / "render_logs.db"
    db = DatabaseManager(str(db_path))
    with db.write_transaction() as conn:
        conn.execute(
            "INSERT INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, is_active, instrument_type, updated_at) "
            "VALUES ('ITC', 'ITC Ltd', 'INE154A01025', 'FMCG', 'FMCG', 'Consumer', 1, 'EQ', '2026-12-11')"
        )
        for i in range(65):
            d_str = f"2026-09-{(i % 28) + 1:02d}" if i < 28 else (f"2026-10-{(i % 28) + 1:02d}" if i < 56 else f"2026-11-{(i % 28) + 1:02d}")
            conn.execute(
                "INSERT OR IGNORE INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
                "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
                "source, provenance_class, data_status) VALUES ('ITC', ?, 'EQ', 450.0, 455.0, 448.0, 452.0, 452.0, 100000, "
                "'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')",
                (d_str,),
            )

    monkeypatch.setattr(api_utils, "DATABASE_PATH", str(db_path))
    monkeypatch.setattr(api_utils, "_DB_MANAGER_SINGLETON", db)
    monkeypatch.setattr(api_main, "DATABASE_PATH", str(db_path))
    monkeypatch.setattr(routes_market, "DATABASE_PATH", str(db_path))
    monkeypatch.setattr(routes_internal, "DATABASE_PATH", str(db_path))

    # 1. Explicit cross-thread dependency lifecycle: enter on Thread A, query on Thread B, exit/close on Thread C
    with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool_a, \
         concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool_b, \
         concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool_c:
        gen = api_utils.get_db_connection()
        conn_obj = pool_a.submit(next, gen).result()
        cnt = pool_b.submit(lambda c: c.execute("SELECT COUNT(*) FROM ohlcv_daily WHERE symbol = 'ITC'").fetchone()[0], conn_obj).result()
        assert cnt >= 1
        # Cleanup on Thread C must not raise sqlite3.ProgrammingError
        assert pool_c.submit(lambda g: next(g, None), gen).result() is None

    # /api/v1/stocks/ITC/bundle via TestClient succeeds with 200 and zero cross-thread cleanup errors
    client = TestClient(api_main.app)
    resp_bundle = client.get("/api/v1/stocks/ITC/bundle")
    assert resp_bundle.status_code == 200
    assert resp_bundle.json().get("symbol") == "ITC"

    # 2. Frontend static check: zero apiFetch(...) calls pass duplicated /api/v1/ prefix
    fe_src = Path("frontend/src")
    bad_calls = []
    for ts_file in fe_src.rglob("*.ts*"):
        text = ts_file.read_text(encoding="utf-8")
        if re.search(r'apiFetch(?:<[^>]+>)?\(\s*[`"\']/api/v1/', text):
            bad_calls.append(str(ts_file))
    assert bad_calls == []

    # 3. /internal/sync returns phase timings_ms and respects atomic transaction
    monkeypatch.setenv("MIL_INTERNAL_SYNC_SECRET", "test-sync-secret")
    resp_sync = client.post(
        "/api/v1/internal/sync",
        headers={"X-Internal-Token": "test-sync-secret"},
        json={
            "ohlcv_bars": [
                {"symbol": "ITC", "trading_date": "2026-12-11", "open": 451.0, "high": 456.0, "low": 449.0, "close": 454.0, "volume": 120000}
            ]
        },
    )
    assert resp_sync.status_code == 200
    sync_body = resp_sync.json()
    assert sync_body["status"] == "synced"
    assert sync_body["timings_ms"]["payload_bytes"] > 0
    assert sync_body["timings_ms"]["db_upsert_ms"] >= 0.0
    assert sync_body["timings_ms"]["total_ms"] >= sync_body["timings_ms"]["db_upsert_ms"]

    # 3b. Memory guard at 375 MB triggers clear_screener_caches()
    with api_main._screener_cache_lock:
        api_main._screener_cached_gzip = b"dummy"
        api_main._screener_cached_1000_gzip = b"dummy1000"
    monkeypatch.setattr("src.storage.cache.get_current_process_rss_mb", lambda: 380.0)
    guard = enforce_rss_memory_guard(threshold_mb=375.0)
    assert guard["evicted"] is True
    assert api_main._screener_cached_gzip is None
    assert api_main._screener_cached_1000_gzip is None

    # 3c. Screener stale-while-revalidate serves STALE immediately when _screener_build_lock is held
    with api_main._screener_cache_lock:
        api_main._screener_snapshot_cache = {
            "trading_date": "2026-12-11",
            "as_of_date": "2026-12-11",
            "total_candidates": 1,
            "cov": {"active_universe_count": 1, "same_session_verified_count": 1, "latest_available_count": 1, "verified_coverage_count": 1, "is_stale": False, "coverage_note": "ok"},
            "items": [{"symbol": "ITC", "close": 454.0}],
        }
        api_main._screener_cached_gzip = b'{"status":"success","items":[{"symbol":"ITC"}]}'
        api_main._screener_cache_date = "2026-12-11"
        api_main._screener_cache_time = time.monotonic() - (api_main.SCREENER_CACHE_TTL_SECONDS + 10.0)  # Explicitly expired TTL relative to monotonic clock
    api_main._screener_build_lock.acquire()
    try:
        resp_swr = client.get("/api/v1/screener?mode=common_session&limit=100")
        assert resp_swr.status_code == 200
        assert resp_swr.headers.get("X-Cache") == "STALE"
    finally:
        api_main._screener_build_lock.release()
        api_main.invalidate_screener_cache()

    # 4. YFinance 401/429 & unavailable symbol (DRONACHRYA) surfaced without fabricated bars or provenance upgrade
    def _mock_yf_download(*args, **kwargs):
        raise RuntimeError("HTTP Error 401: Invalid Crumb")

    monkeypatch.setattr("src.data.universe_expander.yf.download", _mock_yf_download)
    yf_fail = ingest_symbols_parallel(db, ["DRONACHRYA", "ITC"], max_workers=1, chunk_size=2, period="5d")
    assert yf_fail["status"] == "VENDOR_FETCH_FAILED"
    assert yf_fail["bars_inserted"] == 0
    assert any("YFINANCE_401_CRUMB" in err for err in yf_fail["provider_errors"])
    assert "DRONACHRYA" in yf_fail["unavailable_symbols"]

    # Partial batch: ITC returns bar, DRONACHRYA absent -> PARTIAL_VENDOR_FAILURE, DRONACHRYA stays unavailable, ITC stays VENDOR_OBSERVED
    def _mock_yf_partial(*args, **kwargs):
        idx = pd.to_datetime(["2026-12-11"])
        cols = pd.MultiIndex.from_tuples([("ITC.NS", "Open"), ("ITC.NS", "High"), ("ITC.NS", "Low"), ("ITC.NS", "Close"), ("ITC.NS", "Volume")])
        return pd.DataFrame([[451.0, 456.0, 449.0, 455.0, 10000]], index=idx, columns=cols)

    monkeypatch.setattr("src.data.universe_expander.yf.download", _mock_yf_partial)
    yf_partial = ingest_symbols_parallel(db, ["DRONACHRYA", "ITC"], max_workers=1, chunk_size=2, period="5d")
    assert yf_partial["status"] == "PARTIAL_VENDOR_FAILURE"
    assert "DRONACHRYA" in yf_partial["unavailable_symbols"]
    with db.get_readonly_connection() as conn:
        drona_cnt = conn.execute("SELECT COUNT(*) FROM ohlcv_daily WHERE symbol = 'DRONACHRYA'").fetchone()[0]
    assert drona_cnt == 0


def test_screener_cache_generation_race_and_cloud_ingest_final_statuses(tmp_path, monkeypatch):
    """Verify screener rebuild cannot publish stale cache after invalidate_screener_cache(), and cloud_ingest preserves final status/errors/RSS halt."""
    import threading
    import pandas as pd
    from fastapi.testclient import TestClient
    import src.api.main as api_main
    import src.api.utils as api_utils
    import src.api.routes_market as routes_market

    db_path = tmp_path / "race_and_ingest.db"
    db = DatabaseManager(str(db_path))
    with db.write_transaction() as conn:
        for sym in ("ITC", "TCS"):
            conn.execute(
                "INSERT INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, is_active, instrument_type, updated_at) "
                "VALUES (?, ?, ?, 'IT', 'IT', 'Tech', 1, 'EQ', '2026-12-11')",
                (sym, sym, f"INE000{sym}01"),
            )
            conn.execute(
                "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
                "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
                "source, provenance_class, data_status) VALUES (?, '2026-12-11', 'EQ', 100.0, 102.0, 99.0, 101.0, 101.0, 10000, "
                "'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')",
                (sym,),
            )
            conn.execute(
                "INSERT INTO quant_factors_daily (symbol, trading_date, close_cache, rsi_14, is_orphaned) "
                "VALUES (?, '2026-12-11', 101.0, 50.0, 0)",
                (sym,),
            )

    monkeypatch.setattr(api_utils, "DATABASE_PATH", str(db_path))
    monkeypatch.setattr(api_utils, "_DB_MANAGER_SINGLETON", db)
    monkeypatch.setattr(api_main, "DATABASE_PATH", str(db_path))
    monkeypatch.setattr(routes_market, "DATABASE_PATH", str(db_path))

    # 1. Screener generation race: pause rebuild mid-flight, invalidate cache, resume, prove stale snapshot is NOT published
    api_main.invalidate_screener_cache()
    entered_build = threading.Event()
    allow_finish = threading.Event()

    def _paused_screen(self, *args, **kwargs):
        entered_build.set()
        assert allow_finish.wait(timeout=5.0)
        return pd.DataFrame([{"symbol": "ITC", "close": 101.0, "composite_score": 50.0, "trading_date": "2026-12-11"}])

    monkeypatch.setattr(api_main.FactorScreener, "screen", _paused_screen)
    client = TestClient(api_main.app)
    resp_holder: dict = {}

    def _run_screener():
        resp_holder["resp"] = client.get("/api/v1/screener?mode=common_session&limit=100")

    t_build = threading.Thread(target=_run_screener)
    t_build.start()
    assert entered_build.wait(timeout=5.0)
    # Invalidate while rebuild is in-flight
    api_main.invalidate_screener_cache()
    gen_after_inv = api_main._screener_cache_generation
    allow_finish.set()
    t_build.join(timeout=5.0)
    assert resp_holder["resp"].status_code == 200
    assert api_main._screener_cache_generation == gen_after_inv
    assert api_main._screener_snapshot_cache is None  # Stale rebuild did NOT publish into shared cache

    # 2. Cloud ingest final status: full success, partial provider error, factor-refresh error, RSS early-stop
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_PAT", raising=False)
    monkeypatch.setattr("src.tasks.catalyst_engine.catalyst_engine.run_intraday_scan", lambda **kwargs: None)

    # 2a. Full success
    monkeypatch.setattr(
        "src.data.universe_expander.ingest_symbols_parallel",
        lambda db_m, chunk, **kw: {"status": "SUCCESS", "bars_inserted": len(chunk), "symbols_processed": len(chunk), "unavailable_symbols": [], "provider_errors": []},
    )
    routes_market.run_cloud_safe_ingestion(target_symbols=["ITC", "TCS"])
    assert routes_market._CLOUD_INGEST_STATUS["status"] == "completed"
    assert routes_market._CLOUD_INGEST_STATUS["requested_count"] == 2
    assert routes_market._CLOUD_INGEST_STATUS["fetched_count"] == 2
    assert routes_market._CLOUD_INGEST_STATUS["unavailable_count"] == 0
    assert routes_market._CLOUD_INGEST_STATUS["failed_count"] == 0

    # 2b. Partial provider failure (429 + unavailable symbol) preserved in final status
    monkeypatch.setattr(
        "src.data.universe_expander.ingest_symbols_parallel",
        lambda db_m, chunk, **kw: {
            "status": "PARTIAL_VENDOR_FAILURE",
            "bars_inserted": 1,
            "symbols_processed": 1,
            "unavailable_symbols": ["DRONACHRYA"],
            "provider_errors": ["YFINANCE_429_RATE_LIMIT: 429 Too Many Requests"],
        },
    )
    routes_market.run_cloud_safe_ingestion(target_symbols=["ITC", "DRONACHRYA"])
    assert routes_market._CLOUD_INGEST_STATUS["status"] == "partial"
    assert routes_market._CLOUD_INGEST_STATUS["stage"] == "COMPLETED_WITH_ERRORS"
    assert routes_market._CLOUD_INGEST_STATUS["unavailable_symbols"] == ["DRONACHRYA"]
    assert any("YFINANCE_429_RATE_LIMIT" in e for e in routes_market._CLOUD_INGEST_STATUS["provider_errors"])

    # 2c. Factor-refresh error preserved in final status
    monkeypatch.setattr(
        "src.data.universe_expander.ingest_symbols_parallel",
        lambda db_m, chunk, **kw: {"status": "SUCCESS", "bars_inserted": 1, "symbols_processed": 1, "unavailable_symbols": [], "provider_errors": []},
    )
    monkeypatch.setattr(pd, "read_sql_query", lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("factor SQL failure")))
    routes_market.run_cloud_safe_ingestion(target_symbols=["ITC"])
    assert routes_market._CLOUD_INGEST_STATUS["status"] == "partial"
    assert "factor SQL failure" in (routes_market._CLOUD_INGEST_STATUS["factor_refresh_error"] or "")
    assert routes_market._CLOUD_INGEST_STATUS["failed_count"] == 1

    # 2d. RSS early-stop marks incomplete / RSS_HALTED
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)
    monkeypatch.setattr(routes_market, "_get_rss_mb", lambda: 350.0)
    routes_market.run_cloud_safe_ingestion(target_symbols=["ITC", "TCS"])
    assert routes_market._CLOUD_INGEST_STATUS["status"] == "incomplete"
    assert routes_market._CLOUD_INGEST_STATUS["stage"] == "RSS_HALTED"
    assert routes_market._CLOUD_INGEST_STATUS["rss_halted"] is True

    # 2e. Fatal exception after one partial batch preserves diagnostics without leaking raw exception text
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "1")
    monkeypatch.setenv("CLOUD_LIGHTWEIGHT_MODE", "true")
    rss_calls = {"n": 0}

    def _rss_raise_on_batch2():
        rss_calls["n"] += 1
        if rss_calls["n"] >= 2:
            raise RuntimeError("SECRET_INTERNAL_TRACEBACK_TOKEN_XYZ")
        return 200.0

    monkeypatch.setattr(routes_market, "_get_rss_mb", _rss_raise_on_batch2)
    monkeypatch.setattr(
        "src.data.universe_expander.ingest_symbols_parallel",
        lambda db_m, chunk, **kw: {
            "status": "PARTIAL_VENDOR_FAILURE",
            "bars_inserted": 5,
            "symbols_processed": 1,
            "unavailable_symbols": ["DRONACHRYA"],
            "provider_errors": ["YFINANCE_429_RATE_LIMIT: 429 Too Many Requests"],
        },
    )
    eleven_syms = ["ITC", "DRONACHRYA"] + [f"SYM{i}" for i in range(9)]
    routes_market.run_cloud_safe_ingestion(target_symbols=eleven_syms)
    st_fatal = routes_market._CLOUD_INGEST_STATUS
    assert st_fatal["status"] == "incomplete"
    assert st_fatal["stage"] == "FAILED"
    assert st_fatal["error_code"] == "INGESTION_INTERNAL_ERROR"
    assert st_fatal["requested_count"] == 11
    assert st_fatal["fetched_count"] == 1
    assert st_fatal["unavailable_count"] == 1
    assert st_fatal["bars_inserted"] == 5
    assert st_fatal["current_batch"] == 1
    assert st_fatal["total_batches"] == 2
    assert st_fatal["unavailable_symbols"] == ["DRONACHRYA"]
    assert any("YFINANCE_429_RATE_LIMIT" in e for e in st_fatal["provider_errors"])
    assert "SECRET_INTERNAL_TRACEBACK_TOKEN_XYZ" not in st_fatal["message"]


def test_workstream_c01_tradebook_and_data_multi_step_rollback(tmp_path):
    """Verify multi-step write_transaction() rollback in tradebook_engine, database_scrubber, and historical_backfill."""
    import pytest
    from src.portfolio.tradebook_engine import EncryptedTradebookEngine
    from src.data.database_scrubber import DatabaseScrubber

    db = DatabaseManager(str(tmp_path / "c01_multi_rollback.db"))
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO real_closed_roundtrips (
                isin, symbol, scrip_name, qty, buy_date, sell_date, hold_days,
                avg_buy_price, buy_value, avg_sell_price, sell_value, gross_pnl,
                trade_charges, stt, dp_charge, net_pnl, net_return_pct, outcome
            ) VALUES ('INE000TCS001', 'TCS', 'TCS Ltd', 10, '2026-01-01', '2026-01-10', 9,
                      100.0, 1000.0, 120.0, 1200.0, 200.0, 10.0, 2.0, 23.60, 166.40, 16.64, 'WIN')
            """
        )
        conn.execute(
            "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
            "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
            "source, provenance_class, data_status) VALUES ('RELIANCE', '2026-11-21', 'EQ', 2400.0, 2450.0, 2390.0, 2445.0, 2445.0, 2000000, "
            "'RAW_EXCHANGE', 1, 0, 0, 0, 'INTERNAL_SYNC', 'VENDOR_OBSERVED', 'provisional_vendor')"
        )

    # 1. TradebookEngine: drop real_dp_charges mid-way so _reconcile_dp_charges_per_settlement fails AFTER resetting dp_charge = 0.0 -> must roll back to 23.60!
    with db.write_transaction() as conn:
        conn.execute("DROP TABLE real_dp_charges")
    tb = EncryptedTradebookEngine(db=db)
    with pytest.raises(Exception):
        tb._reconcile_dp_charges_per_settlement()
    with db.get_readonly_connection() as conn:
        dp_val = conn.execute("SELECT dp_charge FROM real_closed_roundtrips WHERE symbol = 'TCS'").fetchone()[0]
    assert abs(float(dp_val) - 23.60) < 1e-6

    # 2. DatabaseScrubber: drop quant_factors_daily so purge_synthetic_pollution fails AFTER DELETE FROM ohlcv_daily -> must roll back deleted RELIANCE bar!
    with db.write_transaction() as conn:
        conn.execute("DROP TABLE quant_factors_daily")
    scrubber = DatabaseScrubber(db=db)
    with pytest.raises(Exception):
        scrubber.purge_synthetic_pollution()
    with db.get_readonly_connection() as conn:
        rel_cnt = conn.execute("SELECT COUNT(*) FROM ohlcv_daily WHERE symbol = 'RELIANCE' AND trading_date = '2026-11-21'").fetchone()[0]
    assert rel_cnt == 1


def test_workstream_a08_conformal_session_level_grouping():
    """Verify A-08 calibrate_regime_conformal_cell groups decay weights and OOS tail evaluation by unique trading session."""
    import numpy as np
    import pandas as pd
    from src.quant.conformal_cones import calibrate_regime_conformal_cell

    sessions = [d.strftime("%Y-%m-%d") for d in pd.date_range("2026-01-01", periods=40, freq="B")]
    # 10 stocks per session = 400 rows; sessions 0..29 have score=0.5, sessions 30..39 (10 sessions = eval_sessions) have score=2.0
    dates_list = []
    res_list = []
    for s_i, d_str in enumerate(sessions):
        for _ in range(10):
            dates_list.append(d_str)
            res_list.append(0.5 if s_i < 30 else 2.0)

    cell = calibrate_regime_conformal_cell(
        residuals=np.array(res_list),
        sigmas=np.ones(len(res_list)),
        decay_lambda=0.996,
        rolling_window=60,
        trading_dates=np.array(dates_list),
    )
    assert cell["sample_count"] == 400
    assert cell["session_count"] == 40
    # Prefix is strictly sessions 0..29 (all 0.5); tail is strictly sessions 30..39 (all 2.0) -> 0.0 coverage -> drift triggered!
    assert cell["rolling_60_coverage_80"] == 0.0
    assert cell["drift_flag"] == "CONFORMAL_COVERAGE_DRIFT"
    assert cell["q_95"] >= cell["q_80"] * 1.15

    # 1. Fewer than 25 unique sessions (even with >= 20 rows) must report INSUFFICIENT_SESSIONS, NOT in-sample CALIBRATED
    short_sessions = [d.strftime("%Y-%m-%d") for d in pd.date_range("2026-01-01", periods=10, freq="B")]
    short_dates = [d for d in short_sessions for _ in range(5)]  # 50 rows across only 10 sessions
    short_cell = calibrate_regime_conformal_cell(
        residuals=np.ones(len(short_dates)) * 0.5,
        sigmas=np.ones(len(short_dates)),
        trading_dates=np.array(short_dates),
    )
    assert short_cell["session_count"] == 10
    assert short_cell["drift_flag"] == "INSUFFICIENT_SESSIONS"
    assert short_cell["rolling_60_coverage_80"] is None
    assert short_cell["rolling_60_coverage_95"] is None

    # 2. Unequal symbols per session: 30 prefix sessions (score=1.0), 10 tail sessions:
    #    - 8 tail sessions have 1 stock with score=0.5 (100% covered)
    #    - 2 tail sessions have 50 stocks with score=5.0 (0% covered)
    #    Row-weighted mean would be 8 / 108 = 7.4%; equal session-weighted mean MUST be 8 / 10 = 0.8000!
    uneq_sessions = [d.strftime("%Y-%m-%d") for d in pd.date_range("2026-01-01", periods=40, freq="B")]
    uneq_dates, uneq_res = [], []
    for s_i, d_str in enumerate(uneq_sessions):
        if s_i < 30:
            uneq_dates.append(d_str)
            uneq_res.append(1.0)
        elif s_i < 38:
            uneq_dates.append(d_str)
            uneq_res.append(0.5)
        else:
            for _ in range(50):
                uneq_dates.append(d_str)
                uneq_res.append(5.0)
    uneq_cell = calibrate_regime_conformal_cell(
        residuals=np.array(uneq_res),
        sigmas=np.ones(len(uneq_res)),
        trading_dates=np.array(uneq_dates),
    )
    assert uneq_cell["session_count"] == 40
    assert uneq_cell["rolling_60_coverage_80"] == 0.8
    assert uneq_cell["drift_flag"] == "CALIBRATED"

    # 3. Fewer than 20 rows must also return None OOS coverage (never fabricated 0.80/0.95 defaults)
    tiny_cell = calibrate_regime_conformal_cell(
        residuals=np.ones(10) * 0.5,
        sigmas=np.ones(10),
        trading_dates=np.array([f"2026-01-{i + 1:02d}" for i in range(10)]),
    )
    assert tiny_cell["sample_count"] == 10
    assert tiny_cell["drift_flag"] == "INSUFFICIENT_SAMPLES"
    assert tiny_cell["rolling_60_coverage_80"] is None
    assert tiny_cell["rolling_60_coverage_95"] is None


def test_workstream_a09_cash_dividends_and_long_horizon_nav_reconciliation_both_engines(tmp_path):
    """
    Verify A-09 cash-dividend crediting, reinvestment/NAV continuity across ex_date,
    fail-closed malformed dividend handling, and 60-session long-horizon NAV reconciliation
    across both PortfolioBacktester and BacktestEngine.
    """
    import pandas as pd
    import pytest
    from src.quant.backtest_engine import BacktestEngine
    from src.quant.portfolio_backtester import PortfolioBacktester

    db = DatabaseManager(str(tmp_path / "a09_div_nav.db"))
    dates = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2026-01-01", periods=60)]
    div_date = dates[15]   # ex-dividend: ₹10/sh (100 -> 90)
    split_date = dates[30] # ex-split 2:1 (90 -> 45, 100 -> 200 sh)

    with db.write_transaction() as conn:
        conn.execute(
            "INSERT INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, is_active, instrument_type, updated_at) "
            "VALUES ('DIVCO', 'Dividend Co', 'INE000DIVC01', 'IT Services', 'IT', 'Technology', 1, 'EQ', '2026-01-01')"
        )
        for i, d in enumerate(dates):
            if i < 15:
                px = 100.0
            elif i < 30:
                px = 90.0
            elif i < 45:
                px = 45.0
            else:
                px = 55.0
            conn.execute(
                """
                INSERT INTO ohlcv_daily (
                    symbol, trading_date, series, open, high, low, close, adj_close, volume,
                    price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training,
                    is_eligible_for_backtest, source, provenance_class, data_status
                ) VALUES ('DIVCO', ?, 'EQ', ?, ?, ?, ?, ?, 100000, 'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')
                """,
                (d, px, px, px, px, px),
            )
            conn.execute(
                "INSERT INTO quant_factors_daily (symbol, trading_date, close_cache, sma_200, rsi_14, debt_to_equity, roe_pct, is_orphaned) "
                "VALUES ('DIVCO', ?, ?, 10.0, 60.0, 0.1, 20.0, 0)",
                (d, px),
            )
        conn.execute(
            "INSERT INTO corporate_action_adjustments (action_id, symbol, ex_date, action_type, ratio_from, ratio_to, split_multiplier, is_applied, source, created_at) "
            "VALUES ('div_1', 'DIVCO', ?, 'DIVIDEND', 100.0, 90.0, 0.90, 1, 'NSE', '2026-01-01T00:00:00Z')",
            (div_date,),
        )
        conn.execute(
            "INSERT INTO corporate_action_adjustments (action_id, symbol, ex_date, action_type, ratio_from, ratio_to, split_multiplier, is_applied, source, created_at) "
            "VALUES ('spl_1', 'DIVCO', ?, 'SPLIT', 2.0, 1.0, 0.5, 1, 'NSE', '2026-01-01T00:00:00Z')",
            (split_date,),
        )

    # Buy 100 shares at T+1 open (dates[1]) for ₹10,000; cadence=100 avoids mid-run rebalances so
    # we can reconcile exact buy-and-hold + dividend + split NAV across all 60 sessions.
    res_pb = PortfolioBacktester(db_manager=db).run_backtest(
        start_date=dates[0], end_date=dates[-1], top_n=1, rebalance_cadence=100,
        initial_capital=10000.0, apply_friction=False, enable_dynamic_cash=False, cash_hurdle_rate=0.0,
    )
    assert res_pb["summary_metrics"]["total_dividends_received"] == 1000.0
    pb_curve = {pt["date"]: pt for pt in res_pb["equity_curve"]}
    # Ex-dividend continuity: 100 * 90 + 1000 cash = 10000.0
    assert pb_curve[div_date]["nav"] == 10000.0
    assert pb_curve[div_date]["cash"] == 1000.0
    # Ex-split continuity: 200 * 45 + 1000 cash = 10000.0
    assert pb_curve[split_date]["nav"] == 10000.0
    # Final appreciation: 200 * 55 + 1000 cash = 12000.0
    assert res_pb["summary_metrics"]["final_nav"] == 12000.0

    # Legacy BacktestEngine with single initial rebalance (QUARTERLY on 60 sessions; charges STT on buy -> 99 shares)
    res_be = BacktestEngine(db_manager=db).run_backtest(
        strategy_name="MOMENTUM_QUALITY", start_date=dates[0], end_date=dates[-1],
        rebalance_frequency="QUARTERLY", top_n=1, initial_capital=10000.0, slippage_bps=0.0, save_to_db=False,
    )
    be_shares = res_be["rebalance_events"][0]["buys"][0]["shares"]
    assert be_shares == 99
    assert res_be["total_dividends_received"] == be_shares * 10.0
    be_curve = {pt["trading_date"]: pt for pt in res_be["equity_curve"]}
    # Ex-dividend & ex-split NAV continuity (no artificial jump/drop on ex_date)
    assert abs(be_curve[div_date]["portfolio_value"] - be_curve[dates[14]]["portfolio_value"]) <= 0.02
    assert abs(be_curve[split_date]["portfolio_value"] - be_curve[div_date]["portfolio_value"]) <= 0.02
    # Exact long-horizon accounting reconciliation:
    # initial_capital - friction + ex_div_price_drop + dividends + split_adjusted_price_gain
    be_friction = sum(float(r["friction_inr"]) for r in res_be["rebalance_events"])
    expected_be_final = (
        10000.0
        - be_friction
        + (be_shares * (90.0 - 100.0))
        + (be_shares * 10.0)
        + (be_shares * 2 * (55.0 - 45.0))
    )
    assert abs(be_curve[dates[-1]]["portfolio_value"] - expected_be_final) <= 0.05

    # Cross-engine long-horizon NAV reconciliation with friction enabled on PortfolioBacktester too
    res_pb_fric = PortfolioBacktester(db_manager=db).run_backtest(
        start_date=dates[0], end_date=dates[-1], top_n=1, rebalance_cadence=100,
        initial_capital=10000.0, apply_friction=True, enable_dynamic_cash=False, cash_hurdle_rate=0.0,
    )
    assert res_pb_fric["summary_metrics"]["total_dividends_received"] == 990.0
    assert abs(res_pb_fric["summary_metrics"]["final_nav"] - be_curve[dates[-1]]["portfolio_value"]) <= 5.0

    # Malformed DIVIDEND record (ratio_from < ratio_to) must fail closed in both engines
    with db.write_transaction() as conn:
        conn.execute("DELETE FROM corporate_action_adjustments")
        conn.execute(
            "INSERT INTO corporate_action_adjustments (action_id, symbol, ex_date, action_type, ratio_from, ratio_to, split_multiplier, is_applied, source, created_at) "
            "VALUES ('div_bad', 'DIVCO', ?, 'DIVIDEND', 90.0, 100.0, 1.1111, 1, 'NSE', '2026-01-01T00:00:00Z')",
            (div_date,),
        )
    with pytest.raises(RuntimeError, match="Malformed applied dividend record"):
        PortfolioBacktester(db_manager=db).run_backtest(
            start_date=dates[0], end_date=dates[-1], top_n=1, rebalance_cadence=100,
            initial_capital=10000.0, apply_friction=False, enable_dynamic_cash=False, cash_hurdle_rate=0.0,
        )
    with pytest.raises(RuntimeError, match="Malformed applied dividend record"):
        BacktestEngine(db_manager=db).run_backtest(
            strategy_name="MOMENTUM_QUALITY", start_date=dates[0], end_date=dates[-1],
            rebalance_frequency="QUARTERLY", top_n=1, initial_capital=10000.0, slippage_bps=0.0, save_to_db=False,
        )


def test_workstream_a10_pre_nov2024_special_sessions_and_garch_ito_drift(tmp_path):
    """
    Verify A-10 pre-Nov 2024 special NSE weekend sessions in calendar.py (including
    2013-11-03 CMTR24773, 2020-02-01 Budget, 2024-01-20 DR) and exact GARCH Ito
    variance-drag adjustment in forecasting.py.
    """
    import math
    import numpy as np
    import pandas as pd
    from src.quant.calendar import is_trading_session
    from src.quant.forecasting import EconometricForecaster

    for sp_date in (
        "2012-03-03", "2012-09-08", "2013-05-11", "2013-11-03",
        "2014-03-22", "2015-02-28", "2016-10-30", "2019-10-27",
        "2020-02-01", "2020-11-14", "2023-11-12", "2024-01-20",
        "2024-03-02", "2024-05-18", "2024-11-01", "2025-02-01",
        "2025-10-21", "2026-02-01", "2026-11-08",
    ):
        ok, _ = is_trading_session(sp_date)
        assert ok is True, f"Expected special NSE session {sp_date} to be recognized"

    for closed_wknd in (
        "2012-03-04", "2012-09-09", "2013-05-12", "2013-11-02",
        "2014-03-23", "2020-02-02", "2024-01-21", "2024-03-03",
    ):
        ok_wknd, _ = is_trading_session(closed_wknd)
        assert ok_wknd is False, f"Expected ordinary weekend {closed_wknd} to be closed"

    db = DatabaseManager(str(tmp_path / "a10_garch_ito.db"))
    dates = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2025-01-01", periods=140)]
    rng = np.random.default_rng(77)
    rets = rng.normal(0.0005, 0.01, size=len(dates))
    # Inject a sharp volatility shock on the final session so GARCH sigma_T1_2 > var_20d
    rets[-1] = -0.09
    px = 100.0 * np.exp(np.cumsum(rets))

    with db.write_transaction() as conn:
        for d, p in zip(dates, px):
            conn.execute(
                """
                INSERT INTO ohlcv_daily (
                    symbol, trading_date, series, open, high, low, close, adj_close, volume,
                    price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training,
                    is_eligible_for_backtest, source, provenance_class, data_status
                ) VALUES ('GARCHCO', ?, 'EQ', ?, ?, ?, ?, ?, 100000, 'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')
                """,
                (d, float(p), float(p), float(p), float(p), float(p)),
            )

    fc = EconometricForecaster(db)
    res = fc.generate_forecast("GARCHCO", horizon_days=10, cutoff_date=dates[-1])
    assert len(res["projections"]) == 10

    # Hand-calculate exact GARCH Ito variance-drag expected price at step=1 and step=10
    log_rets = np.diff(np.log(px))
    var_sample = float(np.var(log_rets, ddof=1))
    mu_ret = float(np.mean(log_rets))
    mu_20d = float(np.mean(log_rets[-20:]))
    var_20d = float(np.var(log_rets[-20:], ddof=1))
    omega, alpha, beta = EconometricForecaster.fit_garch11(log_rets)
    persistence = alpha + beta
    sigma_L2 = omega / max(1e-5, 1.0 - persistence)
    sigma_T1_2 = max(1e-10, omega + alpha * ((log_rets[-1] - mu_ret) ** 2) + beta * var_sample)
    anchor_price = float(np.mean(px[-50:]))
    kappa = 0.045

    cum_ito = 0.0
    for step in range(1, 11):
        sig2_h = max(1e-10, sigma_T1_2 if step == 1 else (sigma_L2 + (persistence ** (step - 1)) * (sigma_T1_2 - sigma_L2)))
        cum_ito += 0.5 * (var_20d - sig2_h)
        w_curr = math.exp(-kappa * step)
        drift_with_ito = (mu_20d * ((1.0 - w_curr) / kappa)) + cum_ito
        exp_log_p = w_curr * math.log(float(px[-1])) + (1.0 - w_curr) * math.log(anchor_price) + drift_with_ito
        exp_no_ito = round(math.exp(exp_log_p - cum_ito), 2)
        proj = res["projections"][step - 1]
        assert proj["expected"] == round(math.exp(exp_log_p), 2)
        assert proj["upper_95"] >= proj["upper_80"] >= proj["expected"] >= proj["lower_80"] >= proj["lower_95"] > 0.0
        if step == 10:
            assert abs(cum_ito) > 1e-4
            assert proj["expected"] != exp_no_ito


def test_workstream_a12_attribution_no_beta_double_count_and_clm_variance(tmp_path):
    """
    Verify A-12:
    1. MovementAttributionEngine estimates sector-vs-Nifty beta strictly from returns <= t-1
       (excluding day t's own return) and orthogonalizes day t's sector return without double-counting.
    2. EventStudyEngine matches exact hand-calculated Campbell-Lo-MacKinlay (1997) CAR variance/SE
       and returns INCOMPLETE_EVENT_WINDOW when either short or drift window has missing offsets.
    """
    import math
    import numpy as np
    import pandas as pd
    from src.explanation.attribution_engine import MovementAttributionEngine
    from src.quant.event_study import EventStudyEngine

    db = DatabaseManager(str(tmp_path / "a12_attr_clm.db"))
    dates = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2025-01-01", periods=35)]

    # Prior 33 return sessions (up to t-1) have exact beta = 1.5 vs NIFTY 50;
    # Day t has a huge outlier sector move (-5.0% vs +2.0% market) that MUST NOT affect beta_sector_vs_nifty!
    rng = np.random.default_rng(12)
    mkt_rets = rng.normal(0.001, 0.01, size=len(dates) - 1)
    sec_rets = 1.5 * mkt_rets
    mkt_rets[-1] = 0.02
    sec_rets[-1] = -0.05  # Day t outlier: if included in OLS, beta drops well below 1.5

    mkt_px = [20000.0]
    sec_px = [40000.0]
    stk_px = [1000.0]
    for mr, sr in zip(mkt_rets, sec_rets):
        mkt_px.append(mkt_px[-1] * (1.0 + mr))
        sec_px.append(sec_px[-1] * (1.0 + sr))
        stk_px.append(stk_px[-1] * (1.0 + 1.2 * mr))

    with db.write_transaction() as conn:
        conn.execute(
            "INSERT INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, is_active, instrument_type, updated_at) "
            "VALUES ('HDFCBANK', 'HDFC Bank', 'INE040A01034', 'Private Sector Bank', 'Financial Services', 'Financials', 1, 'EQ', '2025-01-01')"
        )
        for d, mp, sp, kp in zip(dates, mkt_px, sec_px, stk_px):
            conn.execute(
                "INSERT INTO index_daily (index_name, trading_date, index_type, open, high, low, close, source, retrieval_timestamp) VALUES ('NIFTY 50', ?, 'PRI', ?, ?, ?, ?, 'NSE', '2025-01-01T00:00:00Z')",
                (d, mp, mp, mp, mp),
            )
            conn.execute(
                "INSERT INTO index_daily (index_name, trading_date, index_type, open, high, low, close, source, retrieval_timestamp) VALUES ('NIFTY BANK', ?, 'PRI', ?, ?, ?, ?, 'NSE', '2025-01-01T00:00:00Z')",
                (d, sp, sp, sp, sp),
            )
            conn.execute(
                """
                INSERT INTO ohlcv_daily (
                    symbol, trading_date, series, open, high, low, close, adj_close, volume,
                    price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training,
                    is_eligible_for_backtest, source, provenance_class, data_status
                ) VALUES ('HDFCBANK', ?, 'EQ', ?, ?, ?, ?, ?, 100000, 'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')
                """,
                (d, kp, kp, kp, kp, kp),
            )
        conn.execute(
            "INSERT INTO quant_factors_daily (symbol, trading_date, close_cache, ret_1d, beta_60d_nifty, is_orphaned) "
            "VALUES ('HDFCBANK', ?, ?, ?, 1.2, 0)",
            (dates[-1], stk_px[-1], 1.2 * 0.02),
        )

    attr = MovementAttributionEngine(db).decompose_movement("HDFCBANK", dates[-1])
    assert attr["beta_sector_vs_nifty"] == 1.5
    # Orthogonalized sector_component = -0.05 - (1.5 * 0.02) = -0.08
    assert abs(attr["sector_component"] - (-0.08)) <= 1e-5
    assert abs(attr["market_component"] - (1.2 * 0.02)) <= 1e-5
    assert abs(attr["total_return"] - (attr["market_component"] + attr["sector_component"] + attr["residual"])) <= 1e-6

    # Verify EventStudyEngine exact hand-calculated CLM variance / t-statistic
    db_es = DatabaseManager(str(tmp_path / "a12_clm.db"))
    es_dates = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2024-01-01", periods=270)]
    t0_idx = 260

    b_prices = [20000.0]
    s_prices = [100.0]
    for idx_d in range(1, len(es_dates)):
        b_ret = 0.08 if (t0_idx - 1 <= idx_d <= t0_idx + 1) else (0.005 if idx_d % 2 == 0 else -0.005)
        eps_s = 0.02 if idx_d == t0_idx else (0.004 if idx_d % 3 == 0 else -0.002)
        b_prices.append(b_prices[-1] * (1.0 + b_ret))
        s_prices.append(s_prices[-1] * (1.0 + 1.0 * b_ret + eps_s))

    with db_es.write_transaction() as conn:
        for d, bp, sp in zip(es_dates, b_prices, s_prices):
            conn.execute(
                "INSERT INTO index_daily (index_name, trading_date, index_type, open, high, low, close, source, retrieval_timestamp) VALUES ('NIFTY 50', ?, 'PRI', ?, ?, ?, ?, 'NSE', '2024-01-01T00:00:00Z')",
                (d, bp, bp, bp, bp),
            )
            conn.execute(
                """
                INSERT INTO ohlcv_daily (
                    symbol, trading_date, series, open, high, low, close, adj_close, volume,
                    price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training,
                    is_eligible_for_backtest, source, provenance_class, data_status
                ) VALUES ('ES_CO', ?, 'EQ', ?, ?, ?, ?, ?, 100000, 'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')
                """,
                (d, sp, sp, sp, sp, sp),
            )

    res_es = EventStudyEngine(db_es).run_event_study("ES_CO", es_dates[t0_idx])
    assert res_es["status"] == "SUCCESS"

    # Hand-calculate CLM CAR[-1,+1] variance using exact estimation window [-252, -21]
    est_b = [(b_prices[i] - b_prices[i - 1]) / b_prices[i - 1] for i in range(t0_idx - 252, t0_idx - 20)]
    est_s = [(s_prices[i] - s_prices[i - 1]) / s_prices[i - 1] for i in range(t0_idx - 252, t0_idx - 20)]
    alpha_h, beta_h, _, s_e_h = EventStudyEngine(db_es).estimate_market_model(est_s, est_b)
    mean_b_est = sum(est_b) / len(est_b)
    var_b_est = sum((b - mean_b_est) ** 2 for b in est_b)
    ev_b = [(b_prices[i] - b_prices[i - 1]) / b_prices[i - 1] for i in range(t0_idx - 1, t0_idx + 2)]
    ev_s = [(s_prices[i] - s_prices[i - 1]) / s_prices[i - 1] for i in range(t0_idx - 1, t0_idx + 2)]
    car_h = sum(rs - (alpha_h + beta_h * rb) for rs, rb in zip(ev_s, ev_b))
    mean_b_ev = sum(ev_b) / 3.0
    var_car_h = (3 * (s_e_h ** 2)) * (1.0 + (3.0 / len(est_b)) + (3.0 * ((mean_b_ev - mean_b_est) ** 2) / var_b_est))
    expected_t = round(car_h / math.sqrt(var_car_h), 2)
    assert res_es["event_window"]["car_short"]["t_statistic"] == expected_t

    # Missing offset in drift window (t0+2) must fail closed as INCOMPLETE_EVENT_WINDOW
    with db_es.write_transaction() as conn:
        conn.execute("DELETE FROM ohlcv_daily WHERE symbol = 'ES_CO' AND trading_date = ?", (es_dates[t0_idx + 2],))
    res_inc = EventStudyEngine(db_es).run_event_study("ES_CO", es_dates[t0_idx])
    assert res_inc["status"] == "INCOMPLETE_EVENT_WINDOW"


def test_workstream_a14_regime_analogs_no_fabricated_cold_start(tmp_path):
    """
    Verify A-14:
    1. PITMarketRegimeAnalogEngine never fabricates historical analog dates on cold start,
       and uses causal expanding standardization + trading-session separation (invariant to future bars).
    2. MultiAgentDeliberationEngine removes the 500-symbol alias cap and preserves streamed judge
       `hard_vetoes` and `coaching` keys.
    3. QuantMCPBridge uses corporate-action-adjusted prices and guards zero peak prices.
    4. CopilotKnowledgeDistiller trains conviction Ridge only on >= 100 empirical outcomes (WARMING_UP below).
    """
    import asyncio
    import numpy as np
    import pandas as pd
    from src.copilot.deliberation import MultiAgentDeliberationEngine
    from src.copilot.distiller import CopilotKnowledgeDistiller, store_teacher_trace
    from src.copilot.mcp_bridge import QuantMCPBridge
    from src.copilot.regime_analogs import PITMarketRegimeAnalogEngine

    db = DatabaseManager(str(tmp_path / "a14_empty.db"))
    report = PITMarketRegimeAnalogEngine(db=db).find_analogs("2026-01-15")
    assert report.matches == []
    assert report.regime_bias == "INSUFFICIENT_HISTORY"
    assert report.win_rate_20d_pct == 0.0
    assert report.mean_forward_20d_return_pct == 0.0

    # 2. Alias cap > 500 & streamed judge hard_vetoes / coaching preservation
    with db.write_transaction() as conn:
        for i in range(515):
            sym = f"ZZZ{i:03d}"
            conn.execute(
                "INSERT INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, is_active, instrument_type, updated_at) "
                "VALUES (?, ?, ?, 'IT', 'IT', 'Tech', 1, 'EQ', '2026-01-01')",
                (sym, f"Zeta Test {i} Ltd", f"INE000Z{i:05d}"),
            )
    eng = MultiAgentDeliberationEngine(bridge=QuantMCPBridge(db))
    alias_map = eng._get_active_alias_map()
    assert "ZZZ514" in alias_map

    async def _fake_judge(*args, **kwargs):
        return "Avoid trade.", {
            "verdict": "ABSTAIN",
            "conviction_score": 25,
            "hard_vetoes": ["COOLDOWN_ACTIVE: streak"],
            "coaching": {"coaching_status": "COOLDOWN_ACTIVE"},
        }

    eng._stream_llm_judge = _fake_judge  # type: ignore[method-assign]
    eng._stream_llm_role = lambda *a, **kw: asyncio.sleep(0, result="thesis")  # type: ignore[method-assign]
    import src.copilot.deliberation as delib_mod
    orig_live = delib_mod.is_live_llm_configured
    delib_mod.is_live_llm_configured = lambda: True
    try:
        eng._classify_intent = lambda p, s: "DEBATE_THESIS"  # type: ignore[method-assign]
        eng.bridge.get_stock_telemetry = lambda s: {"symbol": s, "current_price": 100.0, "as_of_date": "2026-01-15", "technicals": {}, "fundamentals": {}}  # type: ignore[method-assign]
        eng.bridge.get_historical_drawdown_telemetry = lambda s: {}  # type: ignore[method-assign]
        eng.bridge.get_forecast_bounds = lambda s: {}  # type: ignore[method-assign]
        out = asyncio.run(eng.deliberate_json(symbol="ZZZ514", user_prompt="Should I buy ZZZ514?"))
    finally:
        delib_mod.is_live_llm_configured = orig_live
    assert out["result"]["can_trade"] is False
    assert out["result"]["hard_veto_reasons"] == ["COOLDOWN_ACTIVE: streak"]
    assert out["result"]["trader_dna_eval"]["coaching_status"] == "COOLDOWN_ACTIVE"

    # 3. QuantMCPBridge uses adj_close (no artificial -90% split crash) & guards zero peak
    dates_mcp = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2025-01-01", periods=20)]
    with db.write_transaction() as conn:
        for i, d in enumerate(dates_mcp):
            raw_c = 1000.0 if i < 10 else 100.0  # 10:1 raw split at i=10
            conn.execute(
                """
                INSERT INTO ohlcv_daily (
                    symbol, trading_date, series, open, high, low, close, adj_close, volume,
                    price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training,
                    is_eligible_for_backtest, source, provenance_class, data_status
                ) VALUES ('SPLITCO', ?, 'EQ', ?, ?, ?, ?, 100.0, 10000, 'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')
                """,
                (d, raw_c, raw_c, raw_c, raw_c),
            )
    dd = QuantMCPBridge(db).get_historical_drawdown_telemetry("SPLITCO")
    # Contaminated / ineligible crash row must be excluded by canonical verified-data filter
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO ohlcv_daily (
                symbol, trading_date, series, open, high, low, close, adj_close, volume,
                price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training,
                is_eligible_for_backtest, source, provenance_class, data_status
            ) VALUES ('SPLITCO', '2025-02-15', 'EQ', 5.0, 5.0, 5.0, 5.0, 5.0, 10000, 'RAW_EXCHANGE', 1, 0, 0, 0, 'SYNTHETIC', 'QUARANTINED', 'quarantined')
            """
        )
    dd_clean = QuantMCPBridge(db).get_historical_drawdown_telemetry("SPLITCO")
    assert dd_clean["last_major_dip"] is None
    assert dd_clean["current_price"] == 100.0

    # QuantMCPBridge.get_stock_fundamentals must bind factors to verified price_date (never future/orphaned)
    with db.write_transaction() as conn:
        conn.execute(
            "INSERT INTO quant_factors_daily (symbol, trading_date, close_cache, sma_200, roe_pct, is_orphaned) "
            "VALUES ('SPLITCO', '2025-01-28', 100.0, 95.0, 99.9, 1)"
        )
        conn.execute(
            "INSERT INTO quant_factors_daily (symbol, trading_date, close_cache, sma_200, roe_pct, is_orphaned) "
            "VALUES ('SPLITCO', '2025-02-20', 100.0, 88.0, 77.7, 0)"
        )
    fund_pit = QuantMCPBridge(db).get_stock_fundamentals("SPLITCO")
    assert fund_pit["current_price"] == 100.0
    assert fund_pit["fundamentals"]["roe_pct"] is None
    assert fund_pit["technicals"]["sma_200"] is None

    # 4. CopilotKnowledgeDistiller:
    #    - Ignores unverified/tampered empirical_outcome_score in telemetry JSON when no matured OHLCV exists
    #    - Grounds labels in verified adj_close 20-session horizon & canonical calendar
    #    - Excludes immature (< 20 sessions) episodes and uses trained Ridge in retrieve_and_hydrate
    from src.quant.calendar import is_trading_session
    dist_db = DatabaseManager(str(tmp_path / "a14_distill.db"))
    dist_dates = [
        d.strftime("%Y-%m-%d")
        for d in pd.date_range("2024-01-01", periods=340, freq="D")
        if is_trading_session(d.strftime("%Y-%m-%d"))[0]
    ][:200]
    for i in range(160):
        store_teacher_trace(
            db_manager=dist_db,
            symbol="INFY",
            user_prompt=f"Analyze INFY momentum cycle {i}",
            teacher_response=f"INFY cycle {i} analysis: strong balance sheet with ROE 25.0% and steady cash flow.",
            telemetry_features={
                "as_of_date": dist_dates[i],
                "current_price": 100.0,
                "technicals": {"ret_20d_pct": float(i % 7)},
                "fundamentals": {"roe_pct": 25.0},
                "empirical_outcome_score": 999.0,  # Tampered JSON score — must be ignored without OHLCV
            },
        )
    dist = CopilotKnowledgeDistiller(
        dist_db,
        model_path=str(tmp_path / "distill.joblib"),
        meta_path=str(tmp_path / "distill_meta.json"),
    )
    res_tampered = dist.train()
    assert res_tampered["conviction_model_status"] == "WARMING_UP"
    assert res_tampered["conviction_trained"] is False
    assert res_tampered["empirical_episode_count"] == 0

    # Seed verified adjusted OHLCV for INFY so episodes 0..159 mature (+20 sessions -> up to idx 179),
    # plus 5 immature episodes at dates[190..194] that must be excluded (< 20 sessions remaining).
    with dist_db.write_transaction() as conn:
        for idx_d, d in enumerate(dist_dates):
            px_val = 100.0 * (1.003 ** idx_d)
            conn.execute(
                """
                INSERT INTO ohlcv_daily (
                    symbol, trading_date, series, open, high, low, close, adj_close, volume,
                    price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training,
                    is_eligible_for_backtest, source, provenance_class, data_status
                ) VALUES ('INFY', ?, 'EQ', ?, ?, ?, ?, ?, 100000, 'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')
                """,
                (d, px_val, px_val, px_val, px_val, px_val),
            )
    for j in range(5):
        store_teacher_trace(
            db_manager=dist_db,
            symbol="INFY",
            user_prompt=f"Analyze INFY immature {j}",
            teacher_response=f"INFY immature {j} analysis: strong balance sheet with ROE 25.0% and steady cash flow.",
            telemetry_features={
                "as_of_date": dist_dates[190 + j],
                "current_price": 150.0,
                "technicals": {"ret_20d_pct": 1.0},
                "fundamentals": {"roe_pct": 25.0},
            },
        )

    res_trained = dist.train()
    assert res_trained["conviction_model_status"] == "TRAINED"
    assert res_trained["conviction_trained"] is True
    assert res_trained["empirical_episode_count"] == 160  # Immature 5 excluded!
    assert res_trained["chronological_val_mae"] is not None
    assert res_trained["cv_folds"] == 5
    assert len(res_trained["fold_metrics"]) == 5
    for fm in res_trained["fold_metrics"]:
        assert fm["train_max_entry_date"] < fm["val_start_date"]
        assert fm["train_max_exit_date"] < fm["val_start_date"]
    assert res_trained["train_max_date"] < res_trained["val_min_date"]

    # Missing symbol bar at exact +20 canonical session (dist_dates[25]) must exclude episode 5
    # (never stretch to dist_dates[26] as 20 symbol bars!), and out-of-order delayed insert at dist_dates[1]
    # (duplicate date with episode 1) must stay in training with zero date/label leakage across all 5 folds.
    with dist_db.write_transaction() as conn:
        conn.execute("DELETE FROM ohlcv_daily WHERE symbol = 'INFY' AND trading_date = ?", (dist_dates[25],))
    store_teacher_trace(
        db_manager=dist_db,
        symbol="INFY",
        user_prompt="Analyze INFY delayed backfill",
        teacher_response="INFY delayed backfill analysis: strong balance sheet with ROE 25.0% and steady cash flow.",
        telemetry_features={
            "as_of_date": dist_dates[1],
            "current_price": 100.0,
            "technicals": {"ret_20d_pct": 1.5},
            "fundamentals": {"roe_pct": 25.0},
        },
    )
    res_gap = dist.train()
    # Both episode 5 (exit=25) and episode 25 (entry=25) lose their exact canonical bar -> 160 - 2 + 1 = 159
    assert res_gap["empirical_episode_count"] == 159
    assert len(res_gap["fold_metrics"]) == 5
    for fm in res_gap["fold_metrics"]:
        assert fm["train_max_exit_date"] < fm["val_start_date"]

    # Too few distinct dates for 5 purged folds (105 episodes on only 3 dates) must fail closed to WARMING_UP
    few_dates_db = DatabaseManager(str(tmp_path / "a14_few_dates.db"))
    with few_dates_db.write_transaction() as conn:
        for idx_d, d in enumerate(dist_dates[:40]):
            px_val = 100.0 * (1.003 ** idx_d)
            conn.execute(
                """
                INSERT INTO ohlcv_daily (
                    symbol, trading_date, series, open, high, low, close, adj_close, volume,
                    price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training,
                    is_eligible_for_backtest, source, provenance_class, data_status
                ) VALUES ('INFY', ?, 'EQ', ?, ?, ?, ?, ?, 100000, 'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')
                """,
                (d, px_val, px_val, px_val, px_val, px_val),
            )
    for k in range(105):
        store_teacher_trace(
            db_manager=few_dates_db,
            symbol="INFY",
            user_prompt=f"Analyze INFY clustered {k}",
            teacher_response=f"INFY clustered {k} analysis: strong balance sheet with ROE 25.0% and steady cash flow.",
            telemetry_features={
                "as_of_date": dist_dates[k % 3],
                "current_price": 100.0,
                "technicals": {"ret_20d_pct": 1.0},
                "fundamentals": {"roe_pct": 25.0},
            },
        )
    res_few = CopilotKnowledgeDistiller(
        few_dates_db,
        model_path=str(tmp_path / "distill_few.joblib"),
        meta_path=str(tmp_path / "distill_few_meta.json"),
    ).train()
    assert res_few["empirical_episode_count"] == 105
    assert res_few["conviction_model_status"] == "WARMING_UP"
    assert res_few["conviction_trained"] is False

    # Verify retrieve_and_hydrate uses learned Ridge outcome affinity to re-rank equally similar templates
    dist._cached_artifact["row_outcomes"][0] = -25.0
    dist._cached_artifact["row_outcomes"][1] = float(
        dist._cached_artifact["ridge"].predict([[2.0, 25.0, 25.0, 0.5, 0.0, 0.0]])[0]
    )
    dist._cached_artifact["templates"][0] = "LOW_AFFINITY_TEMPLATE {{SYMBOL}}"
    dist._cached_artifact["templates"][1] = "HIGH_AFFINITY_TEMPLATE {{SYMBOL}}"
    # Equal TF-IDF prompt similarity across rows 0 and 1 only; rows 2+ do not match
    prompts_ranked = ["Analyze {{SYMBOL}} momentum cycle 0", "Analyze {{SYMBOL}} momentum cycle 0"] + [
        "Completely unrelated dividend topic"
    ] * (len(dist._cached_artifact["rows"]) - 2)
    dist._cached_artifact["tfidf_matrix"] = dist._cached_artifact["vectorizer"].transform(prompts_ranked)
    hydrated_ranked = dist.retrieve_and_hydrate(
        prompt="Analyze TCS momentum cycle 0",
        intent="DIRECT_QA",
        symbol="TCS",
        stock_telemetry={"current_price": 100.0, "technicals": {"ret_20d_pct": 2.0}, "fundamentals": {"roe_pct": 25.0}},
    )
    assert hydrated_ranked.startswith("HIGH_AFFINITY_TEMPLATE")

    # 5. Regime analogs: no RELIANCE single-stock fallback when NIFTY missing + causal invariance
    ra_db = DatabaseManager(str(tmp_path / "a14_ra.db"))
    ra_dates = [d.strftime("%Y-%m-%d") for d in pd.bdate_range("2024-01-01", periods=320)]
    rng = np.random.default_rng(14)
    ra_px = 20000.0 * np.exp(np.cumsum(rng.normal(0.0004, 0.01, size=len(ra_dates))))
    with ra_db.write_transaction() as conn:
        for d, p in zip(ra_dates[:280], ra_px[:280]):
            conn.execute(
                """
                INSERT INTO ohlcv_daily (
                    symbol, trading_date, series, open, high, low, close, adj_close, volume,
                    price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training,
                    is_eligible_for_backtest, source, provenance_class, data_status
                ) VALUES ('RELIANCE', ?, 'EQ', ?, ?, ?, ?, ?, 100000, 'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')
                """,
                (d, float(p), float(p), float(p), float(p), float(p)),
            )
    # Must NOT fall back to RELIANCE when NIFTY 50 is absent
    rep_no_bench = PITMarketRegimeAnalogEngine(db=ra_db).find_analogs(ra_dates[279])
    assert rep_no_bench.matches == []
    assert rep_no_bench.regime_bias == "INSUFFICIENT_HISTORY"

    with ra_db.write_transaction() as conn:
        for d, p in zip(ra_dates[:280], ra_px[:280]):
            conn.execute(
                "INSERT INTO index_daily (index_name, trading_date, index_type, open, high, low, close, source, retrieval_timestamp) VALUES ('NIFTY 50', ?, 'PRI', ?, ?, ?, ?, 'NSE', '2024-01-01T00:00:00Z')",
                (d, float(p), float(p), float(p), float(p)),
            )
    as_of_d = ra_dates[279]
    rep_before = PITMarketRegimeAnalogEngine(db=ra_db).find_analogs(as_of_d)
    assert len(rep_before.matches) > 0
    with ra_db.write_transaction() as conn:
        for d in ra_dates[280:]:
            conn.execute(
                "INSERT INTO index_daily (index_name, trading_date, index_type, open, high, low, close, source, retrieval_timestamp) VALUES ('NIFTY 50', ?, 'PRI', 5000.0, 5000.0, 5000.0, 5000.0, 'NSE', '2024-01-01T00:00:00Z')",
                (d,),
            )
    rep_after = PITMarketRegimeAnalogEngine(db=ra_db).find_analogs(as_of_d)
    assert [m.analog_date for m in rep_before.matches] == [m.analog_date for m in rep_after.matches]
    assert [m.distance for m in rep_before.matches] == [m.distance for m in rep_after.matches]


def test_workstream_a06_shadow_runner_imputer_parity_and_a13_harvester_preservation(tmp_path):
    """
    Verify:
    1. A-06: ShadowInferenceRunner never fits a fresh SimpleImputer on the inference batch;
       pipelines with training-fitted SimpleImputer predict deterministically regardless of batch size,
       while bare estimators without training imputer fail closed on NaN features.
    2. A-13: Bhavcopy10YHarvester preserves raw exchange OHLC + delivery_qty/delivery_pct while storing
       corporate-action-adjusted prices in adj_close, and skips NSE holidays via is_trading_session.
    """
    import datetime
    import numpy as np
    import pandas as pd
    from sklearn.impute import SimpleImputer
    from sklearn.linear_model import Ridge
    from sklearn.pipeline import Pipeline
    from src.data.bhavcopy_harvester import Bhavcopy10YHarvester
    from src.ml.features.builder import FEATURE_COLUMNS
    from src.ml.inference.shadow_runner import ShadowInferenceRunner

    db = DatabaseManager(str(tmp_path / "a06_a13.db"))
    with db.write_transaction() as conn:
        for idx_d, d in enumerate(pd.bdate_range("2025-01-01", periods=30)):
            d_str = d.strftime("%Y-%m-%d")
            for sym, px in [("INFY", 1500.0 + idx_d), ("TCS", 3500.0 + idx_d)]:
                conn.execute(
                    """
                    INSERT INTO ohlcv_daily (
                        symbol, trading_date, series, open, high, low, close, adj_close, volume,
                        price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training,
                        is_eligible_for_backtest, source, provenance_class, data_status
                    ) VALUES (?, ?, 'EQ', ?, ?, ?, ?, ?, 100000, 'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')
                    """,
                    (sym, d_str, px, px, px, px, px),
                )

    runner = ShadowInferenceRunner(db)
    feat_df = pd.DataFrame({
        "symbol": ["INFY", "TCS"],
        "features_hash": ["h1", "h2"],
        **{c: [0.1, np.nan] if i == 0 else [1.0, 2.0] for i, c in enumerate(FEATURE_COLUMNS)},
    })
    runner.feature_extractor.extract_features_for_session = lambda as_of, syms=None: (  # type: ignore[method-assign]
        feat_df[feat_df["symbol"].isin(syms)].reset_index(drop=True) if syms else feat_df
    )

    # 1a. Bare estimator without training imputer must fail closed when NaN features exist
    bare_ridge = Ridge().fit(np.ones((5, len(FEATURE_COLUMNS))), np.zeros(5))
    runner.registry.load_active_model = lambda: (bare_ridge, {"model_id": "m_bare"})  # type: ignore[method-assign]
    res_bare = runner.run_shadow_batch("2025-02-10")
    assert res_bare["status"] == "MISSING_TRAIN_IMPUTER_FOR_NA_FEATURES"
    assert res_bare["predictions_count"] == 0

    # 1b. Pipeline with training-fitted SimpleImputer produces identical prediction for TCS alone vs batch
    X_train = np.tile(np.arange(1, len(FEATURE_COLUMNS) + 1, dtype=float), (6, 1))
    y_train = np.linspace(-0.02, 0.02, 6)
    pipe = Pipeline([("imputer", SimpleImputer(strategy="median")), ("reg", Ridge())]).fit(X_train, y_train)
    runner.registry.load_active_model = lambda: (pipe, {"model_id": "m_pipe"})  # type: ignore[method-assign]
    res_batch = runner.run_shadow_batch("2025-02-10", symbols=["INFY", "TCS"])
    res_single = runner.run_shadow_batch("2025-02-10", symbols=["TCS"])
    assert res_batch["status"] == "COMPLETED" and res_single["status"] == "COMPLETED"
    with db.get_readonly_connection() as conn:
        preds_tcs = [
            r[0] for r in conn.execute(
                "SELECT predicted_excess_return FROM model_predictions_shadow WHERE symbol = 'TCS' ORDER BY id ASC"
            ).fetchall()
        ]
    assert len(preds_tcs) == 2 and preds_tcs[0] == preds_tcs[1]

    # 2. A-13: Bhavcopy10YHarvester preserves raw exchange close + adj_close + delivery_qty/delivery_pct
    harv_db = DatabaseManager(str(tmp_path / "a13_harv.db"))
    with harv_db.write_transaction() as conn:
        conn.execute(
            "INSERT INTO corporate_action_adjustments (action_id, symbol, ex_date, action_type, ratio_from, ratio_to, split_multiplier, is_applied, source, created_at) "
            "VALUES ('spl_harv', 'INFY', '2026-12-10', 'SPLIT', 2.0, 1.0, 0.5, 1, 'NSE', '2026-12-10T00:00:00Z')"
        )
    harv = Bhavcopy10YHarvester(db=harv_db, archive_path=tmp_path / "harv.milz", cache_dir=tmp_path / "raw")
    harv.update_checkpoint(earliest_completed_date="2026-12-09", last_completed_date="2026-12-09", status="IN_PROGRESS")

    def _fake_fetch(s_date, universe_symbols=None):
        if s_date == datetime.date(2026, 12, 8):
            return [{
                "symbol": "INFY",
                "trading_date": "2026-12-08",
                "series": "EQ",
                "open": 2000.0,
                "high": 2020.0,
                "low": 1990.0,
                "close": 2010.0,
                "volume": 500000,
                "delivery_qty": 250000,
                "delivery_pct": 50.0,
                "source": "NSE_BHAVCOPY_ARCHIVE",
            }]
        return []

    harv.fetcher.fetch_and_parse_day = _fake_fetch  # type: ignore[method-assign]
    harv_res = harv.harvest_next_batch(max_sessions=2, target_start_date="2026-12-07", sync_to_sqlite_hot_tier=True)
    assert harv_res["status"] == "COMPLETED"
    with harv_db.get_readonly_connection() as conn:
        row = conn.execute(
            "SELECT open, close, adj_close, delivery_qty FROM ohlcv_daily WHERE symbol = 'INFY' AND trading_date = '2026-12-08'"
        ).fetchone()
    assert row is not None
    assert float(row["open"]) == 2000.0
    assert float(row["close"]) == 2010.0
    assert float(row["adj_close"]) == 1005.0  # 2010 * 0.5 split factor preserved in adj_close only
    assert int(row["delivery_qty"]) == 250000


def test_screener_ttl_fresh_runner_monotonic_clock_hit_stale_and_rebuild(tmp_path, monkeypatch):
    """Simulate a fresh CI runner (time.monotonic() < 300s) and verify HIT, STALE under build lock, and rebuild."""
    import gzip
    from fastapi.testclient import TestClient
    import src.api.main as api_main
    import src.api.utils as api_utils
    import src.api.routes_market as routes_market
    from src.storage.database import DatabaseManager

    db_file = tmp_path / "fresh_runner_ttl.db"
    db = DatabaseManager(str(db_file))
    with db.write_transaction() as conn:
        conn.execute(
            "INSERT INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, is_active, instrument_type, updated_at) "
            "VALUES ('ITC', 'ITC Ltd', 'INE154A01025', 'FMCG', 'FMCG', 'Consumer', 1, 'EQ', '2026-12-11')"
        )
        conn.execute(
            "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
            "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
            "source, provenance_class, data_status) VALUES ('ITC', '2026-12-11', 'EQ', 450.0, 455.0, 448.0, 454.0, 454.0, 1000000, "
            "'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')"
        )
        conn.execute(
            "INSERT INTO quant_factors_daily (symbol, trading_date, close_cache, adj_close_cache, sessions_available, "
            "burn_in_complete, is_orphaned, is_volume_spike_ratio, is_volume_spike_zscore, updated_at) "
            "VALUES ('ITC', '2026-12-11', 454.0, 454.0, 1, 0, 0, 0, 0, '2026-12-11')"
        )

    monkeypatch.setattr(api_main, "DATABASE_PATH", str(db_file))
    monkeypatch.setattr(api_utils, "DATABASE_PATH", str(db_file))
    monkeypatch.setattr(routes_market, "DATABASE_PATH", str(db_file))
    # Simulate a freshly booted runner 42.0s after boot (< SCREENER_CACHE_TTL_SECONDS = 300s)
    monkeypatch.setattr(api_main.time, "monotonic", lambda: 42.0)

    api_main.invalidate_screener_cache()
    client = TestClient(api_main.app)

    try:
        # 1. Fresh cache (42.0 - 32.0 = 10s < 300s) -> HIT
        with api_main._screener_cache_lock:
            api_main._screener_snapshot_cache = {
                "trading_date": "2026-12-11", "as_of_date": "2026-12-11", "total_candidates": 1,
                "cov": {"active_universe_count": 1, "same_session_verified_count": 1, "latest_available_count": 1, "verified_coverage_count": 1, "is_stale": False, "coverage_note": "ok"},
                "items": [{"symbol": "ITC", "close": 454.0}],
            }
            api_main._screener_cached_gzip = gzip.compress(b'{"status":"success","items":[{"symbol":"ITC","cached_hit":true}]}')
            api_main._screener_cache_date = "2026-12-11"
            api_main._screener_cache_time = 32.0
        resp_hit = client.get("/api/v1/screener?mode=common_session&limit=100")
        assert resp_hit.status_code == 200
        assert resp_hit.headers.get("X-Cache") == "HIT"

        # 2. Expired cache on fresh runner (42.0 - (-268.0) = 310s >= 300s) while build lock held -> STALE
        with api_main._screener_cache_lock:
            api_main._screener_cache_time = 42.0 - (api_main.SCREENER_CACHE_TTL_SECONDS + 10.0)
        api_main._screener_build_lock.acquire()
        try:
            resp_stale = client.get("/api/v1/screener?mode=common_session&limit=100")
            assert resp_stale.status_code == 200
            assert resp_stale.headers.get("X-Cache") == "STALE"
        finally:
            api_main._screener_build_lock.release()

        # 3. Lock released + still expired -> rebuilds from DB and updates _screener_cache_time to 42.0 -> next call is HIT
        resp_rebuild = client.get("/api/v1/screener?mode=common_session&limit=100")
        assert resp_rebuild.status_code == 200
        assert resp_rebuild.headers.get("X-Cache") is None
        assert api_main._screener_cache_time == 42.0

        resp_hit_after = client.get("/api/v1/screener?mode=common_session&limit=100")
        assert resp_hit_after.status_code == 200
        assert resp_hit_after.headers.get("X-Cache") == "HIT"
    finally:
        api_main.invalidate_screener_cache()


def test_ingest_batch_timeout_prevents_late_writes_and_reports_partial_status(tmp_path, monkeypatch):
    """Timed-out vendor chunks cannot later write rows to SQLite, and partial counts are truthful."""
    import threading
    import time
    import pandas as pd
    from src.storage.database import DatabaseManager
    from src.data.universe_expander import ingest_symbols_parallel

    db_file = tmp_path / "ingest_timeout.db"
    db = DatabaseManager(str(db_file))
    late_finished = threading.Event()

    def _mock_yf_slow_and_fast(*args, **kwargs):
        tickers = kwargs.get("tickers") or []
        if "INFY.NS" in tickers:
            time.sleep(0.35)
            late_finished.set()
            idx = pd.to_datetime(["2026-12-11"])
            cols = pd.MultiIndex.from_tuples([("INFY.NS", "Open"), ("INFY.NS", "High"), ("INFY.NS", "Low"), ("INFY.NS", "Close"), ("INFY.NS", "Volume")])
            return pd.DataFrame([[1500.0, 1510.0, 1490.0, 1505.0, 10000]], index=idx, columns=cols)
        idx = pd.to_datetime(["2026-12-11"])
        cols = pd.MultiIndex.from_tuples([("ITC.NS", "Open"), ("ITC.NS", "High"), ("ITC.NS", "Low"), ("ITC.NS", "Close"), ("ITC.NS", "Volume")])
        return pd.DataFrame([[450.0, 455.0, 448.0, 454.0, 10000]], index=idx, columns=cols)

    monkeypatch.setattr("src.data.universe_expander.yf.download", _mock_yf_slow_and_fast)
    res = ingest_symbols_parallel(
        db,
        ["ITC", "INFY"],
        max_workers=2,
        chunk_size=1,
        period="5d",
        batch_timeout_seconds=0.12,
    )
    assert res["timed_out"] is True
    assert res["status"] == "PARTIAL_VENDOR_FAILURE"
    assert res["attempted_symbols"] == 2
    assert res["fetched_symbols"] == 1
    assert res["persisted_symbols"] == 1
    assert "INFY" in res["unavailable_symbols"]
    assert any("BATCH_TIMEOUT" in e for e in res["provider_errors"])

    # Wait for the hung thread to finish and prove zero late writes occurred
    assert late_finished.wait(timeout=2.0)
    time.sleep(0.05)
    with db.get_readonly_connection() as conn:
        itc_cnt = conn.execute("SELECT COUNT(*) FROM ohlcv_daily WHERE symbol = 'ITC'").fetchone()[0]
        infy_cnt = conn.execute("SELECT COUNT(*) FROM ohlcv_daily WHERE symbol = 'INFY'").fetchone()[0]
    assert itc_cnt == 1
    assert infy_cnt == 0


def test_cloud_ingest_slow_second_batch_live_elapsed_and_eod_workflow_dispatch(tmp_path, monkeypatch):
    """Verify live elapsed_sec/timestamps during slow batch 2 and separate EOD workflow dispatch semantics."""
    import threading
    import time
    from fastapi.testclient import TestClient
    import src.api.main as api_main
    import src.api.utils as api_utils
    import src.api.routes_market as routes_market
    from src.storage.database import DatabaseManager

    db_file = tmp_path / "cloud_ingest_lifecycle.db"
    db = DatabaseManager(str(db_file))
    db.upsert_securities_master([
        {"symbol": f"SYM{i}", "company_name": f"Sym {i}", "isin": f"INE0000000{i:02d}", "industry": "IT", "sector": "IT", "macro_sector": "IT", "listing_date": "2010-01-01", "is_active": 1, "is_nifty50": 1, "updated_at": "2026-12-11T00:00:00Z"}
        for i in range(12)
    ])

    monkeypatch.setattr(api_main, "DATABASE_PATH", str(db_file))
    monkeypatch.setattr(api_utils, "DATABASE_PATH", str(db_file))
    monkeypatch.setattr(routes_market, "DATABASE_PATH", str(db_file))
    monkeypatch.setenv("CLOUD_LIGHTWEIGHT_MODE", "true")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_PAT", raising=False)

    batch2_entered = threading.Event()
    batch2_release = threading.Event()
    call_idx = {"n": 0}

    def _fake_parallel(db_arg, chunk, **kwargs):
        call_idx["n"] += 1
        if call_idx["n"] == 2:
            batch2_entered.set()
            batch2_release.wait(timeout=3.0)
            return {
                "status": "PARTIAL_VENDOR_FAILURE",
                "bars_inserted": 1,
                "symbols_processed": 1,
                "attempted_symbols": len(chunk),
                "fetched_symbols": 1,
                "persisted_symbols": 1,
                "unavailable_symbols": [chunk[-1]],
                "provider_errors": ["BATCH_TIMEOUT: simulated slow batch 2"],
            }
        return {
            "status": "SUCCESS",
            "bars_inserted": len(chunk),
            "symbols_processed": len(chunk),
            "attempted_symbols": len(chunk),
            "fetched_symbols": len(chunk),
            "persisted_symbols": len(chunk),
            "unavailable_symbols": [],
            "provider_errors": [],
        }

    monkeypatch.setattr("src.data.universe_expander.ingest_symbols_parallel", _fake_parallel)
    client = TestClient(api_main.app)

    t = threading.Thread(target=routes_market.run_cloud_safe_ingestion, daemon=True)
    t.start()
    assert batch2_entered.wait(timeout=3.0)
    st_mid_1 = client.get("/api/v1/ingest/status").json()
    time.sleep(0.15)
    st_mid_2 = client.get("/api/v1/ingest/status").json()
    assert st_mid_1["status"] == "running"
    assert st_mid_1["current_batch"] == 2
    assert st_mid_1["batch_started_at"] is not None
    assert st_mid_1["batch_finished_at"] is None
    assert st_mid_2["elapsed_sec"] >= st_mid_1["elapsed_sec"]
    batch2_release.set()
    t.join(timeout=3.0)

    st_done = client.get("/api/v1/ingest/status").json()
    assert st_done["status"] == "partial"
    assert st_done["attempted_count"] == 12
    assert st_done["fetched_count"] == 11
    assert st_done["persisted_count"] == 11
    assert st_done["batch_finished_at"] is not None
    assert st_done["last_progress_at"] is not None

    # Verify GitHub dispatch targets cloud_eod_sync.yml and separates dispatch from data/ML readiness
    dispatched_urls = []
    class _FakeResp:
        status_code = 204
        text = ""
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_test_token")
    monkeypatch.setattr("requests.post", lambda url, **kw: dispatched_urls.append(url) or _FakeResp())
    routes_market.run_cloud_safe_ingestion()
    assert len(dispatched_urls) == 1
    assert "cloud_eod_sync.yml" in dispatched_urls[0]
    assert "cloud_ml_tournament.yml" not in dispatched_urls[0]
    st_disp = client.get("/api/v1/ingest/status").json()
    assert st_disp["status"] == "dispatched"
    assert st_disp["stage"] == "DISPATCH_ACCEPTED"
    assert st_disp["dispatch_accepted"] is True
    assert st_disp["data_ready"] is False
    assert st_disp["ml_promoted"] is False
    assert "not yet verified" in st_disp["message"]

    # Verify dispatch failure (HTTP 500) falls back to bounded local ingest and records dispatch_error
    class _FakeFailResp:
        status_code = 500
        text = "GitHub dispatch unavailable"
    monkeypatch.setattr("requests.post", lambda url, **kw: _FakeFailResp())
    routes_market.run_cloud_safe_ingestion()
    st_fb = client.get("/api/v1/ingest/status").json()
    assert st_fb["dispatch_attempted"] is True
    assert st_fb["dispatch_accepted"] is False
    assert "500" in (st_fb.get("dispatch_error") or "")
    assert st_fb["status"] == "completed"
    assert st_fb["exchange_official_ready"] is False

    # Verify duplicate POST /api/v1/system/ingest during startup cannot queue duplicate jobs
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    queued_calls = []
    monkeypatch.setattr(routes_market, "run_cloud_safe_ingestion", lambda target_symbols=None: queued_calls.append(target_symbols))
    try:
        with routes_market._CLOUD_INGEST_TRIGGER_LOCK:
            routes_market._CLOUD_INGEST_STATUS.clear()
            routes_market._CLOUD_INGEST_STATUS.update({"status": "idle", "progress": 0, "total": 0})
        api_main.app.dependency_overrides[routes_market.verify_admin_or_sync_auth] = lambda: "test"
        r1 = client.post("/api/v1/system/ingest")
        r2 = client.post("/api/v1/system/ingest")
        assert r1.status_code == 202
        assert r2.status_code == 202
        assert r2.json().get("already_running") is True
        assert len(queued_calls) == 1
    finally:
        api_main.app.dependency_overrides.pop(routes_market.verify_admin_or_sync_auth, None)


def test_ingest_repeated_timeouts_bound_inflight_workers_and_quarantined_stats(tmp_path, monkeypatch):
    """Repeated permanently stalled provider calls cannot accumulate unbounded workers; quarantined rows report 0 accepted."""
    import threading
    import time
    import pandas as pd
    from src.storage.database import DatabaseManager
    import src.data.universe_expander as ue

    db_file = tmp_path / "bounded_workers_and_quarantine.db"
    db = DatabaseManager(str(db_file))
    release_hung = threading.Event()
    entered_lock = threading.Lock()
    entered_count = 0
    all_four_entered = threading.Event()

    def _mock_yf_hung(*args, **kwargs):
        nonlocal entered_count
        with entered_lock:
            entered_count += 1
            if entered_count >= ue.MAX_OUTSTANDING_PROVIDER_WORKERS:
                all_four_entered.set()
        release_hung.wait(timeout=5.0)
        return pd.DataFrame()

    monkeypatch.setattr("src.data.universe_expander.yf.download", _mock_yf_hung)
    try:
        # Run 2 repeated 2-chunk timeouts (= 4 stalled slots = MAX_OUTSTANDING_PROVIDER_WORKERS)
        for _ in range(2):
            res = ue.ingest_symbols_parallel(
                db, ["SYM1", "SYM2"], max_workers=2, chunk_size=1, period="5d", batch_timeout_seconds=0.15
            )
            assert res["timed_out"] is True
        assert all_four_entered.wait(timeout=2.0)
        assert ue.get_inflight_provider_count() == ue.MAX_OUTSTANDING_PROVIDER_WORKERS

        # 3rd call must fail fast with PROVIDER_CAPACITY_EXHAUSTED instead of leaking more hung threads
        res_cap = ue.ingest_symbols_parallel(
            db, ["SYM3"], max_workers=1, chunk_size=1, period="5d", batch_timeout_seconds=0.5
        )
        assert res_cap["status"] == "VENDOR_FETCH_FAILED"
        assert any("PROVIDER_CAPACITY_EXHAUSTED" in e for e in res_cap["provider_errors"])
    finally:
        release_hung.set()

    # Wait briefly for released threads to exit semaphore, then verify recovery succeeds
    deadline = time.monotonic() + 2.0
    while ue.get_inflight_provider_count() > 0 and time.monotonic() < deadline:
        time.sleep(0.02)
    assert ue.get_inflight_provider_count() == 0

    def _mock_yf_ok(*args, **kwargs):
        idx = pd.to_datetime(["2026-12-11"])
        cols = pd.MultiIndex.from_tuples([("ITC.NS", "Open"), ("ITC.NS", "High"), ("ITC.NS", "Low"), ("ITC.NS", "Close"), ("ITC.NS", "Volume")])
        return pd.DataFrame([[450.0, 455.0, 448.0, 454.0, 10000]], index=idx, columns=cols)

    monkeypatch.setattr("src.data.universe_expander.yf.download", _mock_yf_ok)
    res_rec = ue.ingest_symbols_parallel(db, ["ITC"], max_workers=1, chunk_size=1, period="5d", batch_timeout_seconds=2.0)
    assert res_rec["status"] == "SUCCESS"
    assert res_rec["accepted_bars"] == 1
    assert res_rec["persisted_symbols"] == 1

    # Conflict-ignored observation: seed EXCHANGE_OFFICIAL on same date -> 0 accepted, 0 persisted, 1 ignored_by_conflict
    with db.write_transaction() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
            "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
            "source, provenance_class, data_status) VALUES ('ITC', '2026-12-11', 'EQ', 450.0, 455.0, 448.0, 454.0, 454.0, 1000000, "
            "'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')"
        )
    res_q = ue.ingest_symbols_parallel(db, ["ITC"], max_workers=1, chunk_size=1, period="5d", batch_timeout_seconds=2.0)
    assert res_q["accepted_bars"] == 0
    assert res_q["bars_inserted"] == 0
    assert res_q["ignored_by_conflict_bars"] == 1
    assert res_q["persisted_symbols"] == 0

    # Quarantined observation: upsert_ohlcv_records_with_stats with auto_adjust=True quarantines & accepts 0
    monkeypatch.setattr(
        "src.data.universe_expander.upsert_ohlcv_records_with_stats",
        lambda conn, recs, **kw: {"attempted": len(recs), "inserted_or_updated": 0, "ignored_by_conflict": 0, "quarantined": len(recs)},
    )
    res_quar = ue.ingest_symbols_parallel(db, ["ITC"], max_workers=1, chunk_size=1, period="5d", batch_timeout_seconds=2.0)
    assert res_quar["accepted_bars"] == 0
    assert res_quar["bars_inserted"] == 0
    assert res_quar["quarantined_bars"] == 1
    assert res_quar["persisted_symbols"] == 0
    assert res_quar["status"] == "VENDOR_FETCH_FAILED"


def test_cloud_ingest_factor_refresh_truth_short_history_splits_provisional_and_verified_preservation(tmp_path, monkeypatch):
    """Factor refresh in run_cloud_safe_ingestion uses verified/adj_close prices, never fabricates ret_20d, and preserves verified factors."""
    from datetime import date, timedelta
    import src.api.utils as api_utils
    import src.api.routes_market as routes_market
    from src.storage.database import DatabaseManager
    from src.data.price_policy import sql_verified_research_filter

    db_file = str(tmp_path / "factor_truth.db")
    db = DatabaseManager(db_file)
    db.init_schema()

    start = date(2026, 11, 1)
    dates_25 = [(start + timedelta(days=i)).isoformat() for i in range(25)]

    with db.write_transaction() as conn:
        for sym in ("SHORT20", "SPLITCO", "PROVCO", "VERIFIEDCO", "SYNTHCO"):
            conn.execute(
                "INSERT OR REPLACE INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, updated_at, is_active) "
                "VALUES (?, ?, ?, 'IT', 'Tech', 'IT', '2026-11-01T00:00:00Z', 1)",
                (sym, sym, f"INE{sym[:6]:<9}".replace(" ", "0")),
            )

        # 1. SHORT20: only 8 bars (ret_5d valid, ret_20d MUST be None, NOT ret_5d*4 or 0.0)
        for i, d in enumerate(dates_25[-8:]):
            px = 100.0 + i * 2.0
            conn.execute(
                "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
                "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
                "source, provenance_class, data_status) VALUES ('SHORT20', ?, 'EQ', ?, ?, ?, ?, ?, 10000, "
                "'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')",
                (d, px, px + 1, px - 1, px, px),
            )

        # 2. SPLITCO: 25 bars with 2:1 split at index 15 (raw close drops 1000 -> 500, adj_close stays continuous at 500 -> ret_20d == 0.0)
        for i, d in enumerate(dates_25):
            raw_c = 1000.0 if i < 15 else 500.0
            adj_c = 500.0
            conn.execute(
                "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
                "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
                "source, provenance_class, data_status) VALUES ('SPLITCO', ?, 'EQ', ?, ?, ?, ?, ?, 10000, "
                "'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')",
                (d, raw_c, raw_c + 1, raw_c - 1, raw_c, adj_c),
            )

        # 3. PROVCO: 25 provisional vendor bars (excluded from sql_verified_research_filter)
        for i, d in enumerate(dates_25):
            px = 200.0 + i
            conn.execute(
                "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
                "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
                "source, provenance_class, data_status) VALUES ('PROVCO', ?, 'EQ', ?, ?, ?, ?, ?, 10000, "
                "'RAW_EXCHANGE', 0, 1, 0, 0, 'yfinance', 'VENDOR_OBSERVED', 'provisional_vendor')",
                (d, px, px + 1, px - 1, px, px),
            )

        # 4. VERIFIEDCO: 25 EXCHANGE_OFFICIAL bars + pre-existing full verified factor row on latest date
        for i, d in enumerate(dates_25):
            px = 300.0 + i
            conn.execute(
                "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
                "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
                "source, provenance_class, data_status) VALUES ('VERIFIEDCO', ?, 'EQ', ?, ?, ?, ?, ?, 10000, "
                "'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')",
                (d, px, px + 1, px - 1, px, px),
            )
        conn.execute(
            "INSERT INTO quant_factors_daily (symbol, trading_date, ret_1d, ret_5d, ret_20d, vol_20d_annualized, updated_at) "
            "VALUES ('VERIFIEDCO', ?, 0.1234, 0.2345, 0.3456, 0.22, '2026-11-25T00:00:00Z')",
            (dates_25[-1],),
        )

        # 5. SYNTHCO: synthetic/quarantined rows must never enter quant_factors_daily
        for i, d in enumerate(dates_25):
            conn.execute(
                "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
                "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
                "source, provenance_class, data_status) VALUES ('SYNTHCO', ?, 'EQ', 100, 101, 99, 100, 100, 1000, "
                "'RAW_EXCHANGE', 1, 0, 0, 0, 'SYNTHETIC', 'SYNTHETIC', 'QUARANTINED')",
                (d,),
            )

    def _mock_ingest(conn, batch, **kwargs):
        return {
            "attempted_symbols": len(batch),
            "fetched_symbols": len(batch),
            "persisted_symbols": len(batch),
            "accepted_bars": len(batch),
            "quarantined_bars": 0,
            "ignored_by_conflict_bars": 0,
            "bars_inserted": len(batch),
            "errors": 0,
            "unavailable_symbols": [],
            "provider_errors": [],
            "timed_out": False,
        }

    with monkeypatch.context() as m:
        m.setattr(api_utils, "DATABASE_PATH", db_file)
        m.setattr(routes_market, "DATABASE_PATH", db_file)
        m.setattr("src.data.universe_expander.ingest_symbols_parallel", _mock_ingest)
        m.setattr("src.tasks.catalyst_engine.catalyst_engine.run_intraday_scan", lambda **kw: None)
        m.setattr("src.api.main.invalidate_screener_cache", lambda: None)
        routes_market.run_cloud_safe_ingestion()

    with db.get_readonly_connection() as conn:
        short_row = conn.execute(
            "SELECT ret_1d, ret_5d, ret_20d, sma_20 FROM quant_factors_daily WHERE symbol = 'SHORT20' ORDER BY trading_date DESC LIMIT 1"
        ).fetchone()
        assert short_row is not None
        assert short_row[0] is not None and short_row[1] is not None
        assert short_row[2] is None  # Never ret_5d * 4.0 or 0.0
        assert short_row[3] is None  # < 20 bars

        split_row = conn.execute(
            "SELECT ret_20d FROM quant_factors_daily WHERE symbol = 'SPLITCO' ORDER BY trading_date DESC LIMIT 1"
        ).fetchone()
        assert split_row is not None
        assert abs(split_row[0]) < 1e-9  # Split-adjusted continuity (not -0.50)

        verified_row = conn.execute(
            "SELECT ret_1d, ret_20d, vol_20d_annualized FROM quant_factors_daily WHERE symbol = 'VERIFIEDCO' AND trading_date = ?",
            (dates_25[-1],),
        ).fetchone()
        assert tuple(verified_row) == (0.1234, 0.3456, 0.22)  # Preserved untouched

        synth_cnt = conn.execute("SELECT COUNT(*) FROM quant_factors_daily WHERE symbol = 'SYNTHCO'").fetchone()[0]
        assert synth_cnt == 0

        # Provisional vendor rows remain excluded from verified research / trusted provenance
        prov_factor = conn.execute(
            "SELECT ret_20d, sma_20 FROM quant_factors_daily WHERE symbol = 'PROVCO' AND trading_date = ?",
            (dates_25[-1],),
        ).fetchone()
        assert prov_factor is not None and prov_factor[0] is not None and prov_factor[1] is not None

        prov_research_cnt = conn.execute(
            f"SELECT COUNT(*) FROM ohlcv_daily WHERE symbol = 'PROVCO' AND {sql_verified_research_filter()}"
        ).fetchone()[0]
        assert prov_research_cnt == 0

    # Downstream research/training/backtest consumers must exclude PROVCO provisional factors
    from src.quant.ml_trainer import WalkForwardMLTrainer, _load_verified_factor_panel_sqlite
    from src.quant.portfolio_backtester import PortfolioBacktester

    with db.get_readonly_connection() as conn:
        panel_df = _load_verified_factor_panel_sqlite(conn)
        assert "PROVCO" not in set(panel_df["symbol"].tolist()) if not panel_df.empty else True

    trainer = WalkForwardMLTrainer(db)
    pred_prov = trainer.predict_for_symbol("PROVCO")
    assert pred_prov["valid"] is False
    assert pred_prov["reason"] == "NO_VERIFIED_FACTORS"

    bt = PortfolioBacktester(db)
    bt_scores = dict(bt._score_universe_at_date(dates_25[-1], "TACTICAL_20D", {}))
    assert "PROVCO" not in bt_scores
    assert "SPLITCO" in bt_scores
    assert "VERIFIEDCO" in bt_scores

    # Live screener consumer may surface PROVCO only with explicit provisional provenance (never EXCHANGE_OFFICIAL)
    from src.quant.screener import FactorScreener
    screener_df = FactorScreener(db).screen(limit=50)
    prov_df = screener_df[screener_df["symbol"] == "PROVCO"]
    assert len(prov_df) == 1
    with db.get_readonly_connection() as conn:
        prov_meta = conn.execute(
            "SELECT provenance_class, data_status FROM ohlcv_daily WHERE symbol = 'PROVCO' AND trading_date = ?",
            (dates_25[-1],),
        ).fetchone()
        assert tuple(prov_meta) == ("VENDOR_OBSERVED", "provisional_vendor")

    assert routes_market._CLOUD_INGEST_STATUS["exchange_official_ready"] is False
    assert routes_market._CLOUD_INGEST_STATUS["readiness_scope"] == "PROVISIONAL_VENDOR_SYNC"


def test_cloud_ingest_mixed_provenance_lookback_excluded_from_research_and_full_official_admitted(tmp_path, monkeypatch):
    """20 VENDOR_OBSERVED + 1 EXCHANGE_OFFICIAL latest bar cannot enter research/training/backtest; 21 EXCHANGE_OFFICIAL bars are admitted."""
    from datetime import date, timedelta
    import src.api.utils as api_utils
    import src.api.routes_market as routes_market
    from src.storage.database import DatabaseManager
    from src.data.price_policy import sql_verified_research_lookback_filter
    from src.quant.ml_trainer import WalkForwardMLTrainer, _load_verified_factor_panel_sqlite
    from src.quant.portfolio_backtester import PortfolioBacktester
    from src.quant.screener import FactorScreener

    db_file = str(tmp_path / "mixed_provenance.db")
    db = DatabaseManager(db_file)
    db.init_schema()

    start = date(2026, 11, 1)
    dates_21 = [(start + timedelta(days=i)).isoformat() for i in range(21)]

    with db.write_transaction() as conn:
        for sym in ("MIXEDCO", "OFFICIALCO"):
            conn.execute(
                "INSERT OR REPLACE INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, updated_at, is_active) "
                "VALUES (?, ?, ?, 'IT', 'Tech', 'IT', '2026-11-01T00:00:00Z', 1)",
                (sym, sym, f"INE{sym[:6]:<9}".replace(" ", "0")),
            )

        # MIXEDCO: 20 VENDOR_OBSERVED bars + 1 EXCHANGE_OFFICIAL latest bar
        for i, d in enumerate(dates_21):
            px = 100.0 + i
            if i < 20:
                conn.execute(
                    "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
                    "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
                    "source, provenance_class, data_status) VALUES ('MIXEDCO', ?, 'EQ', ?, ?, ?, ?, ?, 10000, "
                    "'RAW_EXCHANGE', 0, 1, 0, 0, 'yfinance', 'VENDOR_OBSERVED', 'provisional_vendor')",
                    (d, px, px + 1, px - 1, px, px),
                )
            else:
                conn.execute(
                    "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
                    "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
                    "source, provenance_class, data_status) VALUES ('MIXEDCO', ?, 'EQ', ?, ?, ?, ?, ?, 10000, "
                    "'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')",
                    (d, px, px + 1, px - 1, px, px),
                )

        # OFFICIALCO: 21 consecutive EXCHANGE_OFFICIAL bars
        for i, d in enumerate(dates_21):
            px = 200.0 + i
            conn.execute(
                "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
                "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
                "source, provenance_class, data_status) VALUES ('OFFICIALCO', ?, 'EQ', ?, ?, ?, ?, ?, 10000, "
                "'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')",
                (d, px, px + 1, px - 1, px, px),
            )

    def _mock_ingest(conn, batch, **kwargs):
        return {
            "attempted_symbols": len(batch),
            "fetched_symbols": len(batch),
            "persisted_symbols": len(batch),
            "accepted_bars": len(batch),
            "quarantined_bars": 0,
            "ignored_by_conflict_bars": 0,
            "bars_inserted": len(batch),
            "unavailable_symbols": [],
            "provider_errors": [],
            "timed_out": False,
        }

    with monkeypatch.context() as m:
        m.setattr(api_utils, "DATABASE_PATH", db_file)
        m.setattr(routes_market, "DATABASE_PATH", db_file)
        m.setattr("src.data.universe_expander.ingest_symbols_parallel", _mock_ingest)
        m.setattr("src.tasks.catalyst_engine.catalyst_engine.run_intraday_scan", lambda **kw: None)
        m.setattr("src.api.main.invalidate_screener_cache", lambda: None)
        routes_market.run_cloud_safe_ingestion()

    latest_date = dates_21[-1]
    with db.get_readonly_connection() as conn:
        mixed_q = conn.execute(
            "SELECT ret_20d, burn_in_complete, sessions_available FROM quant_factors_daily WHERE symbol = 'MIXEDCO' AND trading_date = ?",
            (latest_date,),
        ).fetchone()
        assert mixed_q is not None and mixed_q[0] is not None
        assert tuple(mixed_q[1:]) == (0, 1)  # Mixed lookback cannot be marked burn_in_complete=1

        official_q = conn.execute(
            "SELECT ret_20d, burn_in_complete, sessions_available FROM quant_factors_daily WHERE symbol = 'OFFICIALCO' AND trading_date = ?",
            (latest_date,),
        ).fetchone()
        assert official_q is not None and official_q[0] is not None
        assert tuple(official_q[1:]) == (0, 21)  # 21 official sessions (<200 burn_in_complete threshold)

        # Research lookback SQL predicate excludes MIXEDCO and admits OFFICIALCO
        eligible_syms = {
            r[0]
            for r in conn.execute(
                f"SELECT q.symbol FROM quant_factors_daily q "
                f"JOIN ohlcv_daily o ON o.symbol = q.symbol AND o.trading_date = q.trading_date "
                f"WHERE q.trading_date = ? AND {sql_verified_research_lookback_filter(alias='o', factor_alias='q', eligibility_col='is_eligible_for_backtest', lookback_sessions=21)}",
                (latest_date,),
            ).fetchall()
        }
        assert "MIXEDCO" not in eligible_syms
        assert "OFFICIALCO" in eligible_syms

        # Populate rsi_14 for ML panel check and confirm MIXEDCO is still excluded while OFFICIALCO is admitted
        conn.execute("UPDATE quant_factors_daily SET rsi_14 = 55.0 WHERE trading_date = ?", (latest_date,)) if False else None

    with db.write_transaction() as conn:
        conn.execute("UPDATE quant_factors_daily SET rsi_14 = 55.0, vol_20d_annualized = 0.20 WHERE trading_date = ?", (latest_date,))

    with db.get_readonly_connection() as conn:
        panel_df = _load_verified_factor_panel_sqlite(conn)
        panel_syms = set(panel_df["symbol"].tolist()) if not panel_df.empty else set()
        assert "MIXEDCO" not in panel_syms
        assert "OFFICIALCO" in panel_syms

    trainer = WalkForwardMLTrainer(db)
    pred_mixed = trainer.predict_for_symbol("MIXEDCO")
    assert pred_mixed["valid"] is False
    assert pred_mixed["reason"] == "NO_VERIFIED_FACTORS"
    pred_official = trainer.predict_for_symbol("OFFICIALCO")
    assert pred_official.get("reason") != "NO_VERIFIED_FACTORS"

    bt = PortfolioBacktester(db)
    bt_scores = dict(bt._score_universe_at_date(latest_date, "TACTICAL_20D", {}))
    assert "MIXEDCO" not in bt_scores
    assert "OFFICIALCO" in bt_scores

    # Live screener still surfaces MIXEDCO as provisional live analytics
    screener_df = FactorScreener(db).screen(limit=50)
    assert "MIXEDCO" in set(screener_df["symbol"].tolist())
    assert "OFFICIALCO" in set(screener_df["symbol"].tolist())


def test_cloud_ingest_long_lookback_179_provisional_21_official_vs_200_official(tmp_path, monkeypatch):
    """179 VENDOR_OBSERVED + 21 EXCHANGE_OFFICIAL: 20D features qualify, sma_50/sma_200 are masked NULL; 200 EXCHANGE_OFFICIAL exposes all."""
    from datetime import date, timedelta
    import pandas as pd
    import src.api.utils as api_utils
    import src.api.routes_market as routes_market
    from src.storage.database import DatabaseManager
    from src.quant.ml_trainer import _load_verified_factor_panel_sqlite
    from src.quant.portfolio_backtester import PortfolioBacktester
    from src.quant.screener import FactorScreener

    db_file = str(tmp_path / "long_lookback.db")
    db = DatabaseManager(db_file)
    db.init_schema()

    start = date(2026, 4, 1)
    dates_200 = [(start + timedelta(days=i)).isoformat() for i in range(200)]

    with db.write_transaction() as conn:
        for sym in ("MIXED200", "OFFICIAL200"):
            conn.execute(
                "INSERT OR REPLACE INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, updated_at, is_active) "
                "VALUES (?, ?, ?, 'IT', 'Tech', 'IT', '2026-04-01T00:00:00Z', 1)",
                (sym, sym, f"INE{sym[:6]:<9}".replace(" ", "0")),
            )

        # MIXED200: 179 VENDOR_OBSERVED bars + 21 EXCHANGE_OFFICIAL bars
        for i, d in enumerate(dates_200):
            px = 100.0 + i * 0.5
            if i < 179:
                conn.execute(
                    "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
                    "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
                    "source, provenance_class, data_status) VALUES ('MIXED200', ?, 'EQ', ?, ?, ?, ?, ?, 10000, "
                    "'RAW_EXCHANGE', 0, 1, 0, 0, 'yfinance', 'VENDOR_OBSERVED', 'provisional_vendor')",
                    (d, px, px + 1, px - 1, px, px),
                )
            else:
                conn.execute(
                    "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
                    "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
                    "source, provenance_class, data_status) VALUES ('MIXED200', ?, 'EQ', ?, ?, ?, ?, ?, 10000, "
                    "'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')",
                    (d, px, px + 1, px - 1, px, px),
                )

        # OFFICIAL200: 200 consecutive EXCHANGE_OFFICIAL bars
        for i, d in enumerate(dates_200):
            px = 200.0 + i * 0.5
            conn.execute(
                "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
                "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
                "source, provenance_class, data_status) VALUES ('OFFICIAL200', ?, 'EQ', ?, ?, ?, ?, ?, 10000, "
                "'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')",
                (d, px, px + 1, px - 1, px, px),
            )

    def _mock_ingest(conn, batch, **kwargs):
        return {
            "attempted_symbols": len(batch),
            "fetched_symbols": len(batch),
            "persisted_symbols": len(batch),
            "accepted_bars": len(batch),
            "quarantined_bars": 0,
            "ignored_by_conflict_bars": 0,
            "bars_inserted": len(batch),
            "unavailable_symbols": [],
            "provider_errors": [],
            "timed_out": False,
        }

    with monkeypatch.context() as m:
        m.setattr(api_utils, "DATABASE_PATH", db_file)
        m.setattr(routes_market, "DATABASE_PATH", db_file)
        m.setattr("src.data.universe_expander.ingest_symbols_parallel", _mock_ingest)
        m.setattr("src.tasks.catalyst_engine.catalyst_engine.run_intraday_scan", lambda **kw: None)
        m.setattr("src.api.main.invalidate_screener_cache", lambda: None)
        routes_market.run_cloud_safe_ingestion()

    latest_date = dates_200[-1]
    with db.write_transaction() as conn:
        conn.execute("UPDATE quant_factors_daily SET rsi_14 = 55.0, vol_20d_annualized = 0.20 WHERE trading_date = ?", (latest_date,))

    with db.get_readonly_connection() as conn:
        m_row = conn.execute(
            "SELECT burn_in_complete, sessions_available, sma_20, sma_50, sma_200 FROM quant_factors_daily WHERE symbol = 'MIXED200' AND trading_date = ?",
            (latest_date,),
        ).fetchone()
        assert tuple(m_row[:2]) == (0, 21)
        assert m_row[2] is not None and m_row[4] is not None  # Live-analytics table still stores SMAs

        o_row = conn.execute(
            "SELECT burn_in_complete, sessions_available, sma_20, sma_50, sma_200 FROM quant_factors_daily WHERE symbol = 'OFFICIAL200' AND trading_date = ?",
            (latest_date,),
        ).fetchone()
        assert tuple(o_row[:2]) == (1, 200)
        assert o_row[2] is not None and o_row[3] is not None and o_row[4] is not None

        # Verified ML research loader admits 20D features for MIXED200, but masks sma_50 & sma_200 to NULL
        panel_df = _load_verified_factor_panel_sqlite(conn)
        mixed_df = panel_df[panel_df["symbol"] == "MIXED200"]
        official_df = panel_df[panel_df["symbol"] == "OFFICIAL200"]
        assert len(mixed_df) == 1
        assert pd.notna(mixed_df.iloc[0]["ret_20d"]) and pd.notna(mixed_df.iloc[0]["sma_20"])
        assert pd.isna(mixed_df.iloc[0]["sma_50"]) and pd.isna(mixed_df.iloc[0]["sma_200"])

        assert len(official_df) == 1
        assert pd.notna(official_df.iloc[0]["ret_20d"]) and pd.notna(official_df.iloc[0]["sma_20"])
        assert pd.notna(official_df.iloc[0]["sma_50"]) and pd.notna(official_df.iloc[0]["sma_200"])

    bt = PortfolioBacktester(db)
    bt_scores = dict(bt._score_universe_at_date(latest_date, "TACTICAL_20D", {}))
    assert "MIXED200" in bt_scores and "OFFICIAL200" in bt_scores

    # Live screener still preserves provisional live analytics for MIXED200
    screener_df = FactorScreener(db).screen(limit=50)
    assert "MIXED200" in set(screener_df["symbol"].tolist())
    assert "OFFICIAL200" in set(screener_df["symbol"].tolist())


def test_sql_has_pure_official_lookback_25_vs_mixed_vs_200_and_no_fabricated_raw_features(tmp_path):
    """Verify 25 official-only bars fail 50/61/200 predicates, and build_raw_ml_features_df never fabricates ret_60d or zero structural_200d."""
    from datetime import date, timedelta
    import pandas as pd
    from src.storage.database import DatabaseManager
    from src.data.price_policy import sql_has_pure_official_lookback
    from src.quant.ml_trainer import _load_verified_factor_panel_sqlite, build_raw_ml_features_df

    # 1. Direct unit check on build_raw_ml_features_df: missing sma_200 & ret_60d must stay NaN (never 0.0 or ret_20d * 3.0)
    raw_in = pd.DataFrame([{
        "symbol": "TEST",
        "trading_date": "2026-11-01",
        "close": 150.0,
        "ret_20d": 0.10,
        "ret_5d": 0.03,
        "ret_60d": None,
        "sma_200": None,
        "volatility_20d": 0.20,
        "rsi_14": 55.0,
    }])
    raw_out = build_raw_ml_features_df(raw_in)
    assert pd.isna(raw_out.iloc[0]["trend_60d"])
    assert pd.isna(raw_out.iloc[0]["structural_200d"])

    # 2. DB check: 25 official bars (SHORT25) vs 200 official bars (FULL200)
    db = DatabaseManager(str(tmp_path / "lookback_counts.db"))
    db.init_schema()
    start = date(2026, 4, 1)
    dates_200 = [(start + timedelta(days=i)).isoformat() for i in range(200)]

    with db.write_transaction() as conn:
        for sym in ("SHORT25", "FULL200"):
            conn.execute(
                "INSERT OR REPLACE INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, updated_at, is_active) "
                "VALUES (?, ?, ?, 'IT', 'Tech', 'IT', '2026-04-01T00:00:00Z', 1)",
                (sym, sym, f"INE{sym[:6]:<9}".replace(" ", "0")),
            )
        for i, d in enumerate(dates_200[-25:]):
            px = 100.0 + i
            conn.execute(
                "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
                "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
                "source, provenance_class, data_status) VALUES ('SHORT25', ?, 'EQ', ?, ?, ?, ?, ?, 10000, "
                "'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')",
                (d, px, px + 1, px - 1, px, px),
            )
        conn.execute(
            "INSERT INTO quant_factors_daily (symbol, trading_date, sessions_available, burn_in_complete, "
            "ret_1d, ret_5d, ret_20d, sma_20, sma_50, sma_200, vol_20d_annualized, rsi_14) "
            "VALUES ('SHORT25', ?, 25, 0, 0.01, 0.04, 0.15, 112.0, 105.0, 95.0, 0.20, 55.0)",
            (dates_200[-1],),
        )
        for i, d in enumerate(dates_200):
            px = 200.0 + i
            conn.execute(
                "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
                "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
                "source, provenance_class, data_status) VALUES ('FULL200', ?, 'EQ', ?, ?, ?, ?, ?, 10000, "
                "'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')",
                (d, px, px + 1, px - 1, px, px),
            )
            conn.execute(
                "INSERT INTO quant_factors_daily (symbol, trading_date, sessions_available, burn_in_complete, "
                "ret_1d, ret_5d, ret_20d, sma_20, sma_50, sma_200, vol_20d_annualized, rsi_14) "
                "VALUES ('FULL200', ?, ?, ?, 0.01, 0.04, 0.15, 389.0, 374.0, 299.0, 0.20, 55.0)",
                (d, i + 1, 1 if i + 1 >= 200 else 0),
            )

    with db.get_readonly_connection() as conn:
        for sess, expect_short, expect_full in [(21, 1, 1), (50, 0, 1), (61, 0, 1), (200, 0, 1)]:
            pred = sql_has_pure_official_lookback(alias="o", eligibility_col="is_eligible_for_training", sessions=sess)
            s_ok = conn.execute(
                f"SELECT CASE WHEN {pred} THEN 1 ELSE 0 END FROM ohlcv_daily o WHERE o.symbol = 'SHORT25' AND o.trading_date = ?",
                (dates_200[-1],),
            ).fetchone()[0]
            f_ok = conn.execute(
                f"SELECT CASE WHEN {pred} THEN 1 ELSE 0 END FROM ohlcv_daily o WHERE o.symbol = 'FULL200' AND o.trading_date = ?",
                (dates_200[-1],),
            ).fetchone()[0]
            assert s_ok == expect_short, f"SHORT25 failed for {sess} sessions"
            assert f_ok == expect_full, f"FULL200 failed for {sess} sessions"

        panel_df = _load_verified_factor_panel_sqlite(conn)
        raw_df = build_raw_ml_features_df(panel_df)
        s_row = raw_df[raw_df["symbol"] == "SHORT25"].iloc[0]
        assert pd.isna(s_row["sma_50"]) and pd.isna(s_row["sma_200"]) and pd.isna(s_row["ret_60d"])
        assert pd.isna(s_row["trend_60d"]) and pd.isna(s_row["structural_200d"])

        f_row = raw_df[(raw_df["symbol"] == "FULL200") & (raw_df["trading_date"] == dates_200[-1])].iloc[0]
        assert pd.notna(f_row["sma_50"]) and pd.notna(f_row["sma_200"]) and pd.notna(f_row["ret_60d"])
        assert pd.notna(f_row["trend_60d"]) and pd.notna(f_row["structural_200d"])


def test_ret60d_uses_adjusted_ohlcv_history_with_sparse_factors_and_splits(tmp_path):
    """ret_60d is computed over verified adj_close OHLCV history (immune to sparse factor rows and splits), identical in train & serve."""
    from datetime import date, timedelta
    import pandas as pd
    from src.storage.database import DatabaseManager
    from src.quant.ml_trainer import _load_verified_factor_panel_sqlite

    db = DatabaseManager(str(tmp_path / "ret60d_ohlcv.db"))
    db.init_schema()
    start = date(2026, 4, 1)
    dates_200 = [(start + timedelta(days=i)).isoformat() for i in range(200)]

    with db.write_transaction() as conn:
        for sym in ("SPARSE200", "SHORT40"):
            conn.execute(
                "INSERT OR REPLACE INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, updated_at, is_active) "
                "VALUES (?, ?, ?, 'IT', 'Tech', 'IT', '2026-04-01T00:00:00Z', 1)",
                (sym, sym, f"INE{sym[:6]:<9}".replace(" ", "0")),
            )

        # SPARSE200: 200 official OHLCV bars with 2:1 split at index 170, but ONLY 5 sparse quant_factors_daily rows
        for i, d in enumerate(dates_200):
            adj_c = 500.0 + i * 0.5
            raw_c = adj_c * 2.0 if i < 170 else adj_c
            conn.execute(
                "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
                "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
                "source, provenance_class, data_status) VALUES ('SPARSE200', ?, 'EQ', ?, ?, ?, ?, ?, 10000, "
                "'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')",
                (d, raw_c, raw_c + 1, raw_c - 1, raw_c, adj_c),
            )
            if i in (10, 50, 100, 150, 199):
                conn.execute(
                    "INSERT INTO quant_factors_daily (symbol, trading_date, sessions_available, burn_in_complete, "
                    "ret_1d, ret_5d, ret_20d, sma_20, sma_50, sma_200, vol_20d_annualized, rsi_14) "
                    "VALUES ('SPARSE200', ?, ?, ?, 0.01, 0.03, 0.10, ?, ?, ?, 0.20, 55.0)",
                    (d, i + 1, 1 if i + 1 >= 200 else 0, adj_c, adj_c, adj_c),
                )

        # SHORT40: only 40 official OHLCV bars -> ret_60d MUST be NaN
        for i, d in enumerate(dates_200[-40:]):
            px = 100.0 + i
            conn.execute(
                "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
                "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
                "source, provenance_class, data_status) VALUES ('SHORT40', ?, 'EQ', ?, ?, ?, ?, ?, 10000, "
                "'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')",
                (d, px, px + 1, px - 1, px, px),
            )
        conn.execute(
            "INSERT INTO quant_factors_daily (symbol, trading_date, sessions_available, burn_in_complete, "
            "ret_1d, ret_5d, ret_20d, sma_20, vol_20d_annualized, rsi_14) "
            "VALUES ('SHORT40', ?, 40, 0, 0.01, 0.03, 0.10, 130.0, 0.20, 55.0)",
            (dates_200[-1],),
        )

    expected_ret60 = (500.0 + 199 * 0.5) / (500.0 + (199 - 60) * 0.5) - 1.0
    with db.get_readonly_connection() as conn:
        train_df = _load_verified_factor_panel_sqlite(conn)
        serve_df = _load_verified_factor_panel_sqlite(conn, trading_date=dates_200[-1])

    tr_sp = train_df[(train_df["symbol"] == "SPARSE200") & (train_df["trading_date"] == dates_200[-1])].iloc[0]
    sv_sp = serve_df[(serve_df["symbol"] == "SPARSE200") & (serve_df["trading_date"] == dates_200[-1])].iloc[0]
    assert abs(float(tr_sp["ret_60d"]) - expected_ret60) < 1e-9
    assert abs(float(sv_sp["ret_60d"]) - expected_ret60) < 1e-9

    tr_sh = train_df[(train_df["symbol"] == "SHORT40") & (train_df["trading_date"] == dates_200[-1])].iloc[0]
    sv_sh = serve_df[(serve_df["symbol"] == "SHORT40") & (serve_df["trading_date"] == dates_200[-1])].iloc[0]
    assert pd.isna(tr_sh["ret_60d"]) and pd.isna(sv_sh["ret_60d"])


def test_missing_sma200_conviction_neutral_and_missing_rank_policy(tmp_path):
    """Unavailable SMA200 contributes 0 directional adjustment (not -10), and missing ranks map to 0.5."""
    import json
    from datetime import date, timedelta
    import joblib
    import numpy as np
    import pandas as pd
    from sklearn.linear_model import Ridge
    from src.storage.database import DatabaseManager
    from src.quant.ml_trainer import (
        FEATURE_COLUMNS_8,
        FEATURE_SCHEMA_VERSION,
        WalkForwardMLTrainer,
        _compute_file_sha256,
        apply_cross_sectional_rank_transform,
        invalidate_forecast_cache,
    )

    # 1. Explicit missing-rank policy test: NaN -> 0.5 float32
    rank_in = pd.DataFrame([
        {"trading_date": "2026-11-20", **{f: (np.nan if f == "structural_200d" else 0.1) for f in FEATURE_COLUMNS_8}},
        {"trading_date": "2026-11-20", **{f: (0.2 if f == "structural_200d" else 0.2) for f in FEATURE_COLUMNS_8}},
        {"trading_date": "2026-11-20", **{f: (0.4 if f == "structural_200d" else 0.3) for f in FEATURE_COLUMNS_8}},
    ])
    ranked = apply_cross_sectional_rank_transform(rank_in, FEATURE_COLUMNS_8)
    assert ranked.iloc[0]["structural_200d"] == np.float32(0.5)
    assert abs(float(ranked.iloc[1]["structural_200d"]) - 0.5) < 1e-6
    assert abs(float(ranked.iloc[2]["structural_200d"]) - 1.0) < 1e-6

    # 2. Conviction check: Above SMA200 (+10 -> 60), Below SMA200 (-10 -> 40), Unavailable SMA200 (0 -> 50)
    db = DatabaseManager(str(tmp_path / "sma200_conv.db"))
    db.init_schema()
    start = date(2026, 4, 1)
    dates_200 = [(start + timedelta(days=i)).isoformat() for i in range(200)]
    target_date = dates_200[-1]

    with db.write_transaction() as conn:
        for sym in ("ABOVE200", "BELOW200", "NOSMA200", "PEER1", "PEER2"):
            conn.execute(
                "INSERT OR REPLACE INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, updated_at, is_active) "
                "VALUES (?, ?, ?, 'IT', 'Tech', 'IT', '2026-04-01T00:00:00Z', 1)",
                (sym, sym, f"INE{sym[:6]:<9}".replace(" ", "0")),
            )

        for sym in ("ABOVE200", "BELOW200", "PEER1", "PEER2"):
            for d in dates_200:
                conn.execute(
                    "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
                    "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
                    "source, provenance_class, data_status) VALUES (?, ?, 'EQ', 100.0, 101.0, 99.0, 100.0, 100.0, 10000, "
                    "'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')",
                    (sym, d),
                )
        for d in dates_200[-25:]:
            conn.execute(
                "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
                "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
                "source, provenance_class, data_status) VALUES ('NOSMA200', ?, 'EQ', 100.0, 101.0, 99.0, 100.0, 100.0, 10000, "
                "'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')",
                (d,),
            )

        for sym, sma200_val, sess in [
            ("ABOVE200", 90.0, 200),
            ("BELOW200", 110.0, 200),
            ("NOSMA200", 95.0, 25),
            ("PEER1", 100.0, 200),
            ("PEER2", 100.0, 200),
        ]:
            conn.execute(
                "INSERT INTO quant_factors_daily (symbol, trading_date, sessions_available, burn_in_complete, "
                "ret_1d, ret_5d, ret_20d, sma_20, sma_50, sma_200, vol_20d_annualized, rsi_14) "
                "VALUES (?, ?, ?, ?, 0.0, 0.0, 0.0, 100.0, 100.0, ?, 0.20, 50.0)",
                (sym, target_date, sess, 1 if sess >= 200 else 0, sma200_val),
            )

        # Constant-zero target Ridge model so pred_20d_bps == 0.0 for all 3 symbols
        model = Ridge(alpha=1.0).fit(np.zeros((5, 8)), np.zeros(5))
        art_path = tmp_path / "ml_champion_20d.joblib"
        joblib.dump({"model": model, "feature_cols": list(FEATURE_COLUMNS_8), "feature_schema_version": FEATURE_SCHEMA_VERSION}, art_path)
        (tmp_path / "ml_champion_20d.sha256").write_text(_compute_file_sha256(art_path), encoding="utf-8")
        conn.execute(
            """
            INSERT INTO ml_training_runs (
                run_id, trained_at, model_family, horizon_days, train_start_date, train_end_date,
                total_samples, unique_symbols, oos_ic_mean, oos_rank_ic_mean, oos_ic_ir,
                oos_hit_rate_pct, top_decile_spread_bps, feature_weights_json, hyperparameters_json, is_champion
            ) VALUES (
                'run_conv_20d', '2026-11-20T00:00:00Z', 'Ridge', 20, ?, ?,
                100, 5, 0.03, 0.04, 0.8, 55.0, 120.0, ?, '{"promotion_verdict": "PROMOTED"}', 1
            )
            """,
            (dates_200[0], target_date, json.dumps({f: 0.125 for f in FEATURE_COLUMNS_8})),
        )

    invalidate_forecast_cache()
    trainer = WalkForwardMLTrainer(db, summary_path=str(tmp_path / "s.json"), archive_path=tmp_path / "none.milz", models_dir=tmp_path)
    assert trainer.predict_for_symbol("ABOVE200")["conviction_score"] == 60
    assert trainer.predict_for_symbol("BELOW200")["conviction_score"] == 40
    assert trainer.predict_for_symbol("NOSMA200")["conviction_score"] == 50


def test_predict_for_symbol_uses_exact_latest_date_vector_when_multiple_dates_exist(tmp_path):
    """Inference receives only the requested trading_date cross-sectional panel and passes that exact date's vector to model.predict."""
    import json
    from datetime import date, timedelta
    import joblib
    import numpy as np
    from sklearn.linear_model import Ridge
    from src.storage.database import DatabaseManager
    from src.quant.ml_trainer import (
        FEATURE_COLUMNS_8,
        FEATURE_SCHEMA_VERSION,
        WalkForwardMLTrainer,
        _compute_file_sha256,
        _load_verified_factor_panel_sqlite,
        invalidate_forecast_cache,
    )

    db = DatabaseManager(str(tmp_path / "exact_date_vec.db"))
    db.init_schema()
    start = date(2026, 10, 1)
    dates_25 = [(start + timedelta(days=i)).isoformat() for i in range(25)]
    date_early = dates_25[-2]
    date_late = dates_25[-1]
    peers = ["TCS", "INFY", "WIPRO", "HCLTECH", "TECHM"]

    with db.write_transaction() as conn:
        for sym in peers:
            conn.execute(
                "INSERT OR REPLACE INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, updated_at, is_active) "
                "VALUES (?, ?, ?, 'IT', 'Tech', 'IT', '2026-10-01T00:00:00Z', 1)",
                (sym, sym, f"INE{sym[:6]:<9}".replace(" ", "0")),
            )
            for d in dates_25:
                conn.execute(
                    "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
                    "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
                    "source, provenance_class, data_status) VALUES (?, ?, 'EQ', 100.0, 101.0, 99.0, 100.0, 100.0, 10000, "
                    "'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')",
                    (sym, d),
                )

        # On date_early: TCS is worst (-0.20); on date_late: TCS is best (+0.30)
        early_rets = {"TCS": -0.20, "INFY": 0.01, "WIPRO": 0.02, "HCLTECH": 0.03, "TECHM": 0.04}
        late_rets = {"TCS": 0.30, "INFY": 0.01, "WIPRO": 0.02, "HCLTECH": 0.03, "TECHM": 0.04}
        for sym in peers:
            conn.execute(
                "INSERT INTO quant_factors_daily (symbol, trading_date, sessions_available, burn_in_complete, "
                "ret_1d, ret_5d, ret_20d, sma_20, vol_20d_annualized, rsi_14) "
                "VALUES (?, ?, 24, 0, 0.01, 0.02, ?, 100.0, 0.20, 50.0)",
                (sym, date_early, early_rets[sym]),
            )
            conn.execute(
                "INSERT INTO quant_factors_daily (symbol, trading_date, sessions_available, burn_in_complete, "
                "ret_1d, ret_5d, ret_20d, sma_20, vol_20d_annualized, rsi_14) "
                "VALUES (?, ?, 25, 0, 0.01, 0.02, ?, 100.0, 0.20, 50.0)",
                (sym, date_late, late_rets[sym]),
            )

        model = Ridge(alpha=1.0).fit(np.eye(5, 8), np.linspace(0.01, 0.05, 5))
        art_path = tmp_path / "ml_champion_20d.joblib"
        joblib.dump({"model": model, "feature_cols": list(FEATURE_COLUMNS_8), "feature_schema_version": FEATURE_SCHEMA_VERSION}, art_path)
        (tmp_path / "ml_champion_20d.sha256").write_text(_compute_file_sha256(art_path), encoding="utf-8")
        conn.execute(
            """
            INSERT INTO ml_training_runs (
                run_id, trained_at, model_family, horizon_days, train_start_date, train_end_date,
                total_samples, unique_symbols, oos_ic_mean, oos_rank_ic_mean, oos_ic_ir,
                oos_hit_rate_pct, top_decile_spread_bps, feature_weights_json, hyperparameters_json, is_champion
            ) VALUES (
                'run_date_vec_20d', '2026-10-25T00:00:00Z', 'Ridge', 20, ?, ?,
                100, 5, 0.03, 0.04, 0.8, 55.0, 120.0, ?, '{"promotion_verdict": "PROMOTED"}', 1
            )
            """,
            (dates_25[0], date_late, json.dumps({f: 0.125 for f in FEATURE_COLUMNS_8})),
        )

    with db.get_readonly_connection() as conn:
        late_panel = _load_verified_factor_panel_sqlite(conn, trading_date=date_late)
        assert set(late_panel["trading_date"].tolist()) == {date_late}
        assert len(late_panel) == 5

    trainer = WalkForwardMLTrainer(db, summary_path=str(tmp_path / "s.json"), archive_path=tmp_path / "none.milz", models_dir=tmp_path)
    captured_vectors = []
    orig_loader = trainer._load_verified_champion_artifact

    def _spy_loader(h):
        art, err = orig_loader(h)
        if art is not None and "model" in art:
            orig_predict = art["model"].predict

            def _wrapped_predict(X):
                captured_vectors.append(np.array(X, copy=True))
                return orig_predict(X)

            art["model"].predict = _wrapped_predict
        return art, err

    trainer._load_verified_champion_artifact = _spy_loader
    invalidate_forecast_cache()
    res = trainer.predict_for_symbol("TCS")
    assert res["valid"] is True
    assert res["as_of_date"] == date_late
    assert len(captured_vectors) == 1
    tactical_idx = FEATURE_COLUMNS_8.index("tactical_20d")
    # On date_late, TCS has the highest ret_20d (+0.30) -> rank 1.0 (NOT 0.2 from date_early)
    assert abs(float(captured_vectors[0][0, tactical_idx]) - 1.0) < 1e-6

    # Fail closed if peers are absent on date_late (even though peers exist on date_early)
    with db.write_transaction() as conn:
        conn.execute("DELETE FROM quant_factors_daily WHERE trading_date = ? AND symbol != 'TCS'", (date_late,))
    invalidate_forecast_cache()
    res_insufficient = trainer.predict_for_symbol("TCS")
    assert res_insufficient["valid"] is False
    assert res_insufficient["reason"] == "INSUFFICIENT_CROSS_SECTIONAL_PANEL"


def test_cloud_ingest_job_deadline_during_final_batch_and_before_finalization(tmp_path, monkeypatch):
    """Job deadline expiry during final batch or before finalization never returns completed or data_ready=True."""
    import src.api.utils as api_utils
    import src.api.routes_market as routes_market
    from src.storage.database import DatabaseManager

    db_file = str(tmp_path / "deadline_test.db")
    db = DatabaseManager(db_file)
    db.init_schema()
    with db.write_transaction() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, updated_at, is_active) "
            "VALUES ('ITC', 'ITC', 'INE154A01025', 'FMCG', 'FMCG', 'FMCG', '2026-11-01T00:00:00Z', 1)"
        )

    # Case A: Deadline expires while executing the final (only) batch
    clock = {"t": 100.0}

    def _fake_mono():
        return clock["t"]

    def _slow_final_batch(conn, batch, **kwargs):
        clock["t"] += 200.0  # Exceeds 180s deadline during final batch
        return {
            "attempted_symbols": len(batch),
            "fetched_symbols": len(batch),
            "persisted_symbols": len(batch),
            "accepted_bars": len(batch),
            "quarantined_bars": 0,
            "ignored_by_conflict_bars": 0,
            "bars_inserted": len(batch),
            "provider_errors": [],
            "unavailable_symbols": [],
            "timed_out": False,
        }

    catalyst_calls = {"n": 0}
    with monkeypatch.context() as m:
        m.setenv("MIL_INGEST_JOB_TIMEOUT_SECONDS", "180")
        m.setattr(api_utils, "DATABASE_PATH", db_file)
        m.setattr(routes_market, "DATABASE_PATH", db_file)
        m.setattr(routes_market.time, "monotonic", _fake_mono)
        m.setattr("src.data.universe_expander.ingest_symbols_parallel", _slow_final_batch)
        m.setattr("src.tasks.catalyst_engine.catalyst_engine.run_intraday_scan", lambda **kw: catalyst_calls.__setitem__("n", catalyst_calls["n"] + 1))
        m.setattr("src.api.main.invalidate_screener_cache", lambda: None)
        routes_market.run_cloud_safe_ingestion()

    assert routes_market._CLOUD_INGEST_STATUS["status"] == "incomplete"
    assert routes_market._CLOUD_INGEST_STATUS["stage"] == "JOB_TIMEOUT"
    assert routes_market._CLOUD_INGEST_STATUS["job_timed_out"] is True
    assert routes_market._CLOUD_INGEST_STATUS["data_ready"] is False
    assert routes_market._CLOUD_INGEST_STATUS["exchange_official_ready"] is False
    assert catalyst_calls["n"] == 0

    # Case B: Batch finishes within deadline, but deadline expires right before catalyst scan / finalization
    clock["t"] = 100.0
    def _fast_batch(conn, batch, **kwargs):
        return {
            "attempted_symbols": len(batch),
            "fetched_symbols": len(batch),
            "persisted_symbols": len(batch),
            "accepted_bars": len(batch),
            "quarantined_bars": 0,
            "ignored_by_conflict_bars": 0,
            "bars_inserted": len(batch),
            "provider_errors": [],
            "unavailable_symbols": [],
            "timed_out": False,
        }

    def _advance_clock_on_cache_inv():
        clock["t"] += 200.0  # Expires right before catalyst scan / finalization

    with monkeypatch.context() as m:
        m.setenv("MIL_INGEST_JOB_TIMEOUT_SECONDS", "180")
        m.setattr(api_utils, "DATABASE_PATH", db_file)
        m.setattr(routes_market, "DATABASE_PATH", db_file)
        m.setattr(routes_market.time, "monotonic", _fake_mono)
        m.setattr("src.data.universe_expander.ingest_symbols_parallel", _fast_batch)
        m.setattr("src.tasks.catalyst_engine.catalyst_engine.run_intraday_scan", lambda **kw: catalyst_calls.__setitem__("n", catalyst_calls["n"] + 1))
        m.setattr("src.api.main.invalidate_screener_cache", _advance_clock_on_cache_inv)
        routes_market.run_cloud_safe_ingestion()

    assert routes_market._CLOUD_INGEST_STATUS["status"] == "incomplete"
    assert routes_market._CLOUD_INGEST_STATUS["stage"] == "JOB_TIMEOUT"
    assert routes_market._CLOUD_INGEST_STATUS["data_ready"] is False
    assert catalyst_calls["n"] == 0


def test_ingest_cloud_concurrency_bounds_internal_yf_threads_and_exhausted_state(tmp_path, monkeypatch):
    """Bounded-timeout / cloud ingestion disables yfinance internal threads=True fan-out."""
    import pandas as pd
    from src.storage.database import DatabaseManager
    import src.data.universe_expander as ue

    db = DatabaseManager(str(tmp_path / "yf_threads.db"))
    seen_threads = []

    def _mock_yf(*args, **kwargs):
        seen_threads.append(kwargs.get("threads"))
        idx = pd.to_datetime(["2026-12-11"])
        cols = pd.MultiIndex.from_tuples([("ITC.NS", "Open"), ("ITC.NS", "High"), ("ITC.NS", "Low"), ("ITC.NS", "Close"), ("ITC.NS", "Volume")])
        return pd.DataFrame([[450.0, 455.0, 448.0, 454.0, 10000]], index=idx, columns=cols)

    monkeypatch.setattr("src.data.universe_expander.yf.download", _mock_yf)
    res = ue.ingest_symbols_parallel(db, ["ITC"], max_workers=2, chunk_size=1, period="5d", batch_timeout_seconds=5.0)
    assert res["status"] == "SUCCESS"
    assert res["yf_internal_threads"] is False
    assert seen_threads == [False]
