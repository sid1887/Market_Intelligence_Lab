"""
tests/test_phase4_recovery_and_freshness.py
Hermetic Phase 4 tests (disposable tmp_path fixtures only — never touches data/market_lab.db or data/cloud_seed_snapshot.json.gz):
  - Snapshot privacy: exported tables strictly within PUBLIC_SNAPSHOT_ALLOWLIST + raw content scan for private values
  - Snapshot metadata & integrity: generated_at, schema_version, source_date_range, row_counts, checksum;
    rejects tampered checksum / incompatible schema_version and marks missing metadata degraded
  - Real cold-start recovery: hydrate_from_snapshot + migrations + DurableStateManager.restore_on_startup()
    (including master_tradebook.enc restoration)
  - Honest /api/v1/health freshness, degraded, and DB-refresh-failure reporting
  - Workflow fix: scripts/run_alpha_v3_tournament.py invokes TwoStageTournamentRunner.run_full_tournament()
"""

import gzip
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

import src.storage.durable_state as durable_mod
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
                volume, source, provenance_class, data_status, is_synthetic, is_eligible_for_training, retrieval_timestamp
            ) VALUES ('INFY', ?, 'EQ', 1500.0, 1520.0, 1490.0, 1510.0, 1510.0, 100000, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled', 0, 1, '2026-06-01T00:00:00Z')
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

    # Scan raw output for private values from user_watchlists / portfolio_accounts / telegram_config
    for private_marker in ("private-chat-id", "private note", "acc_1"):
        assert private_marker not in raw_text

    # Verify required metadata fields
    meta = payload["__metadata__"]
    assert meta["generated_at"]
    assert isinstance(meta["schema_version"], int) and meta["schema_version"] >= 22
    assert meta["source_date_range"]["max_ohlcv_date"] == "2026-06-01"
    assert meta["row_counts"]["ohlcv_daily"] == 1
    assert len(meta["checksum"]) == 64


def test_snapshot_integrity_rejects_tampering_and_marks_missing_metadata_degraded(tmp_path: Path):
    src_db = _seed_disposable_db(tmp_path / "src.db", "2026-06-01")
    snap_path = tmp_path / "seed.json.gz"
    export_cloud_snapshot(src_db, output_path=str(snap_path))

    with gzip.open(snap_path, "rt", encoding="utf-8") as f:
        payload = json.load(f)

    # 1. Tampered checksum -> rejected (False)
    bad_chk = dict(payload)
    bad_chk["__metadata__"] = {**payload["__metadata__"], "checksum": "0" * 64}
    bad_chk_path = tmp_path / "bad_checksum.json.gz"
    with gzip.open(bad_chk_path, "wt", encoding="utf-8") as f:
        json.dump(bad_chk, f)
    assert hydrate_from_snapshot(DatabaseManager(str(tmp_path / "c1.db")), str(bad_chk_path)) is False
    assert get_hydration_degraded_reason() == "INVALID_SNAPSHOT_CHECKSUM"

    # 2. Incompatible schema_version -> rejected (False)
    bad_ver = dict(payload)
    bad_ver["__metadata__"] = {**payload["__metadata__"], "schema_version": 999}
    bad_ver_path = tmp_path / "bad_ver.json.gz"
    with gzip.open(bad_ver_path, "wt", encoding="utf-8") as f:
        json.dump(bad_ver, f)
    assert hydrate_from_snapshot(DatabaseManager(str(tmp_path / "c2.db")), str(bad_ver_path)) is False
    assert "INCOMPATIBLE_SNAPSHOT_SCHEMA" in (get_hydration_degraded_reason() or "")

    # 3. Missing __metadata__ -> marks degraded
    no_meta = {k: v for k, v in payload.items() if k != "__metadata__"}
    no_meta_path = tmp_path / "no_meta.json.gz"
    with gzip.open(no_meta_path, "wt", encoding="utf-8") as f:
        json.dump(no_meta, f)
    assert hydrate_from_snapshot(DatabaseManager(str(tmp_path / "c3.db")), str(no_meta_path)) is True
    assert get_hydration_degraded_reason() == "MISSING_SNAPSHOT_METADATA"


def test_cold_start_hydration_and_durable_state_recovery_including_tradebook(tmp_path: Path, monkeypatch):
    src_db = _seed_disposable_db(tmp_path / "src.db", "2026-06-01")
    snap_path = tmp_path / "seed.json.gz"
    export_cloud_snapshot(src_db, output_path=str(snap_path))

    dsm_src = DurableStateManager(db=src_db)
    durable_gz = dsm_src.export_mutable_state()
    fake_enc_bytes = b"ENC_TRADEBOOK_PAYLOAD_P4"

    # Cold boot into a completely empty DB + isolated tradebook path
    cold_db = DatabaseManager(str(tmp_path / "cold.db"))
    assert hydrate_from_snapshot(cold_db, snapshot_path=str(snap_path)) is True
    assert get_hydration_degraded_reason() is None

    cold_tb_path = tmp_path / "secure" / "master_tradebook.enc"
    monkeypatch.setattr(durable_mod, "DEFAULT_TRADEBOOK_ENC_PATHS", [cold_tb_path])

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

    dsm_cold = DurableStateManager(db=cold_db)
    dsm_cold.client = _FakeAzureClient()
    dsm_cold.github_client = _NoGitHubClient()
    restore_res = dsm_cold.restore_on_startup()

    assert restore_res["status"] == "IN_SYNC_AZURE"
    assert restore_res["provider"] == "azure_blob"
    assert restore_res["tradebook_restored"] is True
    assert restore_res["tables"].get("user_watchlists", 0) == 1
    assert restore_res["tables"].get("portfolio_accounts", 0) >= 1
    assert cold_tb_path.read_bytes() == fake_enc_bytes

    with cold_db.get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM securities_master").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM ohlcv_daily").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM user_watchlists").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM shareholding_patterns").fetchone()[0] >= 0


def test_health_reports_degraded_stale_and_db_refresh_failures_honestly(tmp_path: Path, monkeypatch):
    import src.api.main as api_main
    from src.storage.hydration import set_hydration_degraded_reason

    set_hydration_degraded_reason(None)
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
    assert "MISSING_OHLCV" in r_empty["degraded_reasons"]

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
    assert any(reason.startswith("STALE_OHLCV_") for reason in r_stale["degraded_reasons"])

    # 3. Fresh DB (today) -> HEALTHY / FRESH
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

    # 4. DB refresh failure after warm cache -> MUST NOT mask failure with stale cache
    def _boom():
        raise RuntimeError("disk I/O error")

    monkeypatch.setattr(fresh_db, "get_readonly_connection", _boom)
    monkeypatch.setattr(api_main, "_health_db_cache_time", 0.0)
    r_fail = client.get("/api/v1/health").json()
    assert r_fail["status"] == "degraded"
    assert r_fail["database"] == "error"
    assert r_fail["freshness_status"] == "UNAVAILABLE"
    assert "DB_REFRESH_FAILED" in r_fail["degraded_reasons"]
    assert "disk I/O error" in (r_fail["db_error"] or "")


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
