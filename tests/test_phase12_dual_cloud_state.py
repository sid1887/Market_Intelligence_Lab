"""
tests/test_phase12_dual_cloud_state.py
Verification suite for MIL 2.0 Phase 12:
1. Azure Blob primary restore & sync when healthy.
2. Automatic failover to Private GitHub Repo (mocked httpx GET/PUT with SHA handling)
   when Azure raises an exception or AZURE_STORAGE_CONNECTION_STRING is unset.
3. Dual-cloud mirroring (IN_SYNC_DUAL) and exception isolation per backend.
4. GET /api/v1/health telemetry across dual, Azure-only, GitHub-fallback, and local-only modes.
"""

import base64
from unittest.mock import MagicMock

import httpx
from starlette.testclient import TestClient

from src.api.main import app
from src.storage.database import DatabaseManager
from src.storage.hydration import ensure_core_tables_exist
from src.storage.durable_state import (
    AzureBlobClient,
    DurableStateManager,
    GitHubRepoStateClient,
)


def _make_seeded_db(tmp_path):
    db_path = tmp_path / "test_phase12.db"
    db = DatabaseManager(str(db_path))
    db.init_schema()
    with db.get_connection() as conn:
        ensure_core_tables_exist(conn)
        conn.execute(
            """
            INSERT OR IGNORE INTO user_watchlists (symbol, company_name, sector, added_date, notes)
            VALUES ('RELIANCE', 'Reliance Industries', 'ENERGY', '2026-01-01', 'Phase 12 test')
            """
        )
        conn.commit()
    return db


def test_azure_primary_and_dual_cloud_sync(tmp_path, monkeypatch):
    """Verifies primary Azure sync and dual-write mirroring to Private GitHub Repo."""
    db = _make_seeded_db(tmp_path)

    az = MagicMock(spec=AzureBlobClient)
    az.is_configured = True
    az.upload_blob.return_value = True

    gh = MagicMock(spec=GitHubRepoStateClient)
    gh.is_configured = True
    gh.state_path = "state/user_state_bundle.json.gz"
    gh.tradebook_path = "state/master_tradebook.enc"
    gh.upload_file.return_value = True

    mgr = DurableStateManager(db=db, client=az, github_client=gh)
    ok = mgr.sync_user_state()
    assert ok is True
    assert az.upload_blob.called
    assert gh.upload_file.called
    summary = mgr.get_status_summary()
    assert summary["durable_state_status"] == "IN_SYNC_DUAL"
    assert summary["durable_backends_active"] == ["azure_blob", "github_repo"]


def test_github_rest_contents_api_sha_failover_when_azure_fails(tmp_path, monkeypatch):
    """
    Verifies GitHubRepoStateClient handles httpx GET (SHA fetch) + PUT (base64 upload)
    and DurableStateManager fails over cleanly to IN_SYNC_GITHUB_FALLBACK when Azure raises.
    """
    db = _make_seeded_db(tmp_path)
    sample_gz = DurableStateManager(db=db).export_mutable_state()

    captured_puts = []

    def fake_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and "/contents/" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "sha": "abc123sha",
                    "content": base64.b64encode(sample_gz).decode("ascii"),
                },
            )
        if request.method == "PUT" and "/contents/" in request.url.path:
            import json as _json
            body = _json.loads(request.content.decode("utf-8"))
            captured_puts.append(body)
            return httpx.Response(200, json={"content": {"sha": "new456sha"}})
        return httpx.Response(404)

    transport = httpx.MockTransport(fake_handler)
    orig_client_cls = httpx.Client

    def patched_client(*args, **kwargs):
        kwargs["transport"] = transport
        return orig_client_cls(*args, **kwargs)

    monkeypatch.setattr(httpx, "Client", patched_client)

    az = MagicMock(spec=AzureBlobClient)
    az.is_configured = True
    az.upload_blob.side_effect = RuntimeError("Azure quota expired")
    az.download_blob.side_effect = RuntimeError("Azure quota expired")

    gh = GitHubRepoStateClient(
        token="ghp_test_token_123",
        repo="sid1887/mil-user-state",
        state_path="state/user_state_bundle.json.gz",
    )
    mgr = DurableStateManager(db=db, client=az, github_client=gh)

    # 1. Failover sync
    assert mgr.sync_user_state() is True
    assert len(captured_puts) >= 1
    assert captured_puts[0]["sha"] == "abc123sha"
    assert mgr.get_status_summary()["durable_state_status"] == "IN_SYNC_GITHUB_FALLBACK"

    # 2. Failover restore
    restored = mgr.restore_user_state()
    assert restored["status"] == "IN_SYNC_GITHUB_FALLBACK"
    assert restored["provider"] == "github_repo"
    assert restored["tables"].get("user_watchlists", 0) >= 1


def test_health_endpoint_reports_durable_state_modes(tmp_path, monkeypatch):
    """Verifies /api/v1/health surfaces durable_state_status across all 4 modes."""
    db = _make_seeded_db(tmp_path)
    client = TestClient(app)

    cases = [
        (True, True, "IN_SYNC_DUAL", ["azure_blob", "github_repo"]),
        (True, False, "IN_SYNC_AZURE", ["azure_blob"]),
        (False, True, "IN_SYNC_GITHUB_FALLBACK", ["github_repo"]),
        (False, False, "LOCAL_ONLY", []),
    ]

    for az_on, gh_on, expected_status, expected_backends in cases:
        az = MagicMock(spec=AzureBlobClient)
        az.is_configured = az_on
        gh = MagicMock(spec=GitHubRepoStateClient)
        gh.is_configured = gh_on
        mgr = DurableStateManager(db=db, client=az, github_client=gh)
        monkeypatch.setattr(DurableStateManager, "get_instance", classmethod(lambda cls, db=None, m=mgr: m))

        resp = client.get("/api/v1/health")
        assert resp.status_code == 200
        data = resp.json()
        assert data["durable_state_status"] == expected_status
        assert data["durable_backends_active"] == expected_backends


def test_c09_lifespan_shutdown_calls_flush_sync_and_handles_failure(tmp_path, monkeypatch):
    """C-09: FastAPI lifespan shutdown invokes flush_sync() and handles failure without masking shutdown."""
    db = _make_seeded_db(tmp_path)
    monkeypatch.setenv("MIL_DISABLE_JOB_WORKER", "1")
    monkeypatch.setenv("CLOUD_LIGHTWEIGHT_MODE", "true")

    mgr = DurableStateManager(db=db, client=MagicMock(spec=AzureBlobClient), github_client=MagicMock(spec=GitHubRepoStateClient))
    flush_calls = []

    def _ok_flush():
        flush_calls.append("ok")
        return True

    monkeypatch.setattr(mgr, "flush_sync", _ok_flush)
    monkeypatch.setattr(DurableStateManager, "get_instance", classmethod(lambda cls, db=None, m=mgr: m))

    with TestClient(app) as client:
        assert client.get("/api/v1/health").status_code == 200
    assert flush_calls == ["ok"]

    def _failing_flush():
        flush_calls.append("fail")
        raise RuntimeError("simulated cloud flush failure")

    monkeypatch.setattr(mgr, "flush_sync", _failing_flush)

    # Shutdown must complete cleanly even when flush_sync raises
    with TestClient(app) as client:
        assert client.get("/api/v1/health").status_code == 200
    assert flush_calls == ["ok", "fail"]

    with db.get_connection() as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        wl_count = conn.execute("SELECT COUNT(*) FROM user_watchlists").fetchone()[0]
        assert wl_count >= 1


def test_extract_snapshot_table_stats_columnar_legacy_empty_and_malformed():
    """cloud_worker._extract_snapshot_table_stats supports columnar and legacy formats and rejects malformed tables."""
    import pytest
    from scripts.cloud_worker import _extract_snapshot_table_stats

    # 1. Columnar __cols__ / __rows__
    col_snap = {
        "ohlcv_daily": {
            "__cols__": ["symbol", "trading_date", "close"],
            "__rows__": [
                ["TCS", "2026-12-23", 4100.0],
                ["TCS", "2026-12-24", 4125.0],
                ["INFY", "2026-12-22", 1800.0],
            ],
        }
    }
    assert _extract_snapshot_table_stats(col_snap, "ohlcv_daily") == (3, "2026-12-24")

    # 2. Legacy list of dicts
    leg_snap = {
        "ohlcv_daily": [
            {"symbol": "TCS", "trading_date": "2026-12-20"},
            {"symbol": "TCS", "trading_date": "2026-12-24"},
        ]
    }
    assert _extract_snapshot_table_stats(leg_snap, "ohlcv_daily") == (2, "2026-12-24")

    # 3. Empty & missing dates
    assert _extract_snapshot_table_stats({}, "ohlcv_daily") == (0, None)
    assert _extract_snapshot_table_stats({"ohlcv_daily": []}, "ohlcv_daily") == (0, None)
    assert _extract_snapshot_table_stats({"ohlcv_daily": {"__cols__": ["symbol"], "__rows__": []}}, "ohlcv_daily") == (0, None)
    assert _extract_snapshot_table_stats({"ohlcv_daily": {"__cols__": ["symbol"], "__rows__": [["TCS"]]}}, "ohlcv_daily") == (1, None)

    # 4. Malformed structures raise RuntimeError
    with pytest.raises(RuntimeError):
        _extract_snapshot_table_stats({"ohlcv_daily": {"bad": 1}}, "ohlcv_daily")
    with pytest.raises(RuntimeError):
        _extract_snapshot_table_stats({"ohlcv_daily": ["not-a-dict"]}, "ohlcv_daily")
    with pytest.raises(RuntimeError):
        _extract_snapshot_table_stats({"ohlcv_daily": {"__cols__": ["symbol"], "__rows__": ["not-a-list"]}}, "ohlcv_daily")


def test_run_eod_sync_pipeline_real_snapshot_export_and_workflow_gate_agreement(tmp_path, monkeypatch):
    """End-to-end run_eod_sync_pipeline exports columnar snapshot, computes real counts/dates, and passes workflow gate."""
    from datetime import datetime, timezone
    from scripts.cloud_worker import run_eod_sync_pipeline, verify_exported_snapshot_metadata

    db_file = tmp_path / "eod_test.db"
    db = DatabaseManager(str(db_file))
    db.init_schema()
    today_str = datetime.now(timezone.utc).date().isoformat()

    with db.write_transaction() as conn:
        for sym in ("TCS", "INFY"):
            conn.execute(
                "INSERT OR REPLACE INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, updated_at, is_active) "
                "VALUES (?, ?, ?, 'IT', 'Tech', 'IT', '2026-11-01T00:00:00Z', 1)",
                (sym, sym, f"INE{sym:<9}".replace(" ", "0")),
            )
            conn.execute(
                "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
                "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
                "source, provenance_class, data_status) VALUES (?, ?, 'EQ', 100.0, 102.0, 99.0, 101.0, 101.0, 50000, "
                "'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')",
                (sym, today_str),
            )
            conn.execute(
                "INSERT INTO quant_factors_daily (symbol, trading_date, sessions_available, burn_in_complete, ret_1d, ret_5d, ret_20d) "
                "VALUES (?, ?, 21, 0, 0.01, 0.02, 0.05)",
                (sym, today_str),
            )

    class _MockResp:
        status_code = 200
        text = '{"status": "ok"}'

        def json(self):
            return {"counts": {"ohlcv_upserted": 2, "factors_upserted": 2}}

    monkeypatch.setattr("scripts.cloud_worker._request_with_wake", lambda *a, **kw: _MockResp())

    snap_out = tmp_path / "cloud_seed_snapshot.json.gz"
    meta_out = tmp_path / "cloud_seed_snapshot_export_meta.json"
    res = run_eod_sync_pipeline(
        backend_url="https://mock-render.local",
        token="test-token",
        db_path=str(db_file),
        dry_run=False,
        skip_ingest=True,
        lookback_days=5,
        snapshot_days=260,
        snapshot_output_path=str(snap_out),
        snapshot_meta_output_path=str(meta_out),
    )
    assert res["synced"] is True
    assert snap_out.exists() and meta_out.exists()

    meta = verify_exported_snapshot_metadata(snap_out, meta_out)
    assert meta["ohlcv_rows"] == 2
    assert meta["factor_rows"] == 2
    assert meta["max_ohlcv_date"] == today_str
    assert meta["max_factor_date"] == today_str
    assert meta["snapshot_age_days"] == 0


def test_cloud_eod_sync_workflow_verify_snapshot_command(tmp_path):
    """Execute the exact Step 6 command from cloud_eod_sync.yml against valid, stale, missing-date, and corrupt snapshots."""
    import gzip
    import hashlib
    import json
    import shutil
    import subprocess
    import sys
    import yaml
    from pathlib import Path

    repo_root = Path(__file__).resolve().parent.parent
    wf = yaml.safe_load((repo_root / ".github/workflows/cloud_eod_sync.yml").read_text(encoding="utf-8"))
    steps = wf["jobs"]["run-eod-sync"]["steps"]
    verify_step = next(s for s in steps if s.get("name") == "Verify Fresh Snapshot Export & Metadata Checksum")
    cmd_line = verify_step["run"].strip()
    assert "--mode verify_snapshot" in cmd_line

    # Prepare an isolated workspace mirroring scripts/ and data/ paths so the exact workflow command runs unmodified
    work_dir = tmp_path / "wf_exec"
    (work_dir / "data").mkdir(parents=True)
    shutil.copytree(repo_root / "scripts", work_dir / "scripts")
    snap_path = work_dir / "data" / "cloud_seed_snapshot.json.gz"
    meta_path = work_dir / "data" / "cloud_seed_snapshot_export_meta.json"

    with gzip.open(snap_path, "wt", encoding="utf-8") as gz:
        json.dump({"ohlcv_daily": {"__cols__": ["symbol", "trading_date"], "__rows__": [["TCS", "2026-12-25"]]}}, gz)
    snap_sha = hashlib.sha256(snap_path.read_bytes()).hexdigest()

    valid_meta = {
        "snapshot_sha256": snap_sha,
        "ohlcv_rows": 1,
        "factor_rows": 1,
        "max_ohlcv_date": "2026-12-25",
        "snapshot_age_days": 0,
        "max_allowed_age_days": 5,
        "synced": True,
    }
    meta_path.write_text(json.dumps(valid_meta), encoding="utf-8")

    # Replace bare `python` with sys.executable while keeping the exact workflow arguments
    wf_args = cmd_line.split()[1:]
    env = {"PYTHONPATH": str(repo_root), "PATH": ""}

    # 1. Valid case -> exit 0
    ok = subprocess.run([sys.executable] + wf_args, cwd=str(work_dir), env=env, text=True, capture_output=True)
    assert ok.returncode == 0, ok.stderr
    assert "[EOD-GATE] Fresh snapshot verified:" in ok.stdout

    # 2. Stale case -> non-zero
    stale_meta = {**valid_meta, "snapshot_age_days": 12}
    meta_path.write_text(json.dumps(stale_meta), encoding="utf-8")
    stale = subprocess.run([sys.executable] + wf_args, cwd=str(work_dir), env=env, text=True, capture_output=True)
    assert stale.returncode != 0
    assert "too stale" in stale.stderr

    # 3. Missing max_ohlcv_date -> non-zero
    missing_dt_meta = {**valid_meta, "max_ohlcv_date": None}
    meta_path.write_text(json.dumps(missing_dt_meta), encoding="utf-8")
    missing_dt = subprocess.run([sys.executable] + wf_args, cwd=str(work_dir), env=env, text=True, capture_output=True)
    assert missing_dt.returncode != 0
    assert "missing max_ohlcv_date" in missing_dt.stderr

    # 4. Checksum mismatch -> non-zero
    bad_sha_meta = {**valid_meta, "snapshot_sha256": "0" * 64}
    meta_path.write_text(json.dumps(bad_sha_meta), encoding="utf-8")
    bad_sha = subprocess.run([sys.executable] + wf_args, cwd=str(work_dir), env=env, text=True, capture_output=True)
    assert bad_sha.returncode != 0
    assert "SHA-256 mismatch" in bad_sha.stderr


def test_internal_export_state_fundamentals_eps_growth_yoy_and_missing_fallback(tmp_path, monkeypatch):
    """
    Regression (Part A Batch 1): export-state must read eps_growth_yoy from
    fundamental_factors_daily (never quant_factors_daily) and gracefully retain
    quant_factors_daily metrics when fundamental_factors_daily is absent.
    """
    import asyncio
    from src.api import routes_internal, utils as api_utils
    from src.storage.database import DatabaseManager

    db_path = str(tmp_path / "export_state.db")
    db = DatabaseManager(db_path=db_path)
    with db.write_transaction() as conn:
        conn.execute(
            "INSERT INTO securities_master (symbol, company_name, isin, sector, industry, macro_sector, updated_at, instrument_type, is_active) "
            "VALUES ('RELIANCE', 'Reliance Industries', 'INE002A01018', 'Energy', 'Oil & Gas', 'Energy', '2026-12-20T00:00:00Z', 'EQ', 1)"
        )
        conn.execute(
            "INSERT INTO user_watchlists (symbol, company_name, sector, added_date, notes) "
            "VALUES ('RELIANCE', 'Reliance Industries', 'Energy', '2026-12-20', 'test')"
        )
        conn.execute(
            "INSERT INTO quant_factors_daily (symbol, trading_date, close_cache, roe_pct, opm_pct, debt_to_equity, ttm_pe, is_orphaned) "
            "VALUES ('RELIANCE', '2026-12-20', 2500.0, 14.5, 18.2, 0.35, 24.1, 0)"
        )
        conn.execute(
            "INSERT INTO fundamental_factors_daily (symbol, trading_date, close_price, sector, statements_count_ttm, calculated_at, roe_pct, operating_margin_ttm, debt_to_equity, pe_ratio, eps_growth_yoy) "
            "VALUES ('RELIANCE', '2026-12-20', 2500.0, 'Energy', 4, '2026-12-20T00:00:00Z', 14.5, 18.2, 0.35, 24.1, 19.75)"
        )

    with db.connection_scope(read_only=True) as conn:
        res = routes_internal.export_state_endpoint(conn=conn, _authorized=True)
    assert len(res["latest_fundamentals"]) == 1
    f0 = res["latest_fundamentals"][0]
    assert f0["symbol"] == "RELIANCE"
    assert f0["roe_pct"] == 14.5
    assert f0["opm_pct"] == 18.2
    assert f0["debt_to_equity"] == 0.35
    assert f0["ttm_pe"] == 24.1
    assert f0["eps_growth_yoy"] == 19.75

    # Dropping fundamental_factors_daily must NOT discard quant_factors_daily metrics
    with db.write_transaction() as conn:
        conn.execute("DROP TABLE fundamental_factors_daily")

    with db.connection_scope(read_only=True) as conn:
        res2 = routes_internal.export_state_endpoint(conn=conn, _authorized=True)
    assert len(res2["latest_fundamentals"]) == 1
    f1 = res2["latest_fundamentals"][0]
    assert f1["roe_pct"] == 14.5
    assert f1["eps_growth_yoy"] is None


def test_runtime_snapshot_preserves_fundamentals_and_user_tables(tmp_path):
    """
    Regression (Part A Batch 1 & 3): export_cloud_snapshot -> hydrate_from_snapshot
    preserves fundamental_factors_daily.eps_growth_yoy and MUTABLE_USER_TABLES.
    """
    from src.storage.cloud_snapshot import export_cloud_snapshot
    from src.storage.database import DatabaseManager
    from src.storage.hydration import hydrate_from_snapshot

    src_db = DatabaseManager(db_path=str(tmp_path / "src.db"))
    with src_db.write_transaction() as conn:
        conn.execute(
            "INSERT INTO securities_master (symbol, company_name, isin, sector, industry, macro_sector, updated_at, instrument_type, is_active) "
            "VALUES ('TCS', 'TCS Ltd', 'INE467B01029', 'IT', 'Software', 'Technology', '2026-12-20T00:00:00Z', 'EQ', 1)"
        )
        conn.execute(
            "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
            "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_backtest, is_eligible_for_training, "
            "source, provenance_class, data_status) "
            "VALUES ('TCS', '2026-12-18', 'EQ', 3900, 3950, 3880, 3920, 3920, 100000, 'RAW_EXCHANGE', 0, 1, 1, 1, "
            "'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')"
        )
        conn.execute(
            "INSERT INTO quant_factors_daily (symbol, trading_date, close_cache, adj_close_cache, roe_pct, opm_pct, is_orphaned) "
            "VALUES ('TCS', '2026-12-18', 3920.0, 3920.0, 48.0, 25.5, 0)"
        )
        conn.execute(
            "INSERT INTO fundamental_factors_daily (symbol, trading_date, close_price, sector, statements_count_ttm, calculated_at, roe_pct, operating_margin_ttm, eps_growth_yoy) "
            "VALUES ('TCS', '2026-12-18', 3920.0, 'IT', 4, '2026-12-18T00:00:00Z', 48.0, 25.5, 11.25)"
        )

    snap_path = str(tmp_path / "runtime.json.gz")
    export_cloud_snapshot(src_db, output_path=snap_path, max_ohlcv_days=45, max_factor_days=10)

    dst_db = DatabaseManager(db_path=str(tmp_path / "dst.db"))
    with dst_db.write_transaction() as conn:
        conn.execute(
            "INSERT INTO portfolio_accounts (account_id, cash_balance, total_nav, updated_at, initial_capital, net_capital_deployed) "
            "VALUES ('acct_keep', 50000.0, 50000.0, '2026-12-20T00:00:00Z', 50000.0, 0.0)"
        )
        conn.execute(
            "INSERT INTO user_watchlists (symbol, company_name, sector, added_date, notes) "
            "VALUES ('TCS', 'TCS Ltd', 'IT', '2026-12-20', 'keep me')"
        )

    assert hydrate_from_snapshot(dst_db, snapshot_path=snap_path) is True
    with dst_db.connection_scope(read_only=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM portfolio_accounts WHERE account_id='acct_keep'").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM user_watchlists WHERE symbol='TCS'").fetchone()[0] == 1
        eps = conn.execute("SELECT eps_growth_yoy FROM fundamental_factors_daily WHERE symbol='TCS'").fetchone()[0]
        assert eps == 11.25


def test_research_snapshot_separates_history_depth_from_runtime_seed(tmp_path):
    """
    Regression (Part A Batch 3): runtime snapshot defaults to 10 factor days and
    allows provisional live analytics, whereas export_research_snapshot preserves
    multi-session verified factor depth and excludes VENDOR_OBSERVED bars.
    """
    import gzip
    import json
    import pytest
    from datetime import date, timedelta
    from pathlib import Path
    from src.storage.cloud_snapshot import export_cloud_snapshot, export_research_snapshot
    from src.storage.database import DatabaseManager

    db = DatabaseManager(db_path=str(tmp_path / "hist.db"))
    base = date(2026, 1, 1)
    with db.write_transaction() as conn:
        conn.execute(
            "INSERT INTO securities_master (symbol, company_name, isin, sector, industry, macro_sector, updated_at, instrument_type, is_active) "
            "VALUES ('INFY', 'Infosys Ltd', 'INE009A01021', 'IT', 'Software', 'Technology', '2026-12-20T00:00:00Z', 'EQ', 1)"
        )
        for i in range(25):
            d = (base + timedelta(days=i)).isoformat()
            conn.execute(
                "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
                "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_backtest, is_eligible_for_training, "
                "source, provenance_class, data_status) "
                "VALUES ('INFY', ?, 'EQ', 1500, 1520, 1490, 1510, 1510, 100000, 'RAW_EXCHANGE', 0, 1, 1, 1, "
                "'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')",
                (d,),
            )
            conn.execute(
                "INSERT INTO quant_factors_daily (symbol, trading_date, close_cache, adj_close_cache, is_orphaned) "
                "VALUES ('INFY', ?, 1510.0, 1510.0, 0)",
                (d,),
            )
        # Add 1 provisional vendor day at the tail
        d_prov = (base + timedelta(days=25)).isoformat()
        conn.execute(
            "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
            "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_backtest, is_eligible_for_training, "
            "source, provenance_class, data_status) "
            "VALUES ('INFY', ?, 'EQ', 1510, 1530, 1500, 1520, 1520, 100000, 'RAW_EXCHANGE', 0, 1, 0, 0, "
            "'yfinance_expander', 'VENDOR_OBSERVED', 'provisional_vendor')",
            (d_prov,),
        )
        conn.execute(
            "INSERT INTO quant_factors_daily (symbol, trading_date, close_cache, adj_close_cache, is_orphaned) "
            "VALUES ('INFY', ?, 1520.0, 1520.0, 0)",
            (d_prov,),
        )

    runtime_gz = str(tmp_path / "runtime.json.gz")
    research_gz = str(tmp_path / "research.json.gz")
    export_cloud_snapshot(db, output_path=runtime_gz, max_ohlcv_days=20, max_factor_days=10)
    export_research_snapshot(db, output_path=research_gz, max_ohlcv_days=50, max_factor_days=50)

    with gzip.open(runtime_gz, "rt", encoding="utf-8") as f:
        rt_meta = json.load(f)["__metadata__"]
    with gzip.open(research_gz, "rt", encoding="utf-8") as f:
        rs_meta = json.load(f)["__metadata__"]

    assert rt_meta["row_counts"]["quant_factors_daily"] == 10
    assert rt_meta["row_counts"]["ohlcv_daily"] == 20
    assert rs_meta["row_counts"]["quant_factors_daily"] == 25
    assert rs_meta["row_counts"]["ohlcv_daily"] == 25

    from src.storage.hydration import hydrate_from_snapshot
    hydrated_rs = DatabaseManager(db_path=str(tmp_path / "hydrated_rs.db"))
    assert hydrate_from_snapshot(hydrated_rs, snapshot_path=research_gz) is True
    with hydrated_rs.connection_scope(read_only=True) as conn:
        max_dt = conn.execute("SELECT MAX(trading_date) FROM ohlcv_daily").fetchone()[0]
        assert max_dt == (base + timedelta(days=24)).isoformat()


def test_fetch_research_snapshot_fails_closed_on_pending_missing_or_checksum_mismatch(tmp_path):
    """
    Regression (Part A Batch 1): research snapshot fetcher must fail closed on
    PENDING_PART_A_AUTHORIZATION, missing files, SHA-256 mismatch, and tampered
    metadata checksum, and succeed only when manifest + checksums match.
    """
    import json
    import pytest
    from datetime import date, timedelta
    from pathlib import Path
    from scripts.fetch_research_snapshot import (
        compute_file_sha256,
        fetch_and_verify_research_snapshot,
        verify_research_snapshot_file,
    )
    from src.storage.cloud_snapshot import export_research_snapshot
    from src.storage.database import DatabaseManager

    # 1. Pending manifest must fail closed
    pending_manifest = tmp_path / "pending_manifest.json"
    pending_manifest.write_text(
        json.dumps({"schema_version": 25, "status": "PENDING_PART_A_AUTHORIZATION", "dataset_version": None, "sha256": None}),
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="RESEARCH_SNAPSHOT_UNCONFIGURED"):
        fetch_and_verify_research_snapshot(pending_manifest, tmp_path / "unused.json.gz")

    # 2. Export a valid research snapshot
    db = DatabaseManager(db_path=str(tmp_path / "src.db"))
    d0 = date(2026, 1, 1).isoformat()
    with db.write_transaction() as conn:
        conn.execute(
            "INSERT INTO securities_master (symbol, company_name, isin, sector, industry, macro_sector, updated_at, instrument_type, is_active) "
            "VALUES ('TCS', 'TCS Ltd', 'INE467B01029', 'IT', 'Software', 'Technology', '2026-01-01T00:00:00Z', 'EQ', 1)"
        )
        conn.execute(
            "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
            "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_backtest, is_eligible_for_training, "
            "source, provenance_class, data_status) "
            "VALUES ('TCS', ?, 'EQ', 3900, 3950, 3880, 3920, 3920, 100000, 'RAW_EXCHANGE', 0, 1, 1, 1, "
            "'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')",
            (d0,),
        )
        conn.execute(
            "INSERT INTO quant_factors_daily (symbol, trading_date, close_cache, adj_close_cache, is_orphaned) "
            "VALUES ('TCS', ?, 3920.0, 3920.0, 0)",
            (d0,),
        )

    snap_path = tmp_path / "research.json.gz"
    export_research_snapshot(db, output_path=str(snap_path), max_ohlcv_days=30, max_factor_days=30)
    snap_sha = compute_file_sha256(snap_path)

    valid_manifest = tmp_path / "research_manifest.json"
    valid_manifest.write_text(
        json.dumps({
            "schema_version": 25,
            "status": "READY",
            "dataset_version": "2026-12-26-parta-dryrun",
            "sha256": snap_sha,
        }),
        encoding="utf-8",
    )

    verified = fetch_and_verify_research_snapshot(valid_manifest, snap_path)
    assert verified["sha256"] == snap_sha
    assert verified["dataset_version"] == "2026-12-26-parta-dryrun"

    # 3. SHA-256 mismatch must fail closed
    with pytest.raises(RuntimeError, match="RESEARCH_SNAPSHOT_CHECKSUM_MISMATCH"):
        verify_research_snapshot_file(snap_path, expected_sha256="0" * 64)


def test_train_and_package_champions_require_research_snapshot_no_runtime_fallback(tmp_path):
    """
    Regression (Part A Batch 1): --require-research-snapshot must fail closed
    without falling back to the 10-day runtime seed, and cloud_ml_tournament.yml
    must invoke fetch_research_snapshot.py + --require-research-snapshot.
    """
    from pathlib import Path
    from scripts.train_and_package_champions import run_and_verify

    wf_text = (
        Path(__file__).resolve().parent.parent / ".github" / "workflows" / "cloud_ml_tournament.yml"
    ).read_text(encoding="utf-8")
    assert "scripts/fetch_research_snapshot.py" in wf_text
    assert "timeout-minutes: 60" in wf_text
    assert "--research-snapshot-path" in wf_text
    assert "--require-research-snapshot" in wf_text
    assert "data/models/walkforward_tournament_summary.json" in wf_text
    assert "--snapshot-path data/cloud_seed_snapshot.json.gz" not in wf_text

    # Unset research snapshot with require_research_snapshot=True must NOT fall back to runtime seed
    m1 = run_and_verify(
        db_path=str(tmp_path / "runner1.db"),
        models_dir=str(tmp_path / "models1"),
        snapshot_path="data/cloud_seed_snapshot.json.gz",
        research_snapshot_path=None,
        require_research_snapshot=True,
    )
    assert m1["status"] == "INSUFFICIENT_DATA"
    assert m1["is_runtime_fault"] is True
    assert m1["reason"] == "RESEARCH_SNAPSHOT_REQUIRED_BUT_UNSET"

    # Missing research snapshot path must fail closed
    m2 = run_and_verify(
        db_path=str(tmp_path / "runner2.db"),
        models_dir=str(tmp_path / "models2"),
        research_snapshot_path=str(tmp_path / "does_not_exist.json.gz"),
        research_manifest_path="data/research_snapshot_manifest.json",
        require_research_snapshot=True,
    )
    assert m2["status"] == "INSUFFICIENT_DATA"
    assert m2["is_runtime_fault"] is True
    assert "RESEARCH_SNAPSHOT_NOT_FOUND" in m2["reason"]


def test_horizon_preflight_date_and_fold_feasibility_and_partial_reporting(tmp_path, monkeypatch):
    """
    Regression (Part A ML Acceptance Batch 1):
    1. 31,459 rows across 36 dates fails 60D date preflight (UNIQUE_DATES_36_LT_50).
    2. 50 dates for 60D fails fold feasibility (NO_FEASIBLE_FOLDS); 80 dates passes.
    3. 5D/20D evaluated + 60D skipped reports tournament_status=PARTIAL_INSUFFICIENT_DATA
       (never COMPLETED), keeps promoted=False for unevaluated 60D, and preserves
       existing active champion rows in model_horizon_deployments.
    """
    from datetime import date, timedelta
    import pandas as pd
    from scripts.train_and_package_champions import _assess_horizon_trainability, run_and_verify
    from src.quant.ml_trainer import WalkForwardMLTrainer
    from src.storage.database import DatabaseManager

    # 1. Unit checks on _assess_horizon_trainability
    dates_36 = [(date(2026, 6, 1) + timedelta(days=i)).isoformat() for i in range(36)]
    df_36 = pd.DataFrame({"trading_date": dates_36 * 874, "symbol": ["TCS"] * (36 * 874)})[:31459]
    res_36 = _assess_horizon_trainability(df_36, horizon_days=60, n_folds=5)
    assert res_36["trainable"] is False
    assert res_36["unique_dates"] == 36
    assert res_36["reason"] == "INSUFFICIENT_DATA:UNIQUE_DATES_36_LT_50"

    dates_50 = [(date(2026, 6, 1) + timedelta(days=i)).isoformat() for i in range(50)]
    df_50 = pd.DataFrame({"trading_date": dates_50 * 5, "symbol": ["TCS"] * 250})
    res_50_60d = _assess_horizon_trainability(df_50, horizon_days=60, n_folds=5)
    assert res_50_60d["trainable"] is False
    assert "NO_FEASIBLE_FOLDS" in res_50_60d["reason"]

    dates_80 = [(date(2026, 1, 1) + timedelta(days=i)).isoformat() for i in range(80)]
    df_80 = pd.DataFrame({"trading_date": dates_80 * 10, "symbol": ["TCS"] * 800})
    res_80_60d = _assess_horizon_trainability(df_80, horizon_days=60, n_folds=5)
    assert res_80_60d["trainable"] is True
    assert res_80_60d["feasible_folds"] >= 1

    # 2. End-to-end partial tournament reporting + active champion preservation
    db_path = str(tmp_path / "partial.db")
    db = DatabaseManager(db_path=db_path)
    with db.write_transaction() as conn:
        conn.execute(
            "INSERT INTO securities_master (symbol, company_name, isin, sector, industry, macro_sector, updated_at, instrument_type, is_active) "
            "VALUES ('TCS', 'TCS Ltd', 'INE467B01029', 'IT', 'Software', 'Technology', '2026-11-20T00:00:00Z', 'EQ', 1)"
        )
        conn.execute(
            "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
            "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_backtest, is_eligible_for_training, "
            "source, provenance_class, data_status) "
            "VALUES ('TCS', '2026-11-20', 'EQ', 3900, 3950, 3880, 3920, 3920, 100000, 'RAW_EXCHANGE', 0, 1, 1, 1, "
            "'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')"
        )
        conn.execute(
            "INSERT INTO quant_factors_daily (symbol, trading_date, close_cache, adj_close_cache, is_orphaned) "
            "VALUES ('TCS', '2026-11-20', 3920.0, 3920.0, 0)"
        )
        conn.execute(
            "INSERT INTO index_daily (index_name, index_type, trading_date, open, high, low, close, source, retrieval_timestamp) "
            "VALUES ('NIFTY 50', 'TRI', '2026-11-20', 25000, 25100, 24900, 25050, 'NSE_INDEX', '2026-11-20T16:00:00Z')"
        )
        conn.execute(
            "INSERT INTO model_registry (model_id, model_name, model_version, task_type, status, train_start, train_end, metrics_json, created_at) "
            "VALUES ('existing_champ_60d', 'HistGradientBoosting', 'v1', 'ranking_60d', 'CHAMPION', '2026-01-01', '2026-11-07', '{}', '2026-11-07T00:00:00Z')"
        )
        conn.execute(
            "INSERT OR REPLACE INTO model_horizon_deployments (horizon_days, active_model_id, promoted_at, promoted_by, validation_ic, validation_sharpe) "
            "VALUES (60, 'existing_champ_60d', '2026-11-07T00:00:00Z', 'PRIOR', 0.03, 1.1)"
        )

    dates_90 = [(date(2026, 6, 1) + timedelta(days=i)).isoformat() for i in range(90)]
    df_90 = pd.DataFrame({"trading_date": dates_90 * 5, "symbol": ["TCS"] * 450})

    def _mock_extract(self, horizon_days=20):
        return df_36 if int(horizon_days) == 60 else df_90

    def _mock_tournament(self, horizons=None):
        return [
            {
                "horizon_days": int(h),
                "run_id": f"r_{h}",
                "model_family": "Ridge",
                "train_start_date": "2026-06-01",
                "train_end_date": "2026-08-29",
                "oos_rank_ic_mean": 0.01,
                "oos_ic_ir": 0.15,
                "oos_hit_rate_pct": 50.5,
                "top_decile_spread_bps": 12.0,
                "hyperparameters": {
                    "promotion_verdict": "NOT_PROMOTED",
                    "oos_net_sharpe": -0.25,
                    "baseline_sharpe": 0.4,
                    "oos_dsr": 0.12,
                    "n_oos_dates": 40,
                    "n_excess_days": 40,
                },
            }
            for h in (horizons or [])
            if int(h) != 60
        ]

    monkeypatch.setattr(WalkForwardMLTrainer, "extract_training_dataset", _mock_extract)
    monkeypatch.setattr(WalkForwardMLTrainer, "run_training_tournament", _mock_tournament)

    manifest = run_and_verify(
        db_path=db_path,
        models_dir=str(tmp_path / "models"),
        horizons=[5, 20, 60],
        archive_path=tmp_path / "none.milz",
    )
    assert manifest["tournament_status"] == "PARTIAL_INSUFFICIENT_DATA"
    assert manifest["status"] == "NOT_PROMOTED"
    assert manifest["is_runtime_fault"] is False
    assert manifest["horizons"]["5D"]["evaluation_status"] == "COMPLETED"
    assert manifest["horizons"]["5D"]["best_model_family"] == "Ridge"
    assert manifest["horizons"]["5D"]["oos_rank_ic_mean"] == 0.01
    assert manifest["horizons"]["5D"]["oos_net_sharpe"] == -0.25
    assert manifest["horizons"]["5D"]["oos_dsr"] == 0.12
    assert manifest["horizons"]["5D"]["promotion_verdict"] == "NOT_PROMOTED"
    assert manifest["horizons"]["20D"]["evaluation_status"] == "COMPLETED"
    assert manifest["horizons"]["60D"]["evaluation_status"] == "SKIPPED_INSUFFICIENT_DATA"
    assert manifest["horizons"]["60D"]["promoted"] is False
    assert manifest["horizons"]["60D"]["artifact"] is None
    assert "UNIQUE_DATES_36_LT_50" in manifest["horizons"]["60D"]["reason"]

    # Active prior champion row must remain preserved when 60D is skipped
    with db.connection_scope(read_only=True) as conn:
        active_60 = conn.execute(
            "SELECT active_model_id FROM model_horizon_deployments WHERE horizon_days=60"
        ).fetchone()[0]
        assert active_60 == "existing_champ_60d"


def test_trainer_cli_imports_cleanly_without_pythonpath():
    """
    Regression (GitHub runner import): invoking scripts/train_and_package_champions.py
    directly or via -m with PYTHONPATH unset must succeed without ModuleNotFoundError.
    """
    import os
    import subprocess
    import sys
    from pathlib import Path

    repo_root = Path(__file__).resolve().parent.parent
    clean_env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}

    for args in (
        [sys.executable, "scripts/train_and_package_champions.py", "--help"],
        [sys.executable, "-m", "scripts.train_and_package_champions", "--help"],
    ):
        res = subprocess.run(args, cwd=str(repo_root), env=clean_env, text=True, capture_output=True)
        assert res.returncode == 0, f"{args} failed: {res.stderr}"
        assert "--research-snapshot-path" in res.stdout


def test_runtime_snapshot_publish_and_cold_start_hydration_fallback(tmp_path, monkeypatch):
    """
    C-05/C-09: publish_runtime_snapshot_to_azure verifies size/metadata/SHA and uploads
    both blobs; resolve_cold_start_snapshot_path prefers a fresher verified Azure runtime
    snapshot on cold start and falls back fail-closed to the local baked seed on SHA
    mismatch or stale max_ohlcv_date.
    """
    import gzip
    import hashlib
    import json
    from datetime import datetime, timezone
    from scripts.cloud_worker import publish_runtime_snapshot_to_azure
    from src.storage.cloud_snapshot import export_cloud_snapshot
    from src.storage.hydration import resolve_cold_start_snapshot_path, hydrate_from_snapshot

    today = datetime.now(timezone.utc).date()
    today_str = today.isoformat()
    older_str = "2026-12-11"

    def _build_seed(name: str, dt_str: str):
        db_p = tmp_path / f"{name}.db"
        db = DatabaseManager(str(db_p))
        db.init_schema()
        with db.write_transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO securities_master "
                "(symbol, company_name, isin, industry, sector, macro_sector, updated_at, is_active) "
                "VALUES ('TCS', 'TCS', 'INE467B01029', 'IT', 'Tech', 'IT', '2026-12-24T00:00:00Z', 1)"
            )
            conn.execute(
                "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
                "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
                "source, provenance_class, data_status) VALUES ('TCS', ?, 'EQ', 4000, 4050, 3980, 4020, 4020, 100000, "
                "'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')",
                (dt_str,),
            )
            conn.execute(
                "INSERT INTO quant_factors_daily (symbol, trading_date, sessions_available, burn_in_complete, ret_1d, ret_5d, ret_20d) "
                "VALUES ('TCS', ?, 21, 1, 0.01, 0.02, 0.05)",
                (dt_str,),
            )
        snap_p = tmp_path / f"{name}.json.gz"
        export_cloud_snapshot(db, output_path=str(snap_p), max_ohlcv_days=45, max_factor_days=10)
        snap_sha = hashlib.sha256(snap_p.read_bytes()).hexdigest()
        meta_p = tmp_path / f"{name}_meta.json"
        meta_p.write_text(
            json.dumps(
                {
                    "exported_at": datetime.now(timezone.utc).isoformat(),
                    "snapshot_path": str(snap_p),
                    "snapshot_sha256": snap_sha,
                    "ohlcv_rows": 1,
                    "factor_rows": 1,
                    "max_ohlcv_date": dt_str,
                    "max_factor_date": dt_str,
                    "snapshot_age_days": 0,
                    "max_allowed_age_days": 5,
                    "synced": True,
                }
            ),
            encoding="utf-8",
        )
        return snap_p, meta_p, snap_sha

    local_snap, _, _ = _build_seed("local_baked", older_str)
    fresh_snap, fresh_meta, fresh_sha = _build_seed("fresh_azure", today_str)

    blob_store = {}

    class _FakeAzure:
        def __init__(self, connection_string=None):
            pass

        @property
        def is_configured(self):
            return True

        def upload_blob(self, container, blob_name, data, content_type="application/octet-stream"):
            blob_store[(container, blob_name)] = data
            return True

        def download_blob(self, container, blob_name):
            return blob_store.get((container, blob_name))

    monkeypatch.setattr("src.storage.durable_state.AzureBlobClient", _FakeAzure)

    pub_res = publish_runtime_snapshot_to_azure(fresh_snap, fresh_meta)
    target_blob = pub_res["blob_name"]
    assert target_blob.startswith("cloud_seed_snapshot_")
    assert pub_res["snapshot_sha256"] == fresh_sha
    assert pub_res["max_ohlcv_date"] == today_str
    published_meta = json.loads(blob_store[("mil-durable-state", "cloud_seed_snapshot_export_meta.json")].decode("utf-8"))
    assert published_meta["durable_runtime_source"] is True
    assert published_meta["blob_name"] == target_blob

    # 1. Cold-start resolution prefers fresher verified Azure seed and hydrates cleanly
    cache_dir = tmp_path / "cold_cache"
    resolved, info = resolve_cold_start_snapshot_path(str(local_snap), cache_dir=str(cache_dir))
    assert info["source"] == "AZURE_DURABLE_RUNTIME_SNAPSHOT"
    assert info["max_ohlcv_date"] == today_str
    cold_db = DatabaseManager(str(tmp_path / "cold.db"))
    cold_db.init_schema()
    with cold_db.write_transaction() as conn:
        conn.execute(
            "INSERT INTO user_watchlists (symbol, company_name, sector, added_date, notes) "
            "VALUES ('RELIANCE', 'Reliance', 'Energy', '2026-12-26', 'KeepMe')"
        )
    assert hydrate_from_snapshot(cold_db, resolved) is True
    with cold_db.get_connection() as conn:
        assert conn.execute("SELECT MAX(trading_date) FROM ohlcv_daily").fetchone()[0] == today_str
        assert conn.execute("SELECT notes FROM user_watchlists WHERE symbol='RELIANCE'").fetchone()[0] == "KeepMe"

    # 2. Corrupt Azure blob -> SHA-256 mismatch -> falls back to local baked seed
    blob_store[("mil-durable-state", target_blob)] = b"corrupted"
    resolved2, info2 = resolve_cold_start_snapshot_path(str(local_snap), cache_dir=str(cache_dir))
    assert resolved2 == str(local_snap)
    assert info2["source"] == "LOCAL_BAKED_SEED"
    assert info2["reason"] == "azure_sha256_mismatch"

    # 3. Stale Azure blob (older than baked seed) -> falls back to local baked seed
    blob_store[("mil-durable-state", target_blob)] = fresh_snap.read_bytes()
    stale_meta = dict(published_meta, max_ohlcv_date="2026-12-01")
    blob_store[("mil-durable-state", "cloud_seed_snapshot_export_meta.json")] = json.dumps(stale_meta).encode("utf-8")
    resolved3, info3 = resolve_cold_start_snapshot_path(str(local_snap), cache_dir=str(cache_dir))
    assert resolved3 == str(local_snap)
    assert info3["source"] == "LOCAL_BAKED_SEED"
    assert info3["reason"] == "azure_snapshot_stale_vs_local"

    # 4. Oversized Azure blob -> rejected -> falls back to local baked seed
    blob_store[("mil-durable-state", "cloud_seed_snapshot_export_meta.json")] = json.dumps(published_meta).encode("utf-8")
    resolved4, info4 = resolve_cold_start_snapshot_path(str(local_snap), cache_dir=str(cache_dir), max_size_bytes=100)
    assert resolved4 == str(local_snap)
    assert info4["reason"] == "azure_blob_oversized"

    # 5. Embedded date mismatch (meta claims different max_ohlcv_date than payload __metadata__) -> rejected
    mismatched_meta = dict(published_meta, max_ohlcv_date="2099-01-01")
    blob_store[("mil-durable-state", "cloud_seed_snapshot_export_meta.json")] = json.dumps(mismatched_meta).encode("utf-8")
    resolved5, info5 = resolve_cold_start_snapshot_path(str(local_snap), cache_dir=str(cache_dir))
    assert resolved5 == str(local_snap)
    assert info5["reason"] == "azure_embedded_date_mismatch"

    # 6. Malformed gzip bytes with matching SHA -> integrity validation rejects -> falls back to baked seed
    bad_gz = b"not-gzip-bytes"
    bad_meta = dict(published_meta, snapshot_sha256=hashlib.sha256(bad_gz).hexdigest(), blob_name="bad.json.gz")
    blob_store[("mil-durable-state", "bad.json.gz")] = bad_gz
    blob_store[("mil-durable-state", "cloud_seed_snapshot_export_meta.json")] = json.dumps(bad_meta).encode("utf-8")
    resolved6, info6 = resolve_cold_start_snapshot_path(str(local_snap), cache_dir=str(cache_dir))
    assert resolved6 == str(local_snap)
    assert info6["reason"].startswith("azure_integrity_failed:")


def test_runtime_snapshot_real_azure_client_property_unconfigured_and_configured(tmp_path, monkeypatch):
    """
    Regression: AzureBlobClient.is_configured is a @property, not a method.
    Verify with the real AzureBlobClient that unconfigured env falls back cleanly in
    resolve_cold_start_snapshot_path and hydrate_initial_cloud_database, and fails
    with RuntimeError (never TypeError) in publish_runtime_snapshot_to_azure.
    """
    import hashlib
    import json
    import pytest
    from datetime import datetime, timezone
    from scripts.cloud_worker import publish_runtime_snapshot_to_azure
    from src.storage.cloud_snapshot import export_cloud_snapshot
    from src.storage.durable_state import AzureBlobClient
    from src.storage.hydration import hydrate_initial_cloud_database, resolve_cold_start_snapshot_path

    # Build a minimal valid local baked seed
    seed_db = DatabaseManager(str(tmp_path / "seed_src.db"))
    seed_db.init_schema()
    today_str = datetime.now(timezone.utc).date().isoformat()
    with seed_db.write_transaction() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO securities_master "
            "(symbol, company_name, isin, industry, sector, macro_sector, updated_at, is_active) "
            "VALUES ('TCS', 'TCS', 'INE467B01029', 'IT', 'Tech', 'IT', '2026-12-24T00:00:00Z', 1)"
        )
        conn.execute(
            "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
            "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
            "source, provenance_class, data_status) VALUES ('TCS', ?, 'EQ', 4000, 4050, 3980, 4020, 4020, 100000, "
            "'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')",
            (today_str,),
        )
    local_snap = tmp_path / "baked_seed.json.gz"
    export_cloud_snapshot(seed_db, output_path=str(local_snap), max_ohlcv_days=45, max_factor_days=10)
    local_sha = hashlib.sha256(local_snap.read_bytes()).hexdigest()
    local_meta = tmp_path / "baked_seed_meta.json"
    local_meta.write_text(
        json.dumps(
            {
                "exported_at": datetime.now(timezone.utc).isoformat(),
                "snapshot_path": str(local_snap),
                "snapshot_sha256": local_sha,
                "ohlcv_rows": 1,
                "factor_rows": 0,
                "max_ohlcv_date": today_str,
                "max_factor_date": None,
                "snapshot_age_days": 0,
                "max_allowed_age_days": 5,
                "synced": True,
            }
        ),
        encoding="utf-8",
    )

    # 1. Unconfigured real AzureBlobClient
    monkeypatch.delenv("AZURE_STORAGE_CONNECTION_STRING", raising=False)
    assert AzureBlobClient().is_configured is False

    resolved, info = resolve_cold_start_snapshot_path(str(local_snap), cache_dir=str(tmp_path / "cache"))
    assert resolved == str(local_snap)
    assert info == {"source": "LOCAL_BAKED_SEED", "reason": "azure_unconfigured"}

    with pytest.raises(RuntimeError, match="AZURE_STORAGE_CONNECTION_STRING is not configured"):
        publish_runtime_snapshot_to_azure(local_snap, local_meta)

    monkeypatch.setattr("src.storage.hydration.SNAPSHOT_PATH", str(local_snap))
    cold_db_path = tmp_path / "cold_unconfigured.db"
    hyd_stats = hydrate_initial_cloud_database(str(cold_db_path))
    assert hyd_stats["hydrated_from_snapshot"] is True
    assert hyd_stats["snapshot_source"] == {"source": "LOCAL_BAKED_SEED", "reason": "azure_unconfigured"}

    # 2. Configured real AzureBlobClient (mock only network transport upload/download)
    monkeypatch.setenv(
        "AZURE_STORAGE_CONNECTION_STRING",
        "DefaultEndpointsProtocol=https;AccountName=testacct;AccountKey=dGVzdGtleQ==;EndpointSuffix=core.windows.net",
    )
    assert AzureBlobClient().is_configured is True

    mem_blobs = {}
    monkeypatch.setattr(
        AzureBlobClient,
        "upload_blob",
        lambda self, c, b, d, content_type="application/octet-stream": mem_blobs.__setitem__((c, b), d) or True,
    )
    monkeypatch.setattr(
        AzureBlobClient,
        "download_blob",
        lambda self, c, b: mem_blobs.get((c, b)),
    )

    pub_res = publish_runtime_snapshot_to_azure(local_snap, local_meta)
    assert pub_res["snapshot_sha256"] == local_sha
    resolved_cfg, info_cfg = resolve_cold_start_snapshot_path(str(local_snap), cache_dir=str(tmp_path / "cache_cfg"))
    assert info_cfg["source"] == "AZURE_DURABLE_RUNTIME_SNAPSHOT"
    assert info_cfg["sha256"] == local_sha


def test_cloud_eod_sync_workflow_publish_runtime_snapshot_gated_and_cli_fail_closed(tmp_path):
    """
    Verify cloud_eod_sync.yml wires publish_runtime_snapshot after verify_snapshot,
    keeps it disabled by default via repository var gate, and that the exact CLI
    command fails closed with a clear error when AZURE_STORAGE_CONNECTION_STRING is unset.
    """
    import hashlib
    import json
    import os
    import subprocess
    import sys
    import yaml
    from datetime import datetime, timezone
    from pathlib import Path
    from src.storage.cloud_snapshot import export_cloud_snapshot

    repo_root = Path(__file__).resolve().parent.parent
    wf = yaml.safe_load((repo_root / ".github/workflows/cloud_eod_sync.yml").read_text(encoding="utf-8"))
    steps = wf["jobs"]["run-eod-sync"]["steps"]
    names = [s.get("name") for s in steps]
    verify_idx = names.index("Verify Fresh Snapshot Export & Metadata Checksum")
    pub_idx = names.index("Publish Durable Runtime Snapshot to Azure Blob (Disabled By Default)")
    assert pub_idx > verify_idx

    pub_step = steps[pub_idx]
    assert pub_step.get("if") == "${{ vars.MIL_ENABLE_EOD_RUNTIME_SNAPSHOT_PUBLISH == 'true' }}"
    assert "secrets.AZURE_STORAGE_CONNECTION_STRING" in str((pub_step.get("env") or {}).get("AZURE_STORAGE_CONNECTION_STRING", ""))
    assert "--mode publish_runtime_snapshot" in pub_step["run"]

    # Build a valid temporary snapshot+meta and run the CLI command with Azure env unset
    seed_db = DatabaseManager(str(tmp_path / "cli_seed.db"))
    seed_db.init_schema()
    today_str = datetime.now(timezone.utc).date().isoformat()
    with seed_db.write_transaction() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO securities_master "
            "(symbol, company_name, isin, industry, sector, macro_sector, updated_at, is_active) "
            "VALUES ('TCS', 'TCS', 'INE467B01029', 'IT', 'Tech', 'IT', '2026-12-24T00:00:00Z', 1)"
        )
        conn.execute(
            "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
            "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
            "source, provenance_class, data_status) VALUES ('TCS', ?, 'EQ', 4000, 4050, 3980, 4020, 4020, 100000, "
            "'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')",
            (today_str,),
        )
    snap_p = tmp_path / "snap.json.gz"
    export_cloud_snapshot(seed_db, output_path=str(snap_p), max_ohlcv_days=45, max_factor_days=10)
    meta_p = tmp_path / "snap_meta.json"
    meta_p.write_text(
        json.dumps(
            {
                "exported_at": datetime.now(timezone.utc).isoformat(),
                "snapshot_path": str(snap_p),
                "snapshot_sha256": hashlib.sha256(snap_p.read_bytes()).hexdigest(),
                "ohlcv_rows": 1,
                "factor_rows": 0,
                "max_ohlcv_date": today_str,
                "max_factor_date": None,
                "snapshot_age_days": 0,
                "max_allowed_age_days": 5,
                "synced": True,
            }
        ),
        encoding="utf-8",
    )

    clean_env = {k: v for k, v in os.environ.items() if k != "AZURE_STORAGE_CONNECTION_STRING"}
    clean_env["PYTHONPATH"] = str(repo_root)
    res = subprocess.run(
        [
            sys.executable,
            "scripts/cloud_worker.py",
            "--mode",
            "publish_runtime_snapshot",
            "--snapshot-path",
            str(snap_p),
            "--snapshot-meta-path",
            str(meta_p),
        ],
        cwd=str(repo_root),
        env=clean_env,
        text=True,
        capture_output=True,
    )
    assert res.returncode != 0
    assert "AZURE_STORAGE_CONNECTION_STRING is not configured" in (res.stderr + res.stdout)


def test_tournament_diagnostics_per_fold_failed_gates_and_selection_policy(tmp_path):
    """
    Verify WalkForwardMLTrainer + train_and_package_champions record real per-fold
    metrics (not 4 dummy repeats), explicit failed_gates, fee/return/validity stats,
    and labeled candidate_selection_policy in both JSON outputs.
    """
    import json
    import numpy as np
    from datetime import date, timedelta
    from scripts.train_and_package_champions import run_and_verify

    db_path = tmp_path / "diag_ml.db"
    db = DatabaseManager(str(db_path))
    db.init_schema()

    rng = np.random.default_rng(7)
    start_d = date(2025, 1, 1)
    cal_dates = []
    cur = start_d
    while len(cal_dates) < 120:
        if cur.weekday() < 5:
            cal_dates.append(cur.isoformat())
        cur += timedelta(days=1)

    syms = [f"SYM{i:02d}" for i in range(12)]
    with db.write_transaction() as conn:
        for i, sym in enumerate(syms):
            conn.execute(
                "INSERT OR REPLACE INTO securities_master "
                "(symbol, company_name, isin, industry, sector, macro_sector, updated_at, is_active) "
                "VALUES (?, ?, ?, 'IT', 'Tech', 'IT', '2026-12-24T00:00:00Z', 1)",
                (sym, sym, f"INE0000000{i:02d}"),
            )
        tri_px = 20000.0
        for d_idx, dt in enumerate(cal_dates):
            tri_px *= (1.0 + 0.0005)
            conn.execute(
                "INSERT OR REPLACE INTO index_daily (index_name, index_type, trading_date, close, source, retrieval_timestamp) "
                "VALUES ('NIFTY 50', 'TRI', ?, ?, 'NSE_TRI', '2026-12-24T10:00:00Z')",
                (dt, round(tri_px, 4)),
            )
            for s_idx, sym in enumerate(syms):
                px = 100.0 * (1.0 + 0.0003 * d_idx + float(rng.normal(0.0, 0.01)))
                conn.execute(
                    "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
                    "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
                    "source, provenance_class, data_status) VALUES (?, ?, 'EQ', ?, ?, ?, ?, ?, 100000, "
                    "'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')",
                    (sym, dt, px, px * 1.01, px * 0.99, px, px),
                )
                conn.execute(
                    "INSERT INTO quant_factors_daily (symbol, trading_date, sessions_available, burn_in_complete, "
                    "ret_1d, ret_5d, ret_20d, ret_60d, rsi_14, sma_20, sma_50, sma_200, "
                    "vol_20d_annualized, beta_60d_nifty, volume_ratio_20d, distance_52w_high, amihud_illiq_20d) "
                    "VALUES (?, ?, 200, 1, ?, ?, ?, ?, 50.0, ?, ?, ?, 0.2, 1.0, 1.1, -0.05, 0.01)",
                    (
                        sym, dt,
                        float(rng.normal(0, 0.01)), float(rng.normal(0, 0.02)), float(rng.normal(0, 0.04)),
                        float(rng.normal(0, 0.06)), px * 0.99, px * 0.98, px * 0.95,
                    ),
                )

    models_dir = tmp_path / "models"
    manifest = run_and_verify(
        db_path=str(db_path),
        models_dir=str(models_dir),
        horizons=[5],
    )
    assert manifest["candidate_selection_policy"] == "promoted_then_net_sharpe_then_rank_ic"
    h5 = manifest["horizons"]["5D"]
    assert h5["evaluation_status"] == "COMPLETED"
    assert h5["selection_policy"] == "promoted_then_net_sharpe_then_rank_ic"
    assert isinstance(h5["failed_gates"], list) and len(h5["failed_gates"]) >= 1
    assert h5["total_fees_paid"] is not None
    assert h5["total_buy_fees"] is not None
    assert h5["total_sell_fees"] is not None
    assert h5["total_slippage_cost"] is not None
    assert abs(h5["total_fees_paid"] - (h5["total_buy_fees"] + h5["total_sell_fees"] + h5["total_slippage_cost"])) < 0.05
    assert h5["total_turnover_notional"] > 0
    assert h5["annualized_turnover_x"] > 0
    assert h5["gross_return_pct"] is not None
    assert h5["total_return_pct"] is not None
    assert isinstance(h5["per_fold_metrics"], list) and len(h5["per_fold_metrics"]) == 5
    assert all(f["test_start"] <= f["test_end"] for f in h5["per_fold_metrics"])
    assert all("net_return_pct" in f and "total_fees" in f and "turnover_notional" in f for f in h5["per_fold_metrics"])

    summary = json.loads((models_dir / "walkforward_tournament_summary.json").read_text(encoding="utf-8"))
    assert summary["overall_summary"]["candidate_selection_policy"] == "promoted_then_rank_ic_mean"
    assert len(summary["folds"]) == 5
    assert summary["folds"][0]["test_start"] != summary["folds"][1]["test_start"]
    assert summary["horizon_champions"]["5D"]["selection_policy"] == "promoted_then_rank_ic_mean"
    assert isinstance(summary["horizon_champions"]["5D"]["failed_gates"], list)


def test_evaluate_executable_portfolio_unresolved_missing_and_vendor_adjusted_fail_closed(tmp_path):
    """
    Regression for run 51954252603 audit:
    - Missing official bar without delisting_date (e.g. ARTNIRMAN 2026-11-08) -> unresolved + fail-closed
    - VENDOR_ADJUSTED-only bar (e.g. HALEOSLABS 2026-08-20) -> excluded by research filter -> unresolved + fail-closed
    - Diagnostic fields (buy/sell fees, slippage, turnover, unresolved_trade_samples) populated accurately.
    """
    import pandas as pd
    from datetime import date, timedelta
    from src.ml.training.tournament import evaluate_executable_portfolio

    db_path = tmp_path / "unres_audit.db"
    db = DatabaseManager(str(db_path))
    db.init_schema()

    cal = []
    cur = date(2026, 8, 3)
    while len(cal) < 15:
        if cur.weekday() < 5:
            cal.append(cur.isoformat())
        cur += timedelta(days=1)

    with db.write_transaction() as conn:
        extra_syms = [f"LOW{k:02d}" for k in range(8)]
        for idx_s, (sym, isin) in enumerate(
            [("GAPCO", "INE000000002"), ("VENDCO", "INE000000003"), ("GOODCO", "INE000000001")]
            + [(s, f"INE0000001{k:02d}") for k, s in enumerate(extra_syms)]
        ):
            conn.execute(
                "INSERT OR REPLACE INTO securities_master "
                "(symbol, company_name, isin, industry, sector, macro_sector, updated_at, is_active, delisting_date) "
                "VALUES (?, ?, ?, 'IT', 'Tech', 'IT', '2026-12-24T00:00:00Z', 1, NULL)",
                (sym, sym, isin),
            )
        for i, dt in enumerate(cal):
            conn.execute(
                "INSERT OR REPLACE INTO index_daily (index_name, index_type, trading_date, close, source, retrieval_timestamp) "
                "VALUES ('NIFTY 50', 'TRI', ?, ?, 'NSE_TRI', '2026-12-24T10:00:00Z')",
                (dt, 25000.0 + i * 10.0),
            )
            for sym in ["GOODCO"] + extra_syms:
                conn.execute(
                    "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
                    "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
                    "source, provenance_class, data_status) VALUES (?, ?, 'EQ', 100, 102, 99, 101, 101, 50000, "
                    "'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')",
                    (sym, dt),
                )
            if i != 3:  # GAPCO misses bar 3 completely
                conn.execute(
                    "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
                    "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
                    "source, provenance_class, data_status) VALUES ('GAPCO', ?, 'EQ', 100, 102, 99, 101, 101, 50000, "
                    "'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')",
                    (dt,),
                )
            prov = "VENDOR_ADJUSTED" if i == 3 else "EXCHANGE_OFFICIAL"
            conn.execute(
                "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
                "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
                "source, provenance_class, data_status) VALUES ('VENDCO', ?, 'EQ', 100, 102, 99, 101, 101, 50000, "
                "'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', ?, 'final_settled')",
                (dt, prov),
            )

    sig_dt = cal[0]
    signals = pd.DataFrame(
        [
            {"symbol": "GAPCO", "trading_date": sig_dt, "pred": 0.95},
            {"symbol": "VENDCO", "trading_date": sig_dt, "pred": 0.90},
            {"symbol": "GOODCO", "trading_date": sig_dt, "pred": 0.85},
        ]
        + [{"symbol": s, "trading_date": sig_dt, "pred": 0.1 + 0.01 * k} for k, s in enumerate(extra_syms)]
    )
    res = evaluate_executable_portfolio(db, signals, horizon_days=5)
    assert res["evaluation_valid"] is False
    assert res["n_unresolved_trades"] == 2
    assert res["n_resolved_trades"] == 1
    assert len(res["unresolved_trade_samples"]) == 2
    unres_syms = {s["symbol"] for s in res["unresolved_trade_samples"]}
    assert unres_syms == {"GAPCO", "VENDCO"}
    assert all(s["missing_dates"] == [cal[3]] for s in res["unresolved_trade_samples"])
    assert res["total_buy_fees"] > 0 and res["total_sell_fees"] > 0 and res["total_slippage_cost"] > 0
    assert abs(res["total_fees_paid"] - (res["total_buy_fees"] + res["total_sell_fees"] + res["total_slippage_cost"])) < 0.05
    assert res["total_turnover_notional"] > 0 and res["annualized_turnover_x"] > 0


def test_per_fold_portfolio_signal_date_attribution_across_fold_boundary(tmp_path):
    """
    Regression: trades signaled in Fold 1 that enter/exit in Fold 2 (or embargo)
    must be attributed 100% to Fold 1's signal-date cohort, and fold sums must
    reconcile with overall portfolio totals.
    """
    import pandas as pd
    from datetime import date, timedelta
    from src.ml.training.tournament import evaluate_executable_portfolio

    db_path = tmp_path / "fold_boundary.db"
    db = DatabaseManager(str(db_path))
    db.init_schema()

    cal = []
    cur = date(2026, 8, 3)
    while len(cal) < 20:
        if cur.weekday() < 5:
            cal.append(cur.isoformat())
        cur += timedelta(days=1)

    with db.write_transaction() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO securities_master "
            "(symbol, company_name, isin, industry, sector, macro_sector, updated_at, is_active, delisting_date) "
            "VALUES ('TCS', 'TCS', 'INE467B01029', 'IT', 'Tech', 'IT', '2026-12-24T00:00:00Z', 1, NULL)"
        )
        for i, dt in enumerate(cal):
            conn.execute(
                "INSERT OR REPLACE INTO index_daily (index_name, index_type, trading_date, close, source, retrieval_timestamp) "
                "VALUES ('NIFTY 50', 'TRI', ?, ?, 'NSE_TRI', '2026-12-24T10:00:00Z')",
                (dt, 25000.0 + i * 10.0),
            )
            px = 100.0 + i * 2.0  # Rising price so exit > entry
            conn.execute(
                "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
                "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
                "source, provenance_class, data_status) VALUES ('TCS', ?, 'EQ', ?, ?, ?, ?, ?, 50000, "
                "'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')",
                (dt, px, px + 1.0, px - 1.0, px, px),
            )

    # Fold 1 signal on cal[2] enters cal[3] and exits cal[7] (inside Fold 2!)
    # Fold 2 has no signals at all (cal[5]..cal[9]).
    fold_windows = [
        {"fold": 1, "test_start": cal[0], "test_end": cal[2]},
        {"fold": 2, "test_start": cal[5], "test_end": cal[9]},
    ]
    signals = pd.DataFrame([{"symbol": "TCS", "trading_date": cal[2], "pred": 0.9}])
    res = evaluate_executable_portfolio(db, signals, horizon_days=5, fold_windows=fold_windows)

    f1, f2 = res["per_fold_portfolio"]
    assert f1["attribution_rule"] == "signal_date_trade_cohort"
    assert f1["n_trades"] == 1
    assert f2["n_trades"] == 0
    assert f2["total_fees"] == 0.0
    assert f2["turnover_notional"] == 0.0
    assert f2["net_return_pct"] == 0.0

    # Fold sums reconcile with overall portfolio totals
    assert sum(f["n_trades"] for f in res["per_fold_portfolio"]) == res["n_trades"]
    assert abs(sum(f["buy_fees"] for f in res["per_fold_portfolio"]) - res["total_buy_fees"]) < 0.05
    assert abs(sum(f["sell_fees"] for f in res["per_fold_portfolio"]) - res["total_sell_fees"]) < 0.05
    assert abs(sum(f["slippage_cost"] for f in res["per_fold_portfolio"]) - res["total_slippage_cost"]) < 0.05
    assert abs(sum(f["total_fees"] for f in res["per_fold_portfolio"]) - res["total_fees_paid"]) < 0.05
    assert abs(sum(f["turnover_notional"] for f in res["per_fold_portfolio"]) - res["total_turnover_notional"]) < 0.05
    assert abs(sum(f["net_return_pct"] for f in res["per_fold_portfolio"]) - res["total_return_pct"]) < 0.01


def test_cadence_and_position_grid_outer_holdout_reproducible(tmp_path):
    """
    Verify study_cadence_and_position_grid runs a fixed cadence/position grid on an
    inner purged walk-forward window and evaluates both baseline and selected config on
    an untouched outer holdout, without mutating ml_training_runs or promotion tables.
    """
    import json
    import numpy as np
    from datetime import date, timedelta
    from scripts.study_cadence_and_position_grid import run_cadence_position_study

    db_path = tmp_path / "cadence_study.db"
    db = DatabaseManager(str(db_path))
    db.init_schema()

    rng = np.random.default_rng(11)
    cal = []
    cur = date(2025, 1, 1)
    while len(cal) < 120:
        if cur.weekday() < 5:
            cal.append(cur.isoformat())
        cur += timedelta(days=1)

    syms = [f"SYM{i:02d}" for i in range(12)]
    with db.write_transaction() as conn:
        for i, sym in enumerate(syms):
            conn.execute(
                "INSERT OR REPLACE INTO securities_master "
                "(symbol, company_name, isin, industry, sector, macro_sector, updated_at, is_active) "
                "VALUES (?, ?, ?, 'IT', 'Tech', 'IT', '2026-12-24T00:00:00Z', 1)",
                (sym, sym, f"INE0000000{i:02d}"),
            )
        tri_px = 20000.0
        for d_idx, dt in enumerate(cal):
            tri_px *= 1.0004
            conn.execute(
                "INSERT OR REPLACE INTO index_daily (index_name, index_type, trading_date, close, source, retrieval_timestamp) "
                "VALUES ('NIFTY 50', 'TRI', ?, ?, 'NSE_TRI', '2026-12-24T10:00:00Z')",
                (dt, round(tri_px, 4)),
            )
            for sym in syms:
                px = 100.0 * (1.0 + 0.0003 * d_idx + float(rng.normal(0.0, 0.01)))
                conn.execute(
                    "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
                    "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
                    "source, provenance_class, data_status) VALUES (?, ?, 'EQ', ?, ?, ?, ?, ?, 100000, "
                    "'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')",
                    (sym, dt, px, px * 1.01, px * 0.99, px, px),
                )
                conn.execute(
                    "INSERT INTO quant_factors_daily (symbol, trading_date, sessions_available, burn_in_complete, "
                    "ret_1d, ret_5d, ret_20d, ret_60d, rsi_14, sma_20, sma_50, sma_200, "
                    "vol_20d_annualized, beta_60d_nifty, volume_ratio_20d, distance_52w_high, amihud_illiq_20d) "
                    "VALUES (?, ?, 200, 1, ?, ?, ?, ?, 50.0, ?, ?, ?, 0.2, 1.0, 1.1, -0.05, 0.01)",
                    (
                        sym, dt,
                        float(rng.normal(0, 0.01)), float(rng.normal(0, 0.02)), float(rng.normal(0, 0.04)),
                        float(rng.normal(0, 0.06)), px * 0.99, px * 0.98, px * 0.95,
                    ),
                )

    out_json = tmp_path / "study_out.json"
    res = run_cadence_position_study(
        db_path=str(db_path),
        horizons=[5],
        position_grid=(10, 5),
        holdout_fraction=0.25,
        n_inner_folds=3,
        output_json=str(out_json),
    )
    assert res["promotion_eligible"] is False
    assert out_json.exists()
    h5 = res["horizons"]["5D"]
    assert h5["status"] == "COMPLETED"
    assert h5["inner_window"]["end"] < h5["holdout_window"]["start"]
    assert h5["purged_embargo_sessions"] == 5
    assert len(h5["inner_grid"]) == 4  # 2 cadences x 2 positions
    assert h5["outer_holdout_baseline"]["cadence_days"] == 1
    assert h5["outer_holdout_baseline"]["max_positions"] == 20
    assert h5["outer_holdout_selected"]["cadence_days"] in (1, 5)
    assert h5["outer_holdout_selected"]["max_positions"] in (10, 5)

    # Verify zero mutations to ml_training_runs or model_horizon_deployments
    with db.get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM ml_training_runs").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM model_horizon_deployments").fetchone()[0] == 0


def test_runtime_snapshot_partial_publish_preserves_prior_and_failed_hydrate_rolls_back(tmp_path, monkeypatch):
    """
    C-05/C-09 hardening:
    - If metadata upload fails during v2 publish, prior live (blob_v1, meta_v1) remains intact
      and cold-start resolution still succeeds with v1.
    - If hydrate_from_snapshot fails mid-stream after partial chunk inserts, it rolls back
      atomically so zero partial rows pollute fallback baked-seed hydration.
    """
    import gzip
    import hashlib
    import json
    import pytest
    from datetime import datetime, timezone
    from scripts.cloud_worker import publish_runtime_snapshot_to_azure
    from src.storage.cloud_snapshot import export_cloud_snapshot
    from src.storage.hydration import hydrate_from_snapshot, resolve_cold_start_snapshot_path

    def _make_seed(tag: str, dt_str: str, sym: str):
        s_db = DatabaseManager(str(tmp_path / f"{tag}.db"))
        s_db.init_schema()
        with s_db.write_transaction() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO securities_master "
                "(symbol, company_name, isin, industry, sector, macro_sector, updated_at, is_active) "
                "VALUES (?, ?, 'INE000000001', 'IT', 'Tech', 'IT', '2026-12-24T00:00:00Z', 1)",
                (sym, sym),
            )
            conn.execute(
                "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
                "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
                "source, provenance_class, data_status) VALUES (?, ?, 'EQ', 100, 102, 99, 101, 101, 50000, "
                "'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')",
                (sym, dt_str),
            )
        sp = tmp_path / f"{tag}.json.gz"
        export_cloud_snapshot(s_db, output_path=str(sp), max_ohlcv_days=45, max_factor_days=10)
        mp = tmp_path / f"{tag}_meta.json"
        mp.write_text(
            json.dumps(
                {
                    "exported_at": datetime.now(timezone.utc).isoformat(),
                    "snapshot_path": str(sp),
                    "snapshot_sha256": hashlib.sha256(sp.read_bytes()).hexdigest(),
                    "ohlcv_rows": 1,
                    "factor_rows": 0,
                    "max_ohlcv_date": dt_str,
                    "max_factor_date": None,
                    "snapshot_age_days": 0,
                    "max_allowed_age_days": 5,
                    "synced": True,
                }
            ),
            encoding="utf-8",
        )
        return sp, mp

    v1_snap, v1_meta = _make_seed("v1", "2026-12-23", "V1CO")
    v2_snap, v2_meta = _make_seed("v2", "2026-12-24", "V2CO")

    blob_store = {}
    fail_meta_upload = {"flag": False}

    class _FakeAz:
        def __init__(self, connection_string=None):
            pass

        @property
        def is_configured(self):
            return True

        def upload_blob(self, container, blob_name, data, content_type="application/octet-stream"):
            if fail_meta_upload["flag"] and blob_name == "cloud_seed_snapshot_export_meta.json":
                return False
            blob_store[(container, blob_name)] = data
            return True

        def download_blob(self, container, blob_name):
            return blob_store.get((container, blob_name))

    monkeypatch.setattr("src.storage.durable_state.AzureBlobClient", _FakeAz)
    r1 = publish_runtime_snapshot_to_azure(v1_snap, v1_meta)
    assert r1["blob_name"] != f"cloud_seed_snapshot_{hashlib.sha256(v2_snap.read_bytes()).hexdigest()[:12]}.json.gz"

    # Attempt v2 publish where metadata upload fails: v1 must remain cleanly resolvable
    fail_meta_upload["flag"] = True
    with pytest.raises(RuntimeError, match="Failed to upload runtime snapshot metadata"):
        publish_runtime_snapshot_to_azure(v2_snap, v2_meta)
    resolved, info = resolve_cold_start_snapshot_path(str(v1_snap), cache_dir=str(tmp_path / "c1"))
    assert info["source"] == "AZURE_DURABLE_RUNTIME_SNAPSHOT"
    assert info["max_ohlcv_date"] == "2026-12-23"

    # Mid-unpack failure inside hydrate_from_snapshot rolls back atomically (0 partial rows left)
    broken_snap = tmp_path / "broken_mid.json.gz"
    payload = {
        "securities_master": [
            {
                "symbol": "PARTIALCO",
                "company_name": "Partial",
                "isin": "INE999999999",
                "industry": "IT",
                "sector": "Tech",
                "macro_sector": "IT",
                "updated_at": "2026-12-24T00:00:00Z",
                "is_active": 1,
            }
        ],
        "ohlcv_daily": [{"symbol": "PARTIALCO"}],  # Triggers NOT NULL IntegrityError mid-unpack after securities_master insert
    }
    broken_snap.write_bytes(gzip.compress(json.dumps(payload).encode("utf-8")))
    monkeypatch.setattr("src.storage.hydration.validate_snapshot_integrity", lambda p: (True, None, {}))

    target_db = DatabaseManager(str(tmp_path / "rollback.db"))
    target_db.init_schema()
    assert hydrate_from_snapshot(target_db, str(broken_snap)) is False
    with target_db.get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM securities_master WHERE symbol='PARTIALCO'").fetchone()[0] == 0


def test_conformal_cones_adjusts_for_stock_splits(tmp_path):
    """
    A-08: Verify calibrate_and_export_conformal_cones uses CA-adjusted prices so a
    10:1 stock split does not produce fake -90% residuals that blow up conformal cones.
    """
    import numpy as np
    from datetime import date, timedelta
    from src.quant.conformal_cones import calibrate_and_export_conformal_cones

    db_path = tmp_path / "split_conf.db"
    db = DatabaseManager(str(db_path))
    db.init_schema()

    cal = []
    cur = date(2026, 1, 1)
    while len(cal) < 110:
        if cur.weekday() < 5:
            cal.append(cur.isoformat())
        cur += timedelta(days=1)

    rng = np.random.default_rng(19)
    split_ex_date = cal[60]
    with db.write_transaction() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO securities_master "
            "(symbol, company_name, isin, industry, sector, macro_sector, updated_at, is_active) "
            "VALUES ('SPLITCO', 'Split Co', 'INE000000999', 'IT', 'Tech', 'IT', '2026-12-24T00:00:00Z', 1)"
        )
        conn.execute(
            "INSERT OR REPLACE INTO corporate_action_adjustments "
            "(action_id, symbol, ex_date, record_date, action_type, ratio_from, ratio_to, split_multiplier, is_applied, source, created_at, action_category) "
            "VALUES ('SPLITCO_SPLIT_1', 'SPLITCO', ?, ?, 'SPLIT', 1.0, 10.0, 0.1, 1, 'NSE_OFFICIAL', '2026-12-24T10:00:00Z', 'CAPITAL_ACTION')",
            (split_ex_date, split_ex_date),
        )
        px = 1000.0
        for i, dt in enumerate(cal):
            conn.execute(
                "INSERT OR REPLACE INTO index_daily (index_name, trading_date, open, high, low, close, volume, index_type, source, retrieval_timestamp) "
                "VALUES ('NIFTY 50', ?, 24000, 24100, 23900, ?, 1000000, 'PRI', 'NSE_OFFICIAL', '2026-12-24T10:00:00Z')",
                (dt, 24000.0 + i * 5.0),
            )
            px *= float(1.0 + rng.normal(0.0005, 0.008))
            raw_c = px if i < 60 else px / 10.0
            conn.execute(
                "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
                "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
                "source, provenance_class, data_status) VALUES ('SPLITCO', ?, 'EQ', ?, ?, ?, ?, NULL, 100000, "
                "'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')",
                (dt, raw_c, raw_c * 1.01, raw_c * 0.99, raw_c),
            )

    payload = calibrate_and_export_conformal_cones(
        db_path=str(db_path),
        milz_path=str(tmp_path / "missing.milz"),
        hmm_state_path=tmp_path / "hmm.json",
        output_path=tmp_path / "cones.json",
    )
    found_calibrated = False
    for r, hmap in payload["quantiles_by_regime"].items():
        for h, cell in hmap.items():
            if cell.get("q_80") is not None:
                found_calibrated = True
                assert cell["raw_q_80"] < 2.5 and cell["q_80"] < 5.0, (
                    f"Unadjusted split inflated q_80 in {r}:{h}: raw={cell['raw_q_80']}, q_80={cell['q_80']}"
                )
    assert found_calibrated


def test_events_poll_endpoint_and_memory_db_invariants(tmp_path, monkeypatch):
    """
    C-04/B-09 + C-01:
    - GET /api/v1/events/poll returns {events, next_cursor, telemetry} matching frontend pollRemote contract.
    - DatabaseManager(':memory:').write_transaction() preserves _mem_conn across calls, and
      get_readonly_connection() enforces temp_store=MEMORY (2) and query_only=1.
    """
    from fastapi.testclient import TestClient
    import src.api.routes_stream as rs
    from src.api.main import app

    mem_db = DatabaseManager(":memory:")
    with mem_db.write_transaction() as conn:
        conn.execute("CREATE TABLE IF NOT EXISTS _t (id INTEGER PRIMARY KEY)")
        conn.execute("INSERT INTO _t VALUES (1)")
    with mem_db.write_transaction() as conn:
        assert conn.execute("SELECT COUNT(*) FROM _t").fetchone()[0] == 1

    iso_db = DatabaseManager(str(tmp_path / "poll_test.db"))
    iso_db.init_schema()
    with iso_db.get_readonly_connection() as rconn:
        assert rconn.execute("PRAGMA query_only;").fetchone()[0] == 1
        assert rconn.execute("PRAGMA temp_store;").fetchone()[0] == 2

    with iso_db.write_transaction() as conn:
        conn.execute(
            "INSERT INTO job_runs (job_id, job_type, idempotency_key, status, priority, payload_json, created_at) "
            "VALUES ('job-poll-1', 'INGEST', 'key-poll-1', 'FAILED', 1, '{}', '2026-12-27T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO job_events (job_id, sequence, event_type, stage, payload_json, created_at) "
            "VALUES ('job-poll-1', 1, 'TERMINAL', 'FAILED', '{\"error\": \"simulated\"}', '2026-12-27T00:00:00Z')"
        )

    monkeypatch.setattr(rs, "get_db", lambda: iso_db)
    client = TestClient(app)
    resp = client.get("/api/v1/events/poll?since_id=0")
    assert resp.status_code == 200
    body = resp.json()
    assert body["next_cursor"] >= 1
    assert isinstance(body["events"], list) and len(body["events"]) >= 1
    ev = body["events"][0]
    assert ev["event_type"] == "TERMINAL" and ev["stage"] == "FAILED"
    assert isinstance(body["telemetry"], dict) and "supervisor" in body["telemetry"]


def test_streamable_columnar_failed_hydrate_rolls_back_and_falls_back_cleanly(tmp_path, monkeypatch):
    """
    C-05/C-09 atomic hydration:
    - Streamable (line-formatted columnar) snapshot failing on a later table (ohlcv_daily)
      after inserting securities_master rolls back atomically (0 partial rows left).
    - hydrate_initial_cloud_database then falls back cleanly to the baked seed with
      zero mixed rows from the failed import.
    """
    import gzip
    import json
    from src.storage.cloud_snapshot import export_cloud_snapshot
    from src.storage.hydration import hydrate_from_snapshot, hydrate_initial_cloud_database

    # 1. Valid baked seed
    baked_db = DatabaseManager(str(tmp_path / "baked_src.db"))
    baked_db.init_schema()
    with baked_db.write_transaction() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO securities_master "
            "(symbol, company_name, isin, industry, sector, macro_sector, updated_at, is_active) "
            "VALUES ('BAKEDCO', 'Baked Co', 'INE000000111', 'IT', 'Tech', 'IT', '2026-12-24T00:00:00Z', 1)"
        )
        conn.execute(
            "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
            "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
            "source, provenance_class, data_status) VALUES ('BAKEDCO', '2026-12-24', 'EQ', 100, 101, 99, 100, 100, 1000, "
            "'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')"
        )
    baked_snap = tmp_path / "baked_seed.json.gz"
    export_cloud_snapshot(baked_db, output_path=str(baked_snap), max_ohlcv_days=45, max_factor_days=10)

    # 2. Streamable (line-formatted columnar) broken snapshot: valid securities_master, invalid ohlcv_daily
    stream_lines = [
        "{",
        '"securities_master": {',
        '"__cols__": ["symbol", "company_name", "isin", "industry", "sector", "macro_sector", "updated_at", "is_active"],',
        '"__rows__": [',
        json.dumps(["STREAMFAILCO", "Stream Fail", "INE999999888", "IT", "Tech", "IT", "2026-12-24T00:00:00Z", 1]),
        "]",
        "},",
        '"ohlcv_daily": {',
        '"__cols__": ["symbol"],',
        '"__rows__": [',
        json.dumps(["STREAMFAILCO"]),
        "]",
        "}",
        "}",
    ]
    broken_stream_snap = tmp_path / "broken_stream.json.gz"
    broken_stream_snap.write_bytes(gzip.compress("\n".join(stream_lines).encode("utf-8")))
    monkeypatch.setattr("src.storage.hydration.validate_snapshot_integrity", lambda p: (True, None, {}))

    target_db = DatabaseManager(str(tmp_path / "stream_rollback.db"))
    target_db.init_schema()
    assert hydrate_from_snapshot(target_db, str(broken_stream_snap)) is False
    with target_db.get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM securities_master WHERE symbol='STREAMFAILCO'").fetchone()[0] == 0

    # Verify fallback to baked seed via hydrate_initial_cloud_database
    monkeypatch.setattr(
        "src.storage.hydration.resolve_cold_start_snapshot_path",
        lambda baked: (str(broken_stream_snap), {"source": "AZURE_DURABLE_RUNTIME_SNAPSHOT"}),
    )
    fallback_db_path = tmp_path / "fallback_clean.db"
    monkeypatch.setattr("src.storage.hydration.SNAPSHOT_PATH", str(baked_snap))
    stats = hydrate_initial_cloud_database(str(fallback_db_path))
    assert stats["hydrated_from_snapshot"] is True
    assert stats["snapshot_source"]["source"] == "LOCAL_BAKED_SEED"
    assert stats["snapshot_source"]["reason"] == "azure_hydrate_failed"
    fallback_db = DatabaseManager(str(fallback_db_path))
    with fallback_db.get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM securities_master WHERE symbol='STREAMFAILCO'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM securities_master WHERE symbol='BAKEDCO'").fetchone()[0] == 1


def test_conformal_cones_dividend_already_adjusted_and_heldout_coverage(tmp_path):
    """
    A-08 deterministic coverage & CA-adjustment checks:
    - Dividend in corporate_action_adjustments adjusts raw close once.
    - Already split-adjusted close is NOT double-adjusted even when SPLIT exists.
    - Missing CA row with pre-adjusted db_adj_close preserves db_adj_close.
    - Purged chronological calibration achieves empirical 80% coverage within finite-sample bounds.
    """
    import numpy as np
    from datetime import date, timedelta
    from src.quant.conformal_cones import calibrate_and_export_conformal_cones, calibrate_regime_conformal_cell

    db_path = tmp_path / "ca_all.db"
    db = DatabaseManager(str(db_path))
    db.init_schema()

    cal = []
    cur = date(2026, 1, 1)
    while len(cal) < 110:
        if cur.weekday() < 5:
            cal.append(cur.isoformat())
        cur += timedelta(days=1)

    rng = np.random.default_rng(7)
    ex_dt = cal[55]
    with db.write_transaction() as conn:
        for sym in ("DIVCO", "ALREADYADJ", "MISSINGCA"):
            conn.execute(
                "INSERT OR REPLACE INTO securities_master "
                "(symbol, company_name, isin, industry, sector, macro_sector, updated_at, is_active) "
                "VALUES (?, ?, 'INE000000777', 'IT', 'Tech', 'IT', '2026-12-24T00:00:00Z', 1)",
                (sym, sym),
            )
        conn.execute(
            "INSERT OR REPLACE INTO corporate_action_adjustments "
            "(action_id, symbol, ex_date, record_date, action_type, ratio_from, ratio_to, split_multiplier, is_applied, source, created_at, action_category) "
            "VALUES ('DIV1', 'DIVCO', ?, ?, 'DIVIDEND', 1.0, 1.0, 0.85, 1, 'NSE_OFFICIAL', '2026-12-24T10:00:00Z', 'DIVIDEND')",
            (ex_dt, ex_dt),
        )
        conn.execute(
            "INSERT OR REPLACE INTO corporate_action_adjustments "
            "(action_id, symbol, ex_date, record_date, action_type, ratio_from, ratio_to, split_multiplier, is_applied, source, created_at, action_category) "
            "VALUES ('ALREADY1', 'ALREADYADJ', ?, ?, 'SPLIT', 1.0, 10.0, 0.1, 1, 'NSE_OFFICIAL', '2026-12-24T10:00:00Z', 'CAPITAL_ACTION')",
            (ex_dt, ex_dt),
        )

        p1, p2, p3 = 500.0, 200.0, 1000.0
        for i, dt in enumerate(cal):
            conn.execute(
                "INSERT OR REPLACE INTO index_daily (index_name, trading_date, open, high, low, close, volume, index_type, source, retrieval_timestamp) "
                "VALUES ('NIFTY 50', ?, 24000, 24100, 23900, ?, 1000000, 'PRI', 'NSE_OFFICIAL', '2026-12-24T10:00:00Z')",
                (dt, 24000.0 + i * 4.0),
            )
            p1 *= float(1.0 + rng.normal(0.0005, 0.008))
            p2 *= float(1.0 + rng.normal(0.0005, 0.008))
            p3 *= float(1.0 + rng.normal(0.0005, 0.008))
            raw_div = p1 if i < 55 else p1 * 0.85
            raw_missing = p3 if i < 55 else p3 / 10.0
            adj_missing = p3 / 10.0
            for sym, rc, ac in (("DIVCO", raw_div, None), ("ALREADYADJ", p2, p2), ("MISSINGCA", raw_missing, adj_missing)):
                conn.execute(
                    "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
                    "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
                    "source, provenance_class, data_status) VALUES (?, ?, 'EQ', ?, ?, ?, ?, ?, 100000, "
                    "'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')",
                    (sym, dt, rc, rc * 1.01, rc * 0.99, rc, ac),
                )

    payload = calibrate_and_export_conformal_cones(
        db_path=str(db_path),
        milz_path=str(tmp_path / "missing.milz"),
        hmm_state_path=tmp_path / "hmm.json",
        output_path=tmp_path / "cones_all.json",
    )
    calibrated = [c for hmap in payload["quantiles_by_regime"].values() for c in hmap.values() if c.get("rolling_60_coverage_80") is not None]
    assert len(calibrated) >= 1
    for c in calibrated:
        assert c["raw_q_80"] < 2.5

    # Purged chronological coverage on stationary normal data (n_sessions=200, eval_sessions=60, 10-session purge)
    # Binomial 99.9% CI for p=0.80, n=60 is ~[0.62, 0.96]
    stat_dates = np.array([f"2026-{i:04d}" for i in range(200)])
    stat_sig = np.full(200, 0.02)
    stat_res = np.random.default_rng(101).normal(0.0, 0.02, size=200)
    stat_cell = calibrate_regime_conformal_cell(stat_res, stat_sig, trading_dates=stat_dates, purge_sessions=10)
    assert 0.65 <= stat_cell["rolling_60_coverage_80"] <= 0.95


def test_events_poll_cursor_advancement_filtering_and_malformed_payload(tmp_path, monkeypatch):
    """
    C-04 backend /events/poll contract:
    - Returns events strictly with event_id > since_id in ascending order.
    - Empty subsequent poll preserves next_cursor == since_id.
    - job_id query filter isolates job streams, and malformed payload_json degrades safely to {}.
    """
    from fastapi.testclient import TestClient
    import src.api.routes_stream as rs
    from src.api.main import app

    iso_db = DatabaseManager(str(tmp_path / "poll_cursor.db"))
    iso_db.init_schema()
    with iso_db.write_transaction() as conn:
        for jid in ("job-a", "job-b"):
            conn.execute(
                "INSERT INTO job_runs (job_id, job_type, idempotency_key, status, priority, payload_json, created_at) "
                "VALUES (?, 'INGEST', ?, 'RUNNING', 1, '{}', '2026-12-27T00:00:00Z')",
                (jid, f"key-{jid}"),
            )
        conn.execute(
            "INSERT INTO job_events (job_id, sequence, event_type, stage, payload_json, created_at) "
            "VALUES ('job-a', 1, 'PROGRESS', 'FETCH', '{\"progress_pct\": 25}', '2026-12-27T00:00:01Z')"
        )
        conn.execute(
            "INSERT INTO job_events (job_id, sequence, event_type, stage, payload_json, created_at) "
            "VALUES ('job-b', 1, 'STATE_CHANGE', 'CANCELLED', '{bad-json', '2026-12-27T00:00:02Z')"
        )
        conn.execute(
            "INSERT INTO job_events (job_id, sequence, event_type, stage, payload_json, created_at) "
            "VALUES ('job-a', 2, 'TERMINAL', 'COMPLETED', '{\"result\": {\"ok\": true}}', '2026-12-27T00:00:03Z')"
        )

    monkeypatch.setattr(rs, "get_db", lambda: iso_db)
    client = TestClient(app)

    r1 = client.get("/api/v1/events/poll?since_id=0").json()
    assert [e["event_id"] for e in r1["events"]] == sorted(e["event_id"] for e in r1["events"])
    assert len(r1["events"]) == 3
    assert r1["events"][1]["payload"] == {}  # malformed JSON tolerated
    c1 = r1["next_cursor"]
    assert c1 == r1["events"][-1]["event_id"]

    # Repeated poll with current cursor returns empty events and preserves cursor
    r2 = client.get(f"/api/v1/events/poll?since_id={c1}").json()
    assert r2["events"] == []
    assert r2["next_cursor"] == c1

    # Filtered poll by job_id
    r_filt = client.get("/api/v1/events/poll?since_id=0&job_id=job-b").json()
    assert len(r_filt["events"]) == 1
    assert r_filt["events"][0]["job_id"] == "job-b"
    assert r_filt["telemetry"] is None


def test_data_readiness_endpoint_separates_official_vendor_and_missing_factors(tmp_path, monkeypatch):
    """
    A-02 / A-03 contract:
    GET /api/v1/system/data-readiness separates EXCHANGE_OFFICIAL research-eligible
    OHLCV from VENDOR_ADJUSTED rows and transitions PARTIAL -> READY when missing
    quant_factors_daily rows are populated.
    """
    from fastapi.testclient import TestClient
    import src.api.routes_market as rm
    from src.api.main import app

    db_path = tmp_path / "readiness.db"
    db = DatabaseManager(str(db_path))
    db.init_schema()
    with db.write_transaction() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO securities_master "
            "(symbol, company_name, isin, industry, sector, macro_sector, updated_at, is_active) "
            "VALUES ('RDYCO', 'Ready Co', 'INE000000333', 'IT', 'Tech', 'IT', '2026-12-24T00:00:00Z', 1)"
        )
        conn.execute(
            "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
            "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
            "source, provenance_class, data_status) VALUES ('RDYCO', '2026-12-23', 'EQ', 100, 102, 99, 101, 101, 1000, "
            "'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')"
        )
        conn.execute(
            "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
            "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
            "source, provenance_class, data_status) VALUES ('RDYCO', '2026-12-24', 'EQ', 101, 103, 100, 102, 102, 1000, "
            "'VENDOR_ADJUSTED', 0, 1, 0, 0, 'YFINANCE', 'VENDOR_ADJUSTED', 'provisional')"
        )

    monkeypatch.setattr(rm, "DATABASE_PATH", str(db_path))
    client = TestClient(app)

    r_partial = client.get("/api/v1/system/data-readiness").json()
    assert r_partial["readiness_status"] == "PARTIAL"
    assert r_partial["official_eligible_ohlcv_rows"] == 1
    assert r_partial["vendor_adjusted_rows"] == 1
    assert r_partial["missing_factor_count"] == 1

    with db.write_transaction() as conn:
        conn.execute(
            "INSERT INTO quant_factors_daily (symbol, trading_date, ret_20d) "
            "VALUES ('RDYCO', '2026-12-23', 0.05)"
        )

    r_ready = client.get("/api/v1/system/data-readiness").json()
    assert r_ready["readiness_status"] == "READY"
    assert r_ready["missing_factor_count"] == 0
    assert r_ready["latest_official_date"] == "2026-12-23"


def test_web_push_unsubscribe_api_deletes_subscription_and_surfaces_storage_failure(monkeypatch):
    """B-10 contract: frontend DELETE /push/subscribe reaches an authenticated backend route."""
    from fastapi.testclient import TestClient
    import src.api.routes_push as rp
    from src.api.main import app

    removed = []
    monkeypatch.setattr(rp, "remove_subscription", lambda endpoint: removed.append(endpoint) or True)
    app.dependency_overrides[rp.verify_ui_session_or_api_key] = lambda: "test-session"
    try:
        client = TestClient(app)
        response = client.request(
            "DELETE",
            "/api/v1/push/subscribe",
            json={"endpoint": "https://push.example.test/subscription/123"},
        )
        assert response.status_code == 200
        assert response.json() == {"status": "unsubscribed"}
        assert removed == ["https://push.example.test/subscription/123"]

        monkeypatch.setattr(rp, "remove_subscription", lambda endpoint: False)
        failed = client.request(
            "DELETE",
            "/api/v1/push/subscribe",
            json={"endpoint": "https://push.example.test/subscription/456"},
        )
        assert failed.status_code == 500
        assert failed.json()["detail"] == "Failed to remove push subscription"
    finally:
        app.dependency_overrides.pop(rp.verify_ui_session_or_api_key, None)


def test_policy_optimizer_includes_slippage_and_sqlite_equity_panel(tmp_path):
    """
    A-08 policy alignment:
    - run_policy_optimization falls back to SQLITE_EQUITY_PANEL when MILZ is absent.
    - Includes canonical DEFAULT_SLIPPAGE_RATE (20 bps round-trip) in fee drag & net EV.
    """
    import numpy as np
    from datetime import date, timedelta
    from src.portfolio.fee_engine import DEFAULT_SLIPPAGE_RATE, PROFILE_ZERO, calculate_roundtrip_friction
    from src.quant.policy_optimizer import run_policy_optimization

    db_path = tmp_path / "policy_sq.db"
    db = DatabaseManager(str(db_path))
    db.init_schema()
    cal = []
    cur = date(2026, 1, 1)
    while len(cal) < 200:
        if cur.weekday() < 5:
            cal.append(cur.isoformat())
        cur += timedelta(days=1)

    rng = np.random.default_rng(99)
    with db.write_transaction() as conn:
        for s_idx, sym in enumerate(("EQ1", "EQ2", "EQ3", "EQ4")):
            conn.execute(
                "INSERT OR REPLACE INTO securities_master "
                "(symbol, company_name, isin, industry, sector, macro_sector, updated_at, is_active) "
                "VALUES (?, ?, ?, 'IT', 'Tech', 'IT', '2026-12-24T00:00:00Z', 1)",
                (sym, sym, f"INE00000055{s_idx}"),
            )
            px = 500.0
            for i, dt in enumerate(cal):
                px *= float(1.0 + rng.normal(0.0004, 0.012))
                conn.execute(
                    "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
                    "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
                    "source, provenance_class, data_status) VALUES (?, ?, 'EQ', ?, ?, ?, ?, ?, 50000, "
                    "'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')",
                    (sym, dt, px, px * 1.01, px * 0.99, px, px),
                )
        for i, dt in enumerate(cal):
            conn.execute(
                "INSERT OR REPLACE INTO index_daily (index_name, trading_date, open, high, low, close, volume, index_type, source, retrieval_timestamp) "
                "VALUES ('NIFTY 50', ?, 24000, 24100, 23900, ?, 1000000, 'PRI', 'NSE_OFFICIAL', '2026-12-24T10:00:00Z')",
                (dt, 24000.0 + i * 5.0),
            )

    res = run_policy_optimization(
        db_path=str(db_path),
        milz_path=str(tmp_path / "missing.milz"),
        hmm_state_path=tmp_path / "hmm.json",
        output_path=tmp_path / "policy.json",
        n_paths=500,
    )
    assert res["return_source"] == "SQLITE_EQUITY_PANEL"
    assert res["slippage_rate_per_side"] == DEFAULT_SLIPPAGE_RATE
    stat_only_2500 = float(calculate_roundtrip_friction(2500.0, 2500.0, profile=PROFILE_ZERO).total_friction)
    expected_drag_2500 = round(((stat_only_2500 + 2.0 * 2500.0 * DEFAULT_SLIPPAGE_RATE) / 2500.0) * 100.0, 4)
    sample_ticket = next(iter(res["policies_by_regime"].values()))["2500"]
    assert sample_ticket["observed_ticket_fee_drag_pct"] == expected_drag_2500


def test_runtime_publish_dry_run_and_ci_partition_gate(tmp_path, monkeypatch):
    """C-05/C-09 dry-run publish validates without Azure credentials."""
    import hashlib
    import json
    from datetime import datetime, timezone
    from scripts.cloud_worker import publish_runtime_snapshot_to_azure
    from src.storage.cloud_snapshot import export_cloud_snapshot

    monkeypatch.delenv("AZURE_STORAGE_CONNECTION_STRING", raising=False)
    s_db = DatabaseManager(str(tmp_path / "dry_pub.db"))
    s_db.init_schema()
    with s_db.write_transaction() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO securities_master "
            "(symbol, company_name, isin, industry, sector, macro_sector, updated_at, is_active) "
            "VALUES ('DRYCO', 'Dry Co', 'INE000000444', 'IT', 'Tech', 'IT', '2026-12-24T00:00:00Z', 1)"
        )
        conn.execute(
            "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
            "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
            "source, provenance_class, data_status) VALUES ('DRYCO', '2026-12-24', 'EQ', 100, 101, 99, 100, 100, 1000, "
            "'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')"
        )
    sp = tmp_path / "dry_pub.json.gz"
    export_cloud_snapshot(s_db, output_path=str(sp), max_ohlcv_days=45, max_factor_days=10)
    mp = tmp_path / "dry_pub_meta.json"
    mp.write_text(
        json.dumps(
            {
                "exported_at": datetime.now(timezone.utc).isoformat(),
                "snapshot_path": str(sp),
                "snapshot_sha256": hashlib.sha256(sp.read_bytes()).hexdigest(),
                "ohlcv_rows": 1,
                "factor_rows": 0,
                "max_ohlcv_date": "2026-12-24",
                "max_factor_date": None,
                "snapshot_age_days": 0,
                "max_allowed_age_days": 5,
                "synced": True,
            }
        ),
        encoding="utf-8",
    )
    res = publish_runtime_snapshot_to_azure(sp, mp, dry_run=True)
    assert res["dry_run"] is True
    assert res["ohlcv_rows"] == 1
    assert res["max_ohlcv_date"] == "2026-12-24"


def test_preloaded_market_data_parity_and_concentration_diagnostics(tmp_path):
    """
    A-05 evaluation speed & concentration parity:
    evaluate_executable_portfolio(..., preloaded_market_data=load_executable_market_data(db))
    produces identical results to preloaded_market_data=None and populates concentration fields.
    """
    from datetime import date, timedelta
    import pandas as pd
    from src.ml.training.tournament import evaluate_executable_portfolio, load_executable_market_data

    db_path = tmp_path / "preload_parity.db"
    db = DatabaseManager(str(db_path))
    db.init_schema()
    cal = []
    cur = date(2026, 1, 1)
    while len(cal) < 35:
        if cur.weekday() < 5:
            cal.append(cur.isoformat())
        cur += timedelta(days=1)

    with db.write_transaction() as conn:
        for idx, sym in enumerate(("CONC1", "CONC2", "CONC3", "CONC4", "CONC5")):
            conn.execute(
                "INSERT OR REPLACE INTO securities_master "
                "(symbol, company_name, isin, industry, sector, macro_sector, updated_at, is_active) "
                "VALUES (?, ?, ?, 'IT', 'Tech', 'IT', '2026-12-24T00:00:00Z', 1)",
                (sym, sym, f"INE00000060{idx}"),
            )
            for j, dt in enumerate(cal):
                px = 100.0 + idx * 5.0 + j * 0.5
                conn.execute(
                    "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
                    "price_basis, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_training, is_eligible_for_backtest, "
                    "source, provenance_class, data_status) VALUES (?, ?, 'EQ', ?, ?, ?, ?, ?, 100000, "
                    "'RAW_EXCHANGE', 0, 1, 1, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled')",
                    (sym, dt, px, px + 1.0, px - 1.0, px, px),
                )
        for j, dt in enumerate(cal):
            conn.execute(
                "INSERT OR REPLACE INTO index_daily (index_name, trading_date, open, high, low, close, volume, index_type, source, retrieval_timestamp) "
                "VALUES ('NIFTY 50', ?, 24000, 24100, 23900, ?, 1000000, 'TRI', 'NSE_OFFICIAL', '2026-12-24T10:00:00Z')",
                (dt, 24000.0 + j * 2.0),
            )

    sig_rows = []
    for dt in cal[:20]:
        for idx, sym in enumerate(("CONC1", "CONC2", "CONC3", "CONC4", "CONC5")):
            sig_rows.append({"symbol": sym, "trading_date": dt, "pred": float(idx + 1)})
    sig_df = pd.DataFrame(sig_rows)

    res_direct = evaluate_executable_portfolio(db, sig_df, horizon_days=5, max_positions_per_tranche=2)
    mkt = load_executable_market_data(db)
    res_preloaded = evaluate_executable_portfolio(
        db, sig_df, horizon_days=5, max_positions_per_tranche=2, preloaded_market_data=mkt
    )
    assert res_direct == res_preloaded
    assert res_preloaded["unique_traded_symbols"] >= 1
    assert res_preloaded["avg_positions_per_tranche"] > 0.0
    assert 0.0 < res_preloaded["max_single_symbol_notional_share_pct"] <= 100.0


def test_huber_candidate_train_serve_parity_and_promotion_gates_unchanged(tmp_path):
    """
    A-05 Huber artifact loading & serving parity:
    - HuberRegressor is included in WalkForwardMLTrainer candidate pool, loads via
      _load_verified_champion_artifact with SHA-256 + schema verification, and serves
      predictions through predict_for_symbol with train/serve parity.
    - Serving fails closed on checksum tampering (ARTIFACT_CHECKSUM_MISMATCH) and
      when a champion row is marked NOT_PROMOTED (NO_PROMOTED_CHAMPION).
    """
    import hashlib
    import json
    from datetime import date, timedelta
    from pathlib import Path
    import joblib
    import numpy as np
    from sklearn.linear_model import HuberRegressor
    from src.quant.ml_trainer import (
        FEATURE_COLUMNS_8,
        FEATURE_SCHEMA_VERSION,
        WalkForwardMLTrainer,
        _forecast_cache,
        _forecast_cache_lock,
        _precomputed_forecasts,
        _precomputed_forecasts_lock,
        build_raw_ml_features_df,
        apply_cross_sectional_rank_transform,
        _load_verified_factor_panel_sqlite,
        _attach_news_sentiment_feature,
    )
    from src.storage.database import DatabaseManager

    db = DatabaseManager(tmp_path / "huber_serve.db")
    db.init_schema()
    symbols = [f"HUBER{i}" for i in range(6)]
    start = date(2026, 1, 1)
    dates = [(start + timedelta(days=i)).isoformat() for i in range(65)]
    last_date = dates[-1]

    with db.get_connection() as conn:
        for idx, sym in enumerate(symbols):
            conn.execute(
                """
                INSERT INTO securities_master
                    (symbol, isin, company_name, sector, industry, macro_sector, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (sym, f"INE00000000{idx}", f"Huber Test {idx}", "IT", "Software", "Technology", "2026-12-27T00:00:00Z"),
            )
            base_px = 100.0 + idx * 15.0
            for d_i, td in enumerate(dates):
                px = base_px + d_i * 0.5
                conn.execute(
                    """
                    INSERT INTO ohlcv_daily
                        (symbol, trading_date, series, open, high, low, close, adj_close, volume,
                         source, provenance_class, price_basis, data_status, is_synthetic,
                         is_eligible_for_training, is_eligible_for_live_analytics)
                    VALUES (?, ?, 'EQ', ?, ?, ?, ?, ?, ?, 'nse_bhavcopy', 'EXCHANGE_OFFICIAL',
                            'RAW_EXCHANGE', 'final_settled', 0, 1, 1)
                    """,
                    (sym, td, px, px * 1.01, px * 0.99, px, px, 100000 + idx * 5000),
                )
            conn.execute(
                """
                INSERT INTO quant_factors_daily
                    (symbol, trading_date, sma_20, sma_50, sma_200, rsi_14,
                     ret_5d, ret_20d, vol_20d_annualized,
                     sessions_available, is_orphaned)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 65, 0)
                """,
                (
                    sym,
                    last_date,
                    base_px + 10.0,
                    base_px + 5.0,
                    base_px,
                    50.0 + idx * 3.0,
                    0.01 + idx * 0.002,
                    0.02 + idx * 0.01,
                    0.18 + idx * 0.02,
                ),
            )

    rng = np.random.default_rng(17)
    X_train = rng.uniform(0.0, 1.0, size=(80, len(FEATURE_COLUMNS_8)))
    y_train = 0.02 * X_train[:, 0] - 0.01 * X_train[:, 1] + 0.005
    huber = HuberRegressor(alpha=10.0, max_iter=200).fit(X_train, y_train)

    models_dir = tmp_path / "models"
    models_dir.mkdir(parents=True, exist_ok=True)
    art_path = models_dir / "ml_champion_5d.joblib"
    sha_path = models_dir / "ml_champion_5d.sha256"
    payload = {
        "model": huber,
        "feature_cols": list(FEATURE_COLUMNS_8),
        "feature_schema_version": FEATURE_SCHEMA_VERSION,
        "run_id": "test_huber_5d_run",
        "horizon_days": 5,
        "model_family": "Huber",
        "train_start_date": dates[0],
        "train_end_date": last_date,
        "total_samples": 80,
        "oos_rank_ic_mean": 0.05,
        "oos_net_sharpe": 1.2,
        "oos_dsr": 0.96,
        "trained_at": "2026-12-27T00:00:00Z",
    }
    joblib.dump(payload, art_path)
    expected_sha = hashlib.sha256(art_path.read_bytes()).hexdigest()
    sha_path.write_text(expected_sha, encoding="utf-8")

    with db.get_connection() as conn:
        conn.execute(
            """
            INSERT INTO ml_training_runs
                (run_id, horizon_days, model_family, train_start_date, train_end_date,
                 total_samples, unique_symbols, oos_ic_mean, oos_rank_ic_mean, oos_ic_ir,
                 oos_hit_rate_pct, top_decile_spread_bps, feature_weights_json,
                 hyperparameters_json, is_champion, trained_at)
            VALUES (?, 5, 'Huber', ?, ?, 80, 6, 0.04, 0.05, 0.5, 55.0, 45.0, '{}', ?, 1, ?)
            """,
            (
                "test_huber_5d_run",
                dates[0],
                last_date,
                json.dumps({"promotion_verdict": "PROMOTED"}),
                "2026-12-27T00:00:00Z",
            ),
        )
        panel_df = _load_verified_factor_panel_sqlite(conn, trading_date=last_date)

    panel_with_sent = _attach_news_sentiment_feature(panel_df, db)
    panel_raw = build_raw_ml_features_df(panel_with_sent)
    panel_ranked = apply_cross_sectional_rank_transform(panel_raw, FEATURE_COLUMNS_8)
    sym_row = panel_ranked[panel_ranked["symbol"] == "HUBER0"].iloc[0]
    X_sym = np.array([[float(sym_row[k]) for k in FEATURE_COLUMNS_8]], dtype=np.float32)
    expected_pct = round(float(huber.predict(X_sym)[0]) * 100.0, 2)

    with _forecast_cache_lock:
        _forecast_cache.clear()
    with _precomputed_forecasts_lock:
        _precomputed_forecasts.clear()

    trainer = WalkForwardMLTrainer(db=db, models_dir=models_dir)
    loaded_art, load_err = trainer._load_verified_champion_artifact(5)
    assert load_err is None
    assert loaded_art is not None
    assert loaded_art["model_family"] == "Huber"
    assert loaded_art["artifact_checksum"] == expected_sha

    res = trainer.predict_for_symbol("HUBER0")
    assert res["valid"] is True
    assert res["status"] == "VALID"
    assert res["forecasts"]["5D"]["model"] == "Huber"
    assert res["forecasts"]["5D"]["valid"] is True
    assert res["forecasts"]["5D"]["expected_return_pct"] == expected_pct

    # Tampered SHA must fail closed in both loader and serving path
    sha_path.write_text("0" * 64, encoding="utf-8")
    tampered_art, tampered_err = trainer._load_verified_champion_artifact(5)
    assert tampered_art is None
    assert tampered_err == "ARTIFACT_CHECKSUM_MISMATCH"

    res_tampered = trainer.predict_for_symbol("HUBER1")
    assert res_tampered["valid"] is False
    assert res_tampered["forecasts"]["5D"]["reason"] == "ARTIFACT_CHECKSUM_MISMATCH"

    # Unpromoted champion row must fail closed in serving even with a valid artifact
    sha_path.write_text(expected_sha, encoding="utf-8")
    with db.get_connection() as conn:
        conn.execute(
            "UPDATE ml_training_runs SET hyperparameters_json = ? WHERE run_id = ?",
            (json.dumps({"promotion_verdict": "NOT_PROMOTED"}), "test_huber_5d_run"),
        )
    res_unpromoted = trainer.predict_for_symbol("HUBER2")
    assert res_unpromoted["valid"] is False
    assert res_unpromoted["status"] == "NOT_PROMOTED"
    assert res_unpromoted["reason"] == "NO_PROMOTED_CHAMPION"

    trainer_src = Path("src/quant/ml_trainer.py").read_text(encoding="utf-8")
    assert '"Huber": HuberRegressor(' in trainer_src


def test_policy_loader_validation_and_slippage_single_count_guard(tmp_path):
    """
    A-08 hermetic validation & slippage guard:
    - Exact statutory + two-sided DEFAULT_SLIPPAGE_RATE arithmetic without double-counting.
    - Deterministic seeded evaluate_policy_grid_for_regime output.
    - Explicit fail-closed status codes for missing, malformed, unsupported-version,
      stale, non-authoritative, invalid-regime, and invalid-ticket policy lookups.
    """
    import json
    from datetime import datetime, timedelta, timezone
    import numpy as np
    from src.portfolio.fee_engine import DEFAULT_SLIPPAGE_RATE
    from src.quant.policy_optimizer import (
        clear_policy_cache,
        evaluate_policy_grid_for_regime,
        load_optimal_execution_policy_with_status,
    )

    clear_policy_cache()
    rng = np.random.default_rng(7)
    rets = rng.normal(0.0005, 0.015, size=250)

    g_zero = evaluate_policy_grid_for_regime(rets, "HIGH_VOL_CHOP", n_paths=500, seed=42, slippage_rate=0.0)
    g_slip_a = evaluate_policy_grid_for_regime(rets, "HIGH_VOL_CHOP", n_paths=500, seed=42, slippage_rate=DEFAULT_SLIPPAGE_RATE)
    g_slip_b = evaluate_policy_grid_for_regime(rets, "HIGH_VOL_CHOP", n_paths=500, seed=42, slippage_rate=DEFAULT_SLIPPAGE_RATE)

    assert json.dumps(g_slip_a, sort_keys=True) == json.dumps(g_slip_b, sort_keys=True)
    diff_pct = g_slip_a["5000"]["observed_ticket_fee_drag_pct"] - g_zero["5000"]["observed_ticket_fee_drag_pct"]
    assert abs(diff_pct - (2.0 * DEFAULT_SLIPPAGE_RATE * 100.0)) < 1e-3

    # Missing file
    ent, st = load_optimal_execution_policy_with_status("HIGH_VOL_CHOP", 5000.0, path=tmp_path / "missing.json")
    assert ent is None and st == "POLICY_FILE_MISSING"

    # Malformed JSON
    bad_p = tmp_path / "bad.json"
    bad_p.write_text("{not-json", encoding="utf-8")
    ent, st = load_optimal_execution_policy_with_status("HIGH_VOL_CHOP", 5000.0, path=bad_p)
    assert ent is None and st == "POLICY_MALFORMED"

    # Invalid regime / ticket
    pol_p = tmp_path / "pol.json"
    valid_payload = {
        "version": "1.1.0",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "return_source": "SQLITE_EQUITY_PANEL",
        "provenance_class": "EXCHANGE_OFFICIAL",
        "policies_by_regime": {
            "HIGH_VOL_CHOP": {"5000": dict(g_slip_a["5000"], action_mode="ABSTAIN_CASH")},
            "LOW_VOL_TREND": {"5000": dict(g_slip_a["5000"], action_mode="ACTIVE")},
        },
    }
    pol_p.write_text(json.dumps(valid_payload), encoding="utf-8")

    assert load_optimal_execution_policy_with_status("BOGUS", 5000.0, path=pol_p) == (None, "INVALID_REGIME")
    assert load_optimal_execution_policy_with_status("HIGH_VOL_CHOP", 0.0, path=pol_p) == (None, "INVALID_TICKET_SIZE")
    assert load_optimal_execution_policy_with_status("HIGH_VOL_CHOP", float("nan"), path=pol_p) == (None, "INVALID_TICKET_SIZE")

    # Unsupported version
    bad_ver = dict(valid_payload, version="9.9.9")
    bad_ver_p = tmp_path / "bad_ver.json"
    bad_ver_p.write_text(json.dumps(bad_ver), encoding="utf-8")
    assert load_optimal_execution_policy_with_status("HIGH_VOL_CHOP", 5000.0, path=bad_ver_p) == (None, "POLICY_UNSUPPORTED_VERSION")

    # Stale timestamp
    stale = dict(valid_payload, generated_at=(datetime.now(timezone.utc) - timedelta(days=250)).isoformat())
    stale_p = tmp_path / "stale.json"
    stale_p.write_text(json.dumps(stale), encoding="utf-8")
    assert load_optimal_execution_policy_with_status("HIGH_VOL_CHOP", 5000.0, path=stale_p) == (None, "POLICY_STALE")

    # Non-authoritative source when required
    proxy = dict(valid_payload, return_source="NIFTY_50_INDEX", provenance_class="INDEX_PROXY")
    proxy_p = tmp_path / "proxy.json"
    proxy_p.write_text(json.dumps(proxy), encoding="utf-8")
    assert load_optimal_execution_policy_with_status(
        "HIGH_VOL_CHOP", 5000.0, path=proxy_p, require_authoritative_source=True
    ) == (None, "POLICY_NON_AUTHORITATIVE_SOURCE")

    # Valid lookup preserves ABSTAIN_CASH
    ent, st = load_optimal_execution_policy_with_status(
        "HIGH_VOL_CHOP", 5000.0, path=pol_p, require_authoritative_source=True
    )
    assert st == "OK" and ent is not None and ent["action_mode"] == "ABSTAIN_CASH"


def test_position_sizer_and_api_enforce_abstain_cash_and_explicit_fallback(tmp_path, monkeypatch):
    """
    A-08 end-to-end consumer enforcement:
    - FrictionAwarePositionSizer vetoes trades when policy action_mode == ABSTAIN_CASH.
    - FrictionAwarePositionSizer approves valid setups when action_mode == ACTIVE.
    - Missing policy surfaces explicit fallback status (or fails closed when configured).
    - /api/v1/regime/state surfaces execution_policy.action_mode.
    - run_policy_optimization fails closed when fail_on_insufficient_observations=True and DB/MILZ empty.
    """
    import json
    from datetime import datetime, timezone
    import numpy as np
    import pandas as pd
    import pytest
    from starlette.testclient import TestClient
    from src.api.main import app
    from src.portfolio.position_sizer import FrictionAwarePositionSizer
    from src.quant.policy_optimizer import clear_policy_cache, run_policy_optimization
    import src.quant.policy_optimizer as po_mod
    import src.quant.regime_hmm as hmm_mod

    clear_policy_cache()
    pol_p = tmp_path / "exec_pol.json"
    pol_p.write_text(
        json.dumps(
            {
                "version": "1.1.0",
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "return_source": "SQLITE_EQUITY_PANEL",
                "provenance_class": "EXCHANGE_OFFICIAL",
                "policies_by_regime": {
                    "HIGH_VOL_CHOP": {
                        "25000": {
                            "action_mode": "ABSTAIN_CASH",
                            "k_u": 3.0,
                            "k_l": 1.0,
                            "H": 30,
                            "min_net_rr": 1.6,
                            "max_fee_drag_pct": 1.25,
                            "expected_net_return_pct": -0.66,
                        }
                    },
                    "LOW_VOL_TREND": {
                        "25000": {
                            "action_mode": "ACTIVE",
                            "k_u": 3.0,
                            "k_l": 1.5,
                            "H": 30,
                            "min_net_rr": 1.6,
                            "max_fee_drag_pct": 1.25,
                            "expected_net_return_pct": 1.83,
                        }
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    # Also populate 2500, 5000, 10000 tiers so nearest-ticket lookup always resolves
    pol_data = json.loads(pol_p.read_text(encoding="utf-8"))
    for t_tier in ("2500", "5000", "10000"):
        pol_data["policies_by_regime"]["HIGH_VOL_CHOP"][t_tier] = dict(pol_data["policies_by_regime"]["HIGH_VOL_CHOP"]["25000"])
        pol_data["policies_by_regime"]["LOW_VOL_TREND"][t_tier] = dict(pol_data["policies_by_regime"]["LOW_VOL_TREND"]["25000"])
    pol_p.write_text(json.dumps(pol_data), encoding="utf-8")

    # 1. ABSTAIN_CASH vetoes an otherwise profitable ₹50k setup
    sizer_chop = FrictionAwarePositionSizer(regime="HIGH_VOL_CHOP", policy_path=pol_p)
    res_chop = sizer_chop.solve_position_size(
        capital=50000.0, entry_price=200.0, stop_loss=190.0, target_price=225.0, meta_prob=0.65, candidate_symbol="INFY"
    )
    assert res_chop.can_trade is False
    assert res_chop.verdict == "NO_TRADE"
    assert res_chop.shares == 0
    assert res_chop.policy_action_mode == "ABSTAIN_CASH"
    assert res_chop.policy_status == "OK"
    assert any("POLICY_ABSTAIN_CASH" in v for v in res_chop.veto_reasons)

    # 2. ACTIVE permits the setup
    sizer_trend = FrictionAwarePositionSizer(regime="LOW_VOL_TREND", policy_path=pol_p)
    res_trend = sizer_trend.solve_position_size(
        capital=50000.0, entry_price=200.0, stop_loss=190.0, target_price=225.0, meta_prob=0.65, candidate_symbol="INFY"
    )
    assert res_trend.can_trade is True
    assert res_trend.verdict == "APPROVED"
    assert res_trend.policy_action_mode == "ACTIVE"
    assert res_trend.policy_status == "OK"

    # 3. Default sizer fails closed on missing OR legacy-no-action-mode policies; explicit opt-out surfaces status
    missing_p = tmp_path / "no_pol.json"
    res_closed_default = FrictionAwarePositionSizer(regime="LOW_VOL_TREND", policy_path=missing_p).solve_position_size(
        capital=50000.0, entry_price=200.0, stop_loss=190.0, target_price=225.0, meta_prob=0.65, candidate_symbol="INFY"
    )
    assert res_closed_default.can_trade is False
    assert res_closed_default.verdict == "NO_TRADE"
    assert res_closed_default.policy_status == "POLICY_FILE_MISSING"
    assert any("POLICY_UNAVAILABLE" in v for v in res_closed_default.veto_reasons)

    legacy_p = tmp_path / "legacy_pol.json"
    legacy_data = json.loads(pol_p.read_text(encoding="utf-8"))
    legacy_data["version"] = "1.0.0"
    for r_map in legacy_data["policies_by_regime"].values():
        for entry in r_map.values():
            entry.pop("action_mode", None)
    legacy_p.write_text(json.dumps(legacy_data), encoding="utf-8")

    res_legacy_closed = FrictionAwarePositionSizer(regime="LOW_VOL_TREND", policy_path=legacy_p).solve_position_size(
        capital=50000.0, entry_price=200.0, stop_loss=190.0, target_price=225.0, meta_prob=0.65, candidate_symbol="INFY"
    )
    assert res_legacy_closed.can_trade is False
    assert res_legacy_closed.verdict == "NO_TRADE"
    assert res_legacy_closed.policy_status == "LEGACY_NO_ACTION_MODE"
    assert any("POLICY_LEGACY_NO_ACTION_MODE" in v for v in res_legacy_closed.veto_reasons)

    res_open = FrictionAwarePositionSizer(
        regime="LOW_VOL_TREND", policy_path=missing_p, fail_closed_on_missing_policy=False
    ).solve_position_size(
        capital=50000.0, entry_price=200.0, stop_loss=190.0, target_price=225.0, meta_prob=0.65, candidate_symbol="INFY"
    )
    assert res_open.can_trade is True
    assert res_open.policy_status == "POLICY_FILE_MISSING"
    assert res_open.policy_action_mode == "UNAVAILABLE_FALLBACK_ACTIVE"

    # 4. /api/v1/regime/status surfaces execution_policy.action_mode
    monkeypatch.setattr(po_mod, "DEFAULT_POLICY_PATH", pol_p)
    monkeypatch.setattr(hmm_mod, "load_regime_hmm_state", lambda *a, **kw: {"latest_regime": "HIGH_VOL_CHOP", "latest_probabilities": {}})
    client = TestClient(app)
    resp = client.get("/api/v1/regime/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["execution_policy"]["action_mode"] == "ABSTAIN_CASH"
    assert body["execution_policy"]["status"] == "OK"

    # 5. run_policy_optimization fails closed when fail_on_insufficient_observations=True and sources are empty
    empty_db = DatabaseManager(str(tmp_path / "empty_pol.db"))
    empty_db.init_schema()
    hmm_p = tmp_path / "hmm_empty.json"
    hmm_p.write_text(
        json.dumps(
            {
                "model_params": {
                    "pi": [1 / 3] * 3,
                    "A": [[1 / 3] * 3] * 3,
                    "means": [[0.0] * 4] * 3,
                    "vars": [[1.0] * 4] * 3,
                    "scaler_mean": [0.0] * 4,
                    "scaler_std": [1.0] * 4,
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(po_mod, "build_regime_feature_matrix", lambda **kw: pd.DataFrame({"trading_date": ["2026-01-01"], "close": [24000.0], "nifty_ret_20d": [0.0], "realized_vol_20d": [0.15], "breadth_thrust": [0.5], "xs_dispersion": [0.02]}))
    with pytest.raises(ValueError, match="Insufficient"):
        run_policy_optimization(
            db_path=str(tmp_path / "empty_pol.db"),
            milz_path=str(tmp_path / "missing.milz"),
            hmm_state_path=hmm_p,
            output_path=tmp_path / "out_pol.json",
            n_paths=100,
            fail_on_insufficient_observations=True,
        )


def test_study_a08_causal_hmm_and_frozen_universe_no_lookahead(tmp_path):
    """
    A-08 lookahead-elimination & ticket-bound regressions:
    - fit_and_filter_causal_hmm fits strictly on <= cal_end_date; mutating eval features
      cannot alter HMM parameters or any filtered regime label <= cal_end_date.
    - select_frozen_calibration_universe freezes symbols strictly from <= cal_end_date;
      adding/mutating eval-period rows cannot alter the selected universe.
    - Out-of-bounds ticket sizes (<500 or >10M) fail closed with INVALID_TICKET_SIZE,
      while bounded tickets map to the nearest calibrated tier.
    """
    import json
    from datetime import datetime, timezone
    import numpy as np
    import pandas as pd
    from scripts.study_a08_policy_calibration import (
        fit_and_filter_causal_hmm,
        select_frozen_calibration_universe,
    )
    from src.quant.policy_optimizer import clear_policy_cache, load_optimal_execution_policy_with_status

    rng = np.random.default_rng(123)
    dates = pd.bdate_range("2025-01-01", periods=140).strftime("%Y-%m-%d").tolist()
    cal_end = dates[99]

    feat_a = pd.DataFrame(
        {
            "trading_date": dates,
            "nifty_ret_20d": rng.normal(0.01, 0.03, size=140),
            "realized_vol_20d": rng.uniform(0.10, 0.30, size=140),
            "breadth_thrust": rng.uniform(0.30, 0.75, size=140),
            "xs_dispersion": rng.uniform(0.01, 0.04, size=140),
        }
    )
    feat_b = feat_a.copy()
    feat_b.loc[feat_b["trading_date"] > cal_end, ["nifty_ret_20d", "realized_vol_20d"]] = [-0.25, 0.90]

    hmm_a, fdf_a, fit_win = fit_and_filter_causal_hmm(feat_a, cal_end_date=cal_end, random_state=42)
    hmm_b, fdf_b, _ = fit_and_filter_causal_hmm(feat_b, cal_end_date=cal_end, random_state=42)

    assert fit_win["end"] == cal_end
    assert fit_win["model_provenance"] == "CALIBRATION_PREFIX_FIT_FORWARD_FILTER"
    assert np.allclose(hmm_a.means, hmm_b.means, atol=1e-12)
    assert np.allclose(hmm_a.A, hmm_b.A, atol=1e-12)
    assert (
        fdf_a.loc[fdf_a["trading_date"] <= cal_end, "regime"].tolist()
        == fdf_b.loc[fdf_b["trading_date"] <= cal_end, "regime"].tolist()
    )

    # Universe freeze check: SYM_EVAL_ONLY has 40 eval rows and 0 cal rows; SYM_SHORT has 5 cal rows
    rows_cal = [(f"SYM{i}", d) for i in range(4) for d in dates[:25]]
    rows_short = [("SYM_SHORT", d) for d in dates[:5]]
    panel_1 = pd.DataFrame(rows_cal + rows_short, columns=["symbol", "trading_date"])
    panel_2 = pd.concat(
        [
            panel_1,
            pd.DataFrame([("SYM_EVAL_ONLY", d) for d in dates[100:]], columns=["symbol", "trading_date"]),
        ],
        ignore_index=True,
    )
    sel_1, st_1 = select_frozen_calibration_universe(panel_1, cal_end_date=cal_end, min_cal_sessions=20, max_symbols=10)
    sel_2, _ = select_frozen_calibration_universe(panel_2, cal_end_date=cal_end, min_cal_sessions=20, max_symbols=10)
    assert sorted(sel_1) == [f"SYM{i}" for i in range(4)]
    assert sel_1 == sel_2
    assert st_1["excluded_insufficient_cal_history"] == 1

    # Bounded ticket tier mapping vs out-of-bounds rejection
    clear_policy_cache()
    pol_p = tmp_path / "bounded_pol.json"
    pol_p.write_text(
        json.dumps(
            {
                "version": "1.1.0",
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "policies_by_regime": {
                    "HIGH_VOL_CHOP": {
                        "5000": {
                            "action_mode": "ABSTAIN_CASH",
                            "k_u": 3.0,
                            "k_l": 1.0,
                            "min_net_rr": 1.9,
                            "max_fee_drag_pct": 1.1,
                        }
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    assert load_optimal_execution_policy_with_status("HIGH_VOL_CHOP", 400.0, path=pol_p) == (None, "INVALID_TICKET_SIZE")
    assert load_optimal_execution_policy_with_status("HIGH_VOL_CHOP", 20_000_000.0, path=pol_p) == (None, "INVALID_TICKET_SIZE")
    ent, st = load_optimal_execution_policy_with_status("HIGH_VOL_CHOP", 7000.0, path=pol_p)
    assert st == "OK" and ent is not None and ent["mapped_ticket_tier"] == 5000


def test_a08_artifact_checksum_cache_invalidation_and_copilot_fail_closed(tmp_path, monkeypatch):
    """
    A-08 artifact integrity, cache invalidation, ticket bounds, realized slippage,
    and production CopilotDeliberationEngine fail-closed verification.
    """
    import hashlib
    import json
    import os
    from datetime import datetime, timezone
    import numpy as np
    import pandas as pd
    from scripts.study_a08_policy_calibration import _evaluate_realized_triple_barrier
    from src.copilot.deliberation import MultiAgentDeliberationEngine
    from src.portfolio.fee_engine import DEFAULT_SLIPPAGE_RATE
    import src.quant.policy_optimizer as po_mod
    import src.quant.regime_hmm as hmm_mod
    from src.quant.policy_optimizer import clear_policy_cache, load_optimal_execution_policy_with_status

    clear_policy_cache()
    base_body = {
        "version": "1.1.0",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "return_source": "SQLITE_EQUITY_PANEL",
        "provenance_class": "EXCHANGE_OFFICIAL",
        "policies_by_regime": {
            "HIGH_VOL_CHOP": {
                str(t): {
                    "action_mode": "ABSTAIN_CASH",
                    "k_u": 3.0,
                    "k_l": 1.0,
                    "H": 30,
                    "min_net_rr": 1.6,
                    "max_fee_drag_pct": 1.25,
                    "expected_net_return_pct": -0.66,
                }
                for t in (2500, 5000, 10000, 25000)
            },
            "LOW_VOL_TREND": {
                str(t): {
                    "action_mode": "ACTIVE",
                    "k_u": 3.0,
                    "k_l": 1.5,
                    "H": 30,
                    "min_net_rr": 1.6,
                    "max_fee_drag_pct": 1.25,
                    "expected_net_return_pct": 1.83,
                }
                for t in (2500, 5000, 10000, 25000)
            },
        },
    }

    def _write_signed(path, body_dict):
        payload = dict(body_dict)
        payload["payload_sha256"] = hashlib.sha256(
            json.dumps(body_dict, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        path.write_text(json.dumps(payload), encoding="utf-8")

    pol_p = tmp_path / "signed_pol.json"
    _write_signed(pol_p, base_body)

    # 1. Ticket bounds at exact boundaries
    assert load_optimal_execution_policy_with_status("HIGH_VOL_CHOP", 499.99, path=pol_p) == (None, "INVALID_TICKET_SIZE")
    assert load_optimal_execution_policy_with_status("HIGH_VOL_CHOP", 10_000_000.01, path=pol_p) == (None, "INVALID_TICKET_SIZE")
    ent_lo, st_lo = load_optimal_execution_policy_with_status("HIGH_VOL_CHOP", 500.0, path=pol_p)
    ent_hi, st_hi = load_optimal_execution_policy_with_status("HIGH_VOL_CHOP", 10_000_000.0, path=pol_p)
    assert st_lo == "OK" and ent_lo["mapped_ticket_tier"] == 2500
    assert st_hi == "OK" and ent_hi["mapped_ticket_tier"] == 25000

    # 2. Checksum mismatch fails closed
    tampered = json.loads(pol_p.read_text(encoding="utf-8"))
    tampered["policies_by_regime"]["HIGH_VOL_CHOP"]["5000"]["action_mode"] = "ACTIVE"
    pol_p.write_text(json.dumps(tampered), encoding="utf-8")
    os.utime(pol_p, ns=(pol_p.stat().st_atime_ns, pol_p.stat().st_mtime_ns + 1_000_000))
    assert load_optimal_execution_policy_with_status("HIGH_VOL_CHOP", 5000.0, path=pol_p) == (None, "POLICY_CHECKSUM_MISMATCH")

    # 3. Cache invalidation when file replaced with new mtime + valid signed content
    updated_body = json.loads(json.dumps(base_body))
    updated_body["policies_by_regime"]["HIGH_VOL_CHOP"]["5000"]["action_mode"] = "ACTIVE"
    _write_signed(pol_p, updated_body)
    os.utime(pol_p, ns=(pol_p.stat().st_atime_ns, pol_p.stat().st_mtime_ns + 2_000_000))
    ent_new, st_new = load_optimal_execution_policy_with_status("HIGH_VOL_CHOP", 5000.0, path=pol_p)
    assert st_new == "OK" and ent_new["action_mode"] == "ACTIVE"

    # 4. Production CopilotDeliberationEngine position_sizer fails closed on missing policy and enforces ACTIVE
    db = DatabaseManager(str(tmp_path / "copilot_a08.db"))
    db.init_schema()
    engine = MultiAgentDeliberationEngine(db)
    assert engine.position_sizer.fail_closed_on_missing_policy is True

    monkeypatch.setattr(po_mod, "DEFAULT_POLICY_PATH", tmp_path / "missing_prod.json")
    monkeypatch.setattr(hmm_mod, "load_regime_hmm_state", lambda *a, **kw: {"latest_regime": "LOW_VOL_TREND"})
    res_missing = engine.position_sizer.solve_position_size(
        capital=50000.0, entry_price=200.0, stop_loss=190.0, target_price=225.0, meta_prob=0.65, candidate_symbol="INFY"
    )
    assert res_missing.can_trade is False
    assert res_missing.verdict == "NO_TRADE"
    assert res_missing.policy_status == "POLICY_FILE_MISSING"

    monkeypatch.setattr(po_mod, "DEFAULT_POLICY_PATH", pol_p)
    res_active = engine.position_sizer.solve_position_size(
        capital=50000.0, entry_price=200.0, stop_loss=190.0, target_price=225.0, meta_prob=0.65, candidate_symbol="INFY"
    )
    assert res_active.can_trade is True
    assert res_active.verdict == "APPROVED"
    assert res_active.policy_action_mode == "ACTIVE"

    # 5. Realized triple-barrier evaluator applies canonical two-sided slippage exactly once
    dates = pd.bdate_range("2025-01-01", periods=60).strftime("%Y-%m-%d").tolist()
    closes = [100.0 * (1.002 ** i) for i in range(60)]
    eval_df = pd.DataFrame(
        {
            "symbol": ["EQTEST"] * 60,
            "trading_date": dates,
            "close": closes,
            "ret_1d": [0.002] * 60,
            "eval_target": [i == 25 for i in range(60)],
        }
    )
    r_zero = _evaluate_realized_triple_barrier(eval_df, k_u=2.0, k_l=1.5, H=10, ticket=5000.0, slippage_rate=0.0)
    r_slip = _evaluate_realized_triple_barrier(eval_df, k_u=2.0, k_l=1.5, H=10, ticket=5000.0, slippage_rate=DEFAULT_SLIPPAGE_RATE)
    assert r_zero["n_obs"] == 1 and r_slip["n_obs"] == 1
    assert abs((r_slip["fee_drag_pct"] - r_zero["fee_drag_pct"]) - (2.0 * DEFAULT_SLIPPAGE_RATE * 100.0)) < 0.02


def test_screener_partial_sync_no_collapse_and_sparse_tearsheet_backfill_signal(tmp_path, monkeypatch):
    """
    Post-deploy / cold-start regressions:
    1. A partial 5-symbol sync to a newer date (2026-12-24) must NOT collapse
       QuantScreener(mode='common_session') from 60 symbols down to 5.
    2. Sparse cold-start history (< 60 bars) on /stocks/{symbol}/tearsheet schedules
       background backfill and returns history_backfill_pending=True so the UI auto-refreshes.
    3. build_deployment_consistency_report reports screener coverage and sparse flagship charts.
    """
    from datetime import date, timedelta
    from starlette.testclient import TestClient
    import src.api.routes_market as rm_mod
    from src.api.main import app
    from src.quant.screener import FactorScreener

    db_p = tmp_path / "post_deploy_consistency.db"
    db = DatabaseManager(str(db_p))
    db.init_schema()

    dates = [(date(2026, 11, 1) + timedelta(days=i)).isoformat() for i in range(25)]
    base_dt = dates[-2]
    partial_dt = dates[-1]
    syms = ["HAL"] + [f"SYM{i:02d}" for i in range(59)]

    with db.write_transaction() as conn:
        for idx, sym in enumerate(syms):
            conn.execute(
                "INSERT INTO securities_master (symbol, isin, company_name, sector, industry, macro_sector, updated_at, is_active) "
                "VALUES (?, ?, ?, 'IT', 'Software', 'Tech', '2026-12-24T00:00:00Z', 1)",
                (sym, f"INE000001{idx:03d}", sym),
            )
            sym_dates = dates[:-1] if idx >= 5 else dates
            for d_i, td in enumerate(sym_dates):
                px = 100.0 + d_i
                conn.execute(
                    "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
                    "source, provenance_class, price_basis, data_status, is_synthetic, is_eligible_for_training, is_eligible_for_live_analytics) "
                    "VALUES (?, ?, 'EQ', ?, ?, ?, ?, ?, 50000, 'nse_bhavcopy', 'EXCHANGE_OFFICIAL', 'RAW_EXCHANGE', 'final_settled', 0, 1, 1)",
                    (sym, td, px, px * 1.01, px * 0.99, px, px),
                )
            f_dt = base_dt if idx >= 5 else partial_dt
            conn.execute(
                "INSERT INTO quant_factors_daily (symbol, trading_date, sma_20, sma_50, sma_200, rsi_14, ret_1d, ret_5d, ret_20d, vol_20d_annualized, sessions_available, is_orphaned) "
                "VALUES (?, ?, 110, 105, 100, 55, 0.01, 0.02, 0.05, 0.2, 25, 0)",
                (sym, f_dt),
            )
            if idx < 5:
                conn.execute(
                    "INSERT INTO quant_factors_daily (symbol, trading_date, sma_20, sma_50, sma_200, rsi_14, ret_1d, ret_5d, ret_20d, vol_20d_annualized, sessions_available, is_orphaned) "
                    "VALUES (?, ?, 110, 105, 100, 55, 0.01, 0.02, 0.05, 0.2, 25, 0)",
                    (sym, base_dt),
                )

    screener = FactorScreener(db)
    common_df = screener.screen(mode="common_session", limit=100)
    assert len(common_df) == 60
    assert str(common_df["trading_date"].iloc[0]) == base_dt

    latest_df = screener.screen(mode="latest_available", limit=100)
    assert len(latest_df) == 60

    # API-level regression: GET /api/v1/screener must NOT collapse to 5 symbols when 5 symbols
    # advance to D+1 while 60 symbols remain on D; keep latest_verified_date == partial_dt.
    import src.api.main as main_mod
    from src.api.utils import get_db_connection
    scheduled = []
    def _override_conn():
        with db.get_connection() as conn:
            yield conn

    app.dependency_overrides[get_db_connection] = _override_conn
    monkeypatch.setattr(main_mod, "DATABASE_PATH", str(db_p))
    monkeypatch.setattr(main_mod, "_screener_snapshot_cache", None)
    monkeypatch.setattr(main_mod, "_screener_cache_time", None)
    monkeypatch.setattr(rm_mod, "DATABASE_PATH", str(db_p))
    monkeypatch.setattr(rm_mod, "sync_yfinance_history_for_symbol", lambda s: scheduled.append(s))
    try:
        client = TestClient(app)
        scr_common = client.get("/api/v1/screener?limit=200")
        assert scr_common.status_code == 200
        scr_common_body = scr_common.json()
        assert scr_common_body["total_candidates"] == 60
        assert len(scr_common_body["results"]) == 60
        assert scr_common_body["common_session_date"] == base_dt
        assert scr_common_body["latest_verified_date"] == partial_dt
        assert scr_common_body["same_session_verified_count"] == 60

        scr_latest = client.get("/api/v1/screener?screen_mode=latest_available&limit=200")
        assert scr_latest.status_code == 200
        scr_latest_body = scr_latest.json()
        assert scr_latest_body["total_candidates"] == 60
        assert scr_latest_body["latest_verified_date"] == partial_dt

        resp = client.get("/api/v1/stocks/HAL/tearsheet")
    finally:
        app.dependency_overrides.pop(get_db_connection, None)
    assert resp.status_code == 200
    body = resp.json()
    assert body["history_bar_count"] == 25
    assert body["history_backfill_pending"] is True
    assert "HAL" in scheduled

    consistency = rm_mod.build_deployment_consistency_report(str(db_p))
    assert consistency["screener"]["coverage_ratio"] == 1.0
    assert "HAL" in consistency["flagship_chart_bars"]
    assert consistency["flagship_chart_bars"]["HAL"] == 25


def test_screener_api_rejects_stale_partial_mv_and_materializes_common_session(tmp_path, monkeypatch):
    """
    F-21 / F-27 regression:
    1. materialize_screener_mv persists common_session_date (60 symbols), not partial D+1 (10 symbols).
    2. export_cloud_snapshot filters screener_latest_mv by common_session_date.
    3. GET /api/v1/screener rejects both stale warm server cache and stale partial screener_latest_mv rows on D+1,
       keeping total_candidates=60 on D while reporting latest_verified_date=D+1.
    4. GET /api/v1/stocks/HAL/tearsheet reports history_sources provenance breakdown.
    """
    import gzip
    import json
    from datetime import date, timedelta
    import src.api.main as main_mod
    import src.api.routes_market as rm_mod
    from src.api.utils import get_db_connection
    from src.quant.universe_maintenance import materialize_screener_mv
    from src.storage.cloud_snapshot import export_cloud_snapshot

    db_p = tmp_path / "screener_mv_partial.db"
    db = DatabaseManager(str(db_p))
    db.init_schema()

    dates = [(date(2026, 11, 1) + timedelta(days=i)).isoformat() for i in range(25)]
    base_dt = dates[-2]
    partial_dt = dates[-1]
    syms = ["HAL"] + [f"SYM{i:02d}" for i in range(59)]

    with db.write_transaction() as conn:
        for idx, sym in enumerate(syms):
            conn.execute(
                "INSERT INTO securities_master (symbol, isin, company_name, sector, industry, macro_sector, updated_at, is_active) "
                "VALUES (?, ?, ?, 'IT', 'Software', 'Tech', '2026-12-24T00:00:00Z', 1)",
                (sym, f"INE000002{idx:03d}", sym),
            )
            sym_dates = dates[:-1] if idx >= 10 else dates
            for d_i, td in enumerate(sym_dates):
                px = 100.0 + d_i
                conn.execute(
                    "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
                    "source, provenance_class, price_basis, data_status, is_synthetic, is_eligible_for_training, is_eligible_for_live_analytics) "
                    "VALUES (?, ?, 'EQ', ?, ?, ?, ?, ?, 50000, 'nse_bhavcopy', 'EXCHANGE_OFFICIAL', 'RAW_EXCHANGE', 'final_settled', 0, 1, 1)",
                    (sym, td, px, px * 1.01, px * 0.99, px, px),
                )
            conn.execute(
                "INSERT INTO quant_factors_daily (symbol, trading_date, sma_20, sma_50, sma_200, rsi_14, ret_1d, ret_5d, ret_20d, vol_20d_annualized, sessions_available, is_orphaned) "
                "VALUES (?, ?, 110, 105, 100, 55, 0.01, 0.02, 0.05, 0.2, 25, 0)",
                (sym, base_dt),
            )
            if idx < 10:
                conn.execute(
                    "INSERT INTO quant_factors_daily (symbol, trading_date, sma_20, sma_50, sma_200, rsi_14, ret_1d, ret_5d, ret_20d, vol_20d_annualized, sessions_available, is_orphaned) "
                    "VALUES (?, ?, 112, 106, 101, 58, 0.02, 0.03, 0.06, 0.2, 25, 0)",
                    (sym, partial_dt),
                )

    mv_res = materialize_screener_mv(db)
    assert mv_res["as_of_date"] == base_dt
    assert mv_res["rows_materialized"] == 60

    snap_p = tmp_path / "mv_snap.json.gz"
    export_cloud_snapshot(db, output_path=str(snap_p), max_ohlcv_days=45, max_factor_days=10)
    with gzip.open(snap_p, "rt", encoding="utf-8") as f:
        snap_data = json.load(f)
    mv_block = snap_data["screener_latest_mv"]
    mv_rows = mv_block["__rows__"] if isinstance(mv_block, dict) else mv_block
    assert len(mv_rows) == 60
    as_of_col_idx = mv_block["__cols__"].index("as_of_date") if isinstance(mv_block, dict) else None
    for r in mv_rows:
        row_dt = r[as_of_col_idx] if as_of_col_idx is not None else r["as_of_date"]
        assert str(row_dt) == base_dt

    # Corrupt screener_latest_mv + server cache with partial D+1 rows to prove API boundary rejects both
    with db.write_transaction() as conn:
        conn.execute("DELETE FROM screener_latest_mv")
        for rank_i, sym in enumerate(syms[:10], start=1):
            conn.execute(
                "INSERT INTO screener_latest_mv (symbol, as_of_date, rank, blended_score, payload_json, updated_at) "
                "VALUES (?, ?, ?, 75.0, ?, '2026-12-24T00:00:00Z')",
                (sym, partial_dt, rank_i, json.dumps({"symbol": sym, "as_of_date": partial_dt, "close": 125.0})),
            )

    def _override_conn():
        with db.get_connection() as conn:
            yield conn

    app.dependency_overrides[get_db_connection] = _override_conn
    monkeypatch.setattr(main_mod, "DATABASE_PATH", str(db_p))
    monkeypatch.setattr(rm_mod, "DATABASE_PATH", str(db_p))
    monkeypatch.setattr(rm_mod, "sync_yfinance_history_for_symbol", lambda s: None)
    main_mod.invalidate_screener_cache()
    try:
        client = TestClient(app)
        # First warm the in-memory cache with 60 common_session rows, then simulate cache invalidation + corrupt MV
        warm_resp = client.get("/api/v1/screener?screen_mode=common_session&limit=200")
        assert warm_resp.status_code == 200
        assert warm_resp.json()["total_candidates"] == 60

        main_mod.invalidate_screener_cache()
        resp = client.get("/api/v1/screener?screen_mode=common_session&limit=200")
        assert resp.status_code == 200
        body = resp.json()
        assert body["as_of_date"] == base_dt
        assert body["common_session_date"] == base_dt
        assert body["latest_verified_date"] == partial_dt
        assert body["total_candidates"] == 60
        assert len(body["results"]) == 60

        ts_resp = client.get("/api/v1/stocks/HAL/tearsheet")
        assert ts_resp.status_code == 200
        ts = ts_resp.json()
        hs = ts["history_sources"]
        assert hs["first_date"] == dates[0]
        assert hs["last_date"] == dates[-1]
        assert hs["total_bars"] == 25
        assert hs["sqlite_official_bars"] == 25
        assert hs["sqlite_vendor_bars"] == 0
    finally:
        app.dependency_overrides.pop(get_db_connection, None)
        main_mod.invalidate_screener_cache()


def test_sparse_history_backfill_deduplicates_and_releases_inflight_lock(tmp_path, monkeypatch):
    """
    F-19 / F-29 regression:
    1. Concurrent sparse-history requests for the same symbol queue at most one
       background yfinance backfill task via _schedule_sparse_history_backfill.
    2. Real sync_yfinance_history_for_symbol clears _backfill_inflight in its finally block even on failure.
    3. Both /stocks/{sym}/tearsheet and /stocks/{sym}/history schedule via the deduplicated helper.
    """
    import builtins
    from datetime import date, timedelta
    from fastapi import BackgroundTasks
    import src.api.routes_market as rm_mod
    from src.api.utils import get_db_connection

    db_p = tmp_path / "sparse_backfill_dedupe.db"
    db = DatabaseManager(str(db_p))
    db.init_schema()
    dates = [(date(2026, 11, 1) + timedelta(days=i)).isoformat() for i in range(20)]
    with db.write_transaction() as conn:
        conn.execute(
            "INSERT INTO securities_master (symbol, isin, company_name, sector, industry, macro_sector, updated_at, is_active) "
            "VALUES ('HAL', 'INE066F01020', 'HAL', 'Industrials', 'Aerospace', 'Industrials', '2026-12-24T00:00:00Z', 1)"
        )
        for i, td in enumerate(dates):
            px = 4000.0 + i
            conn.execute(
                "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
                "source, provenance_class, price_basis, data_status, is_synthetic, is_eligible_for_training, is_eligible_for_live_analytics) "
                "VALUES ('HAL', ?, 'EQ', ?, ?, ?, ?, ?, 10000, 'nse_bhavcopy', 'EXCHANGE_OFFICIAL', 'RAW_EXCHANGE', 'final_settled', 0, 1, 1)",
                (td, px, px + 10.0, px - 10.0, px, px),
            )

    with rm_mod._backfill_lock:
        rm_mod._backfill_inflight.clear()

    # 1. Deduplication across overlapping background requests
    bt1 = BackgroundTasks()
    bt2 = BackgroundTasks()
    with monkeypatch.context() as mp:
        mp.setattr(rm_mod, "sync_yfinance_history_for_symbol", lambda s: s)
        assert rm_mod._schedule_sparse_history_backfill(bt1, "hal") is True
        assert rm_mod._schedule_sparse_history_backfill(bt2, "HAL") is False
    assert len(bt1.tasks) == 1
    assert len(bt2.tasks) == 0

    # 2. Real sync_yfinance_history_for_symbol clears inflight guard on error
    real_import = builtins.__import__

    def _boom_import(name, *args, **kwargs):
        if name == "yfinance":
            raise RuntimeError("offline yfinance test boom")
        return real_import(name, *args, **kwargs)

    with rm_mod._backfill_lock:
        rm_mod._backfill_inflight.add("HAL")
    with monkeypatch.context() as mp:
        mp.setattr(builtins, "__import__", _boom_import)
        res = rm_mod.sync_yfinance_history_for_symbol("HAL")
    assert res is None
    with rm_mod._backfill_lock:
        assert "HAL" not in rm_mod._backfill_inflight

    # 3. End-to-end /tearsheet and /history sparse-history scheduling
    calls = []

    def _override_conn():
        with db.get_connection() as conn:
            yield conn

    app.dependency_overrides[get_db_connection] = _override_conn
    monkeypatch.setattr(rm_mod, "DATABASE_PATH", str(db_p))
    monkeypatch.setattr(
        rm_mod,
        "sync_yfinance_history_for_symbol",
        lambda s: calls.append(s) or None,
    )
    try:
        client = TestClient(app)
        ts = client.get("/api/v1/stocks/HAL/tearsheet")
        assert ts.status_code == 200
        ts_body = ts.json()
        assert ts_body["history_backfill_pending"] is True
        assert ts_body["history_sources"]["sqlite_official_bars"] == 20
        hist = client.get("/api/v1/stocks/HAL/history?limit=365")
        assert hist.status_code == 200
        assert len(hist.json()) == 20
        assert calls == ["HAL", "HAL"]
    finally:
        app.dependency_overrides.pop(get_db_connection, None)
        with rm_mod._backfill_lock:
            rm_mod._backfill_inflight.clear()


def test_hydrate_initial_cloud_database_repairs_empty_ohlcv_and_rejects_empty_core_snapshot(tmp_path, monkeypatch):
    """
    F-07 / F-25 / F-26 regression:
    1. A database with securities_master > 0 but ohlcv_daily == 0 still triggers snapshot hydration.
    2. validate_snapshot_integrity(..., require_core_tables=True) rejects snapshots with empty core tables.
    """
    import gzip
    import hashlib
    import json
    from datetime import datetime, timezone
    import src.storage.hydration as hyd_mod
    from src.storage.cloud_snapshot import export_cloud_snapshot

    src_db = DatabaseManager(str(tmp_path / "source.db"))
    src_db.init_schema()
    with src_db.write_transaction() as conn:
        conn.execute(
            "INSERT INTO securities_master (symbol, isin, company_name, sector, industry, macro_sector, updated_at, is_active) "
            "VALUES ('TCS', 'INE467B01029', 'TCS', 'IT', 'Software', 'Tech', '2026-12-24T00:00:00Z', 1)"
        )
        conn.execute(
            "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
            "source, provenance_class, price_basis, data_status, is_synthetic, is_eligible_for_training, is_eligible_for_live_analytics) "
            "VALUES ('TCS', '2026-12-24', 'EQ', 4000, 4050, 3980, 4020, 4020, 100000, "
            "'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'RAW_EXCHANGE', 'final_settled', 0, 1, 1)"
        )

    valid_snap = tmp_path / "valid_seed.json.gz"
    export_cloud_snapshot(src_db, output_path=str(valid_snap), max_ohlcv_days=45, max_factor_days=10)

    # Empty-OHLCV database with pre-existing securities_master row
    broken_db_path = tmp_path / "broken.db"
    broken_db = DatabaseManager(str(broken_db_path))
    broken_db.init_schema()
    with broken_db.write_transaction() as conn:
        hyd_mod.ensure_core_tables_exist(conn)
        conn.execute(
            "INSERT INTO securities_master (symbol, isin, company_name, sector, industry, macro_sector, updated_at, is_active) "
            "VALUES ('INFY', 'INE009A01021', 'Infosys', 'IT', 'Software', 'Tech', '2026-12-24T00:00:00Z', 1)"
        )

    monkeypatch.delenv("AZURE_STORAGE_CONNECTION_STRING", raising=False)
    monkeypatch.delenv("MIL_STATE_GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_STATE_TOKEN", raising=False)
    monkeypatch.setattr(hyd_mod, "SNAPSHOT_PATH", str(valid_snap))
    stats = hyd_mod.hydrate_initial_cloud_database(str(broken_db_path))
    assert stats["hydrated_from_snapshot"] is True
    with broken_db.get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM ohlcv_daily").fetchone()[0] == 1

    # Snapshot with valid checksum but empty ohlcv_daily should fail when require_core_tables=True
    h_sec = hashlib.sha256()
    sec_row = {"symbol": "TCS"}
    h_sec.update(json.dumps(sec_row, separators=(",", ":"), default=str).encode("utf-8"))
    h_ohlcv = hashlib.sha256()
    meta_body = {
        "schema_version": 2,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "row_counts": {"securities_master": 1, "ohlcv_daily": 0},
        "table_hashes": {"securities_master": h_sec.hexdigest(), "ohlcv_daily": h_ohlcv.hexdigest()},
    }
    meta_body["checksum"] = hashlib.sha256(
        json.dumps(meta_body, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()
    empty_snap = tmp_path / "empty_core.json.gz"
    with gzip.open(empty_snap, "wt", encoding="utf-8") as f:
        json.dump({"__metadata__": meta_body, "securities_master": [sec_row], "ohlcv_daily": []}, f)

    ok_compat, _, _ = hyd_mod.validate_snapshot_integrity(str(empty_snap))
    assert ok_compat is True
    ok_strict, reason_strict, _ = hyd_mod.validate_snapshot_integrity(str(empty_snap), require_core_tables=True)
    assert ok_strict is False
    assert reason_strict == "SNAPSHOT_CORE_TABLES_EMPTY"


def test_github_state_client_honors_render_env_var_fallback(monkeypatch):
    """F-05 regression: GitHubRepoStateClient falls back to Render's GITHUB_STATE_* env vars."""
    for k in (
        "MIL_STATE_GITHUB_TOKEN",
        "MIL_STATE_GITHUB_REPO",
        "MIL_STATE_GITHUB_PATH",
        "GITHUB_STATE_TOKEN",
        "GITHUB_STATE_REPO",
        "GITHUB_STATE_PATH",
    ):
        monkeypatch.delenv(k, raising=False)

    monkeypatch.setenv("GITHUB_STATE_TOKEN", "ghp_render_fallback_token")
    monkeypatch.setenv("GITHUB_STATE_REPO", "owner/mil-user-state/")
    monkeypatch.setenv("GITHUB_STATE_PATH", "/custom/bundle.json.gz")

    client = GitHubRepoStateClient()
    assert client.token == "ghp_render_fallback_token"
    assert client.repo == "owner/mil-user-state"
    assert client.state_path == "custom/bundle.json.gz"
    assert client.is_configured is True

    monkeypatch.setenv("MIL_STATE_GITHUB_TOKEN", "ghp_primary_override")
    client2 = GitHubRepoStateClient()
    assert client2.token == "ghp_primary_override"


def test_resolve_screener_date_coverage_window_fallback_and_exists_semantics(tmp_path):
    """
    Verifies resolve_screener_date_coverage uses fast EXISTS + 90-day window while
    falling back to unbounded scan if verified rows sit >90 days before an orphaned max date.
    """
    from src.quant.screener import resolve_screener_date_coverage

    db = DatabaseManager(str(tmp_path / "cov_fallback.db"))
    db.init_schema()
    with db.write_transaction() as conn:
        for i, sym in enumerate(["AAA", "BBB"]):
            conn.execute(
                "INSERT INTO securities_master (symbol, isin, company_name, sector, industry, macro_sector, updated_at, is_active) "
                "VALUES (?, ?, ?, 'IT', 'Software', 'Tech', '2026-12-31T00:00:00Z', 1)",
                (sym, f"INE000009{i:03d}", sym),
            )
            dt = "2025-01-10" if i == 0 else "2025-01-09"
            conn.execute(
                "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
                "source, provenance_class, price_basis, data_status, is_synthetic, is_eligible_for_training, is_eligible_for_live_analytics) "
                "VALUES (?, ?, 'EQ', 100, 105, 95, 102, 102, 10000, 'nse_bhavcopy', 'EXCHANGE_OFFICIAL', 'RAW_EXCHANGE', 'final_settled', 0, 1, 1)",
                (sym, dt),
            )
            conn.execute(
                "INSERT INTO quant_factors_daily (symbol, trading_date, sma_20, ret_1d, ret_20d, sessions_available, is_orphaned) "
                "VALUES (?, ?, 100, 0.01, 0.02, 25, 0)",
                (sym, dt),
            )
        # Orphaned row >90 days later so the 90-day window is empty and triggers fallback
        conn.execute(
            "INSERT INTO quant_factors_daily (symbol, trading_date, sma_20, ret_1d, ret_20d, sessions_available, is_orphaned) "
            "VALUES ('AAA', '2026-12-31', 100, 0.01, 0.02, 25, 1)"
        )

    with db.get_connection() as conn:
        cov = resolve_screener_date_coverage(conn)
    assert cov["latest_date"] == "2025-01-10"
    assert cov["common_session_date"] == "2025-01-10"
    assert cov["same_session_verified_count"] == 1
    assert cov["latest_available_count"] == 2
    assert cov["active_universe_count"] == 2


def test_screener_cache_metadata_bundle_forecast_reuse_and_copilot_conformal_cones(tmp_path, monkeypatch):
    """
    1. /api/v1/screener exposes cache_source (LIVE_QUERY -> MEMORY_HIT) and cache_age_seconds.
    2. /api/v1/stocks/HAL/bundle calls EconometricForecaster.generate_forecast only once when horizon_days=20.
    3. MultiAgentDeliberationEngine._build_grounded_context populates conformal_cones with honest drift_flag.
    """
    from datetime import date, timedelta
    import src.api.main as main_mod
    import src.api.routes_market as rm_mod
    import src.quant.conformal_cones as cc_mod
    from src.api.utils import get_db_connection
    from src.copilot.deliberation import MultiAgentDeliberationEngine
    from src.quant.forecasting import EconometricForecaster

    db_p = tmp_path / "bundle_conformal.db"
    db = DatabaseManager(str(db_p))
    db.init_schema()
    dates = [(date(2026, 7, 1) + timedelta(days=i)).isoformat() for i in range(140)]
    with db.write_transaction() as conn:
        conn.execute(
            "INSERT INTO securities_master (symbol, isin, company_name, sector, industry, macro_sector, updated_at, is_active) "
            "VALUES ('HAL', 'INE066F01020', 'HAL', 'Industrials', 'Aerospace', 'Industrials', '2026-12-31T00:00:00Z', 1)"
        )
        for i, td in enumerate(dates):
            px = 4000.0 + i
            conn.execute(
                "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
                "source, provenance_class, price_basis, data_status, is_synthetic, is_eligible_for_training, is_eligible_for_live_analytics) "
                "VALUES ('HAL', ?, 'EQ', ?, ?, ?, ?, ?, 10000, 'nse_bhavcopy', 'EXCHANGE_OFFICIAL', 'RAW_EXCHANGE', 'final_settled', 0, 1, 1)",
                (td, px, px + 10.0, px - 10.0, px, px),
            )
        conn.execute(
            "INSERT INTO quant_factors_daily (symbol, trading_date, sma_20, sma_50, sma_200, rsi_14, ret_1d, ret_5d, ret_20d, vol_20d_annualized, sessions_available, is_orphaned) "
            "VALUES ('HAL', ?, 4050, 4030, 4000, 60, 0.01, 0.02, 0.05, 0.22, 140, 0)",
            (dates[-1],),
        )

    def _override_conn():
        with db.get_connection() as conn:
            yield conn

    fc_calls = []
    orig_fc = EconometricForecaster.generate_forecast

    def _counted_fc(self, sym, horizon_days=20, cutoff_date=None):
        fc_calls.append((sym, horizon_days))
        return orig_fc(self, sym, horizon_days=horizon_days, cutoff_date=cutoff_date)

    app.dependency_overrides[get_db_connection] = _override_conn
    monkeypatch.setattr(main_mod, "DATABASE_PATH", str(db_p))
    monkeypatch.setattr(rm_mod, "DATABASE_PATH", str(db_p))
    monkeypatch.setattr(EconometricForecaster, "generate_forecast", _counted_fc)
    main_mod.invalidate_screener_cache()
    try:
        client = TestClient(app)
        s1 = client.get("/api/v1/screener?screen_mode=common_session&limit=50")
        assert s1.status_code == 200
        assert s1.json()["cache_source"] == "LIVE_QUERY"

        s2 = client.get("/api/v1/screener?screen_mode=common_session&limit=50")
        assert s2.status_code == 200
        assert s2.headers.get("x-cache") == "HIT"

        s3 = client.get("/api/v1/screener?screen_mode=common_session&offset=1&limit=50")
        assert s3.status_code == 200
        assert s3.headers.get("x-cache") == "HIT"
        assert s3.json()["cache_source"] == "MEMORY_HIT"
        assert s3.json()["cache_age_seconds"] is not None

        b = client.get("/api/v1/stocks/HAL/bundle?horizon_days=20")
        assert b.status_code == 200
        assert len(fc_calls) == 1
    finally:
        app.dependency_overrides.pop(get_db_connection, None)
        main_mod.invalidate_screener_cache()

    # Copilot _build_grounded_context populates conformal_cones and propagates UNAVAILABLE_FALLBACK
    monkeypatch.setattr(cc_mod, "_cached_conformal_state", None)
    monkeypatch.setattr(cc_mod, "DEFAULT_CONFORMAL_PATH", tmp_path / "missing_conformal.json")
    engine = MultiAgentDeliberationEngine(db)
    ctx = engine._build_grounded_context(["HAL"])
    assert ctx["conformal_cones"] is not None
    assert ctx["conformal_cones"]["drift_flag"] == "UNAVAILABLE_FALLBACK"


def test_tournament_endpoint_stale_rejected_candidate_keeps_deterministic_baseline_active(tmp_path, monkeypatch):
    """
    A 36-day-old REJECTED_BELOW_BASELINE tournament summary must report is_stale=True
    without replacing the active Deterministic Baseline in /api/v1/models/tournament or /api/v1/health.
    """
    import json
    from datetime import datetime, timedelta, timezone
    import src.api.main as main_mod

    stale_ts = (datetime.now(timezone.utc) - timedelta(days=36)).isoformat()
    summary_p = tmp_path / "tournament_summary.json"
    summary_p.write_text(
        json.dumps({
            "run_id": "run_stale_36d",
            "created_at": stale_ts,
            "horizon_days": 20,
            "baseline": {"name": "Deterministic Baseline (Momentum+LowVol+PIT)", "mean_net_sharpe": 0.2923},
            "champion": {"candidate_name": "OverfitMLCandidate", "promotion_status": "REJECTED_BELOW_BASELINE"},
            "promotion_verdict": "REJECTED_BELOW_BASELINE",
            "candidates": [],
        }),
        encoding="utf-8",
    )

    monkeypatch.chdir(tmp_path)
    (tmp_path / "data" / "models").mkdir(parents=True, exist_ok=True)
    (tmp_path / "data" / "models" / "tournament_summary.json").write_text(summary_p.read_text(encoding="utf-8"), encoding="utf-8")

    client = TestClient(app)
    t_resp = client.get("/api/v1/models/tournament")
    assert t_resp.status_code == 200
    t_body = t_resp.json()
    assert t_body["active_champion"] == "Deterministic Baseline (Momentum+LowVol+PIT)"
    assert t_body["promotion_verdict"] == "REJECTED_BELOW_BASELINE"
    assert t_body["is_stale"] is True
    assert t_body["freshness_status"] == "STALE"
    assert t_body["age_days"] >= 35


def test_quarterly_financials_source_unit_contract_preserves_crores_and_scales_legacy_rupees(tmp_path):
    """
    Verify both get_stock_tearsheet and hydrate_from_snapshot enforce the
    1e7 (₹10,000,000) magnitude-based unit-detection rule:
    - ₹10,000,000 Cr (₹100 lakh Cr/quarter) exceeds India's annual GDP, while the
      largest NSE quarterly revenues/equities in Crores are ~₹300,000 Cr (<< 1e7).
    - Therefore source_url IS NULL rows <= 1e7 (e.g. HAL 7613.25 Cr, LICI 276668.39 Cr)
      are preserved as INR Crores, while > 1e7 rows are scaled by 1e-7 as raw INR Rupees.
    """
    import gzip
    import json
    import pytest
    from src.api.utils import get_db_connection
    from src.storage.hydration import hydrate_from_snapshot

    db_p = tmp_path / "quarterly_units.db"
    db = DatabaseManager(str(db_p))
    db.init_schema()
    with db.write_transaction() as conn:
        conn.execute(
            "INSERT INTO securities_master (symbol, isin, company_name, sector, industry, macro_sector, updated_at, is_active) "
            "VALUES ('HAL', 'INE066F01020', 'Hindustan Aeronautics Ltd', 'Industrials', 'Aerospace', 'Industrials', '2026-12-31T00:00:00Z', 1)"
        )
        conn.execute(
            "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
            "source, provenance_class, price_basis, data_status, is_synthetic, is_eligible_for_training, is_eligible_for_live_analytics) "
            "VALUES ('HAL', '2026-12-31', 'EQ', 4100, 4150, 4080, 4125, 4125, 500000, "
            "'nse_bhavcopy', 'EXCHANGE_OFFICIAL', 'RAW_EXCHANGE', 'final_settled', 0, 1, 1)"
        )
        # 1. Newer source_url IS NULL row already stored in INR Crores
        conn.execute(
            "INSERT INTO financial_statements_quarterly "
            "(symbol, period_end_date, filing_date, source_url, is_audited, revenue, ebitda, net_profit, eps, total_debt, total_equity, cash_flow_from_ops, created_at) "
            "VALUES ('HAL', '2026-09-30', '2026-11-12', NULL, 0, 7613.25, 2569.32, 1935.67, 28.94, 0.0, 32000.0, 1200.0, '2026-12-31T00:00:00Z')"
        )
        # 2. Legacy raw-Rupee row (>1e7 magnitude) with source_url IS NULL
        conn.execute(
            "INSERT INTO financial_statements_quarterly "
            "(symbol, period_end_date, filing_date, source_url, is_audited, revenue, ebitda, net_profit, eps, total_debt, total_equity, cash_flow_from_ops, created_at) "
            "VALUES ('HAL', '2026-06-30', '2026-08-12', NULL, 0, 55151700000.0, 21391400000.0, 15896800000.0, 23.77, 0.0, 300000000000.0, 9000000000.0, '2026-12-31T00:00:00Z')"
        )
        # 3. Official-URL row already in INR Crores
        conn.execute(
            "INSERT INTO financial_statements_quarterly "
            "(symbol, period_end_date, filing_date, source_url, is_audited, revenue, ebitda, net_profit, eps, total_debt, total_equity, cash_flow_from_ops, created_at) "
            "VALUES ('HAL', '2026-03-31', '2026-05-15', 'https://hal-india.co.in/results', 1, 13942.4, 5592.81, 4196.08, 62.74, 0.0, 29000.0, 2500.0, '2026-12-31T00:00:00Z')"
        )

    def _override_db():
        with db.get_connection() as c:
            yield c

    app.dependency_overrides[get_db_connection] = _override_db
    try:
        client = TestClient(app)
        resp = client.get("/api/v1/stocks/HAL/tearsheet")
        assert resp.status_code == 200
        q_list = resp.json()["quarterly_statements"]
        by_period = {q["period_end_date"]: q for q in q_list}
        assert by_period["2026-09-30"]["revenue"] == pytest.approx(7613.25)
        assert by_period["2026-09-30"]["ebitda"] == pytest.approx(2569.32)
        assert by_period["2026-09-30"]["net_profit"] == pytest.approx(1935.67)
        assert by_period["2026-06-30"]["revenue"] == pytest.approx(5515.17)
        assert by_period["2026-06-30"]["ebitda"] == pytest.approx(2139.14)
        assert by_period["2026-06-30"]["net_profit"] == pytest.approx(1589.68)
        assert by_period["2026-03-31"]["revenue"] == pytest.approx(13942.4)
    finally:
        app.dependency_overrides.pop(get_db_connection, None)

    # Verify cold-boot snapshot hydration also preserves Crore source_url=NULL rows
    snap_p = tmp_path / "snap_units.json.gz"
    snap_payload = {
        "securities_master": [
            {
                "symbol": "HAL",
                "isin": "INE066F01020",
                "company_name": "Hindustan Aeronautics Ltd",
                "sector": "Industrials",
                "industry": "Aerospace",
                "macro_sector": "Industrials",
                "updated_at": "2026-12-31T00:00:00Z",
                "is_active": 1,
            }
        ],
        "financial_statements_quarterly": [
            {
                "symbol": "HAL",
                "period_end_date": "2026-09-30",
                "filing_date": "2026-11-12",
                "source_url": None,
                "is_audited": 0,
                "revenue": 7613.25,
                "ebitda": 2569.32,
                "net_profit": 1935.67,
                "eps": 28.94,
                "total_debt": 0.0,
                "total_equity": 32000.0,
                "cash_flow_from_ops": 1200.0,
                "created_at": "2026-12-31T00:00:00Z",
            },
            {
                "symbol": "HAL",
                "period_end_date": "2026-06-30",
                "filing_date": "2026-08-12",
                "source_url": None,
                "is_audited": 0,
                "revenue": 55151700000.0,
                "ebitda": 21391400000.0,
                "net_profit": 15896800000.0,
                "eps": 23.77,
                "total_debt": 0.0,
                "total_equity": 300000000000.0,
                "cash_flow_from_ops": 9000000000.0,
                "created_at": "2026-12-31T00:00:00Z",
            },
        ],
    }
    with gzip.open(snap_p, "wt", encoding="utf-8") as f:
        json.dump(snap_payload, f)

    hyd_db_p = tmp_path / "hydrated_units.db"
    hyd_db = DatabaseManager(str(hyd_db_p))
    hyd_db.init_schema()
    res = hydrate_from_snapshot(hyd_db, snapshot_path=str(snap_p))
    assert res is True
    with hyd_db.get_connection() as conn:
        rows = {
            r["period_end_date"]: dict(r)
            for r in conn.execute("SELECT * FROM financial_statements_quarterly WHERE symbol='HAL'").fetchall()
        }
    assert rows["2026-09-30"]["revenue"] == pytest.approx(7613.25)
    assert rows["2026-09-30"]["source_url"] is None
    assert rows["2026-06-30"]["revenue"] == pytest.approx(5515.17)
    assert rows["2026-06-30"]["source_url"] == "yfinance_quarterly_cr_normalized"


def test_in_memory_injected_connection_disables_background_backfill_without_touching_canonical_db(tmp_path, monkeypatch):
    """
    When get_db_connection yields an in-memory or pathless SQLite connection,
    sparse-history background backfill must be disabled (never silently falling back
    to data/market_lab.db).
    """
    import sqlite3
    import src.api.routes_market as rm_mod
    from src.api.utils import get_db_connection

    tmpl_db = DatabaseManager(str(tmp_path / "schema_tmpl.db"))
    tmpl_db.init_schema()
    mem_conn = sqlite3.connect(":memory:", check_same_thread=False)
    mem_conn.row_factory = sqlite3.Row
    with tmpl_db.get_connection() as src_conn:
        src_conn.backup(mem_conn)
    mem_conn.execute(
        "INSERT INTO securities_master (symbol, isin, company_name, sector, industry, macro_sector, updated_at, is_active) "
        "VALUES ('HAL', 'INE066F01020', 'HAL', 'Industrials', 'Aerospace', 'Industrials', '2026-12-31T00:00:00Z', 1)"
    )
    mem_conn.execute(
        "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
        "source, provenance_class, price_basis, data_status, is_synthetic, is_eligible_for_training, is_eligible_for_live_analytics) "
        "VALUES ('HAL', '2026-12-31', 'EQ', 4100, 4150, 4080, 4125, 4125, 500000, "
        "'nse_bhavcopy', 'EXCHANGE_OFFICIAL', 'RAW_EXCHANGE', 'final_settled', 0, 1, 1)"
    )
    mem_conn.commit()

    calls = []
    monkeypatch.setattr(rm_mod, "sync_yfinance_history_for_symbol", lambda sym, db_path=None: calls.append((sym, db_path)))

    def _override_mem():
        yield mem_conn

    app.dependency_overrides[get_db_connection] = _override_mem
    try:
        client = TestClient(app)
        t_resp = client.get("/api/v1/stocks/HAL/tearsheet")
        assert t_resp.status_code == 200
        h_resp = client.get("/api/v1/stocks/HAL/history")
        assert h_resp.status_code == 200
        assert calls == []
    finally:
        app.dependency_overrides.pop(get_db_connection, None)
        mem_conn.close()

    # Also verify direct sync_yfinance_history_for_symbol("", ":memory:") fails closed without DB writes
    monkeypatch.undo()
    assert rm_mod._resolve_conn_db_path(sqlite3.connect(":memory:")) == ""
    assert rm_mod.sync_yfinance_history_for_symbol("HAL", db_path="") is None
    assert rm_mod.sync_yfinance_history_for_symbol("HAL", db_path=":memory:") is None


def test_universe_audit_semantic_quarterly_contract_and_timing_headers(tmp_path, monkeypatch):
    """
    Verifies universe-wide data-quality audit, semantic missing/corrupted vs reported
    quarterly field normalization, truthful filing status (QUEUED only when a real job
    exists vs NOT_INGESTED), and Server-Timing instrumentation on /screener and /bundle.
    """
    import json
    import pytest
    import src.api.main as main_mod
    import src.api.routes_market as rm_mod
    from src.api.utils import get_db_connection

    db_p = tmp_path / "universe_contract.db"
    db = DatabaseManager(str(db_p))
    db.init_schema()
    with db.write_transaction() as conn:
        for i, (sym, sector) in enumerate([
            ("HAL", "Capital Goods"),
            ("INDUSINDBK", "Financial Services"),
            ("BSE", "Financial Services"),
            ("EFCIL", "Realty"),
            ("QUEUEDCO", "IT"),
        ]):
            conn.execute(
                "INSERT INTO securities_master (symbol, isin, company_name, sector, industry, macro_sector, updated_at, is_active) "
                "VALUES (?, ?, ?, ?, ?, ?, '2026-12-31T00:00:00Z', 1)",
                (sym, f"INE00000{i:04d}", sym, sector, sector, sector),
            )
            conn.execute(
                "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
                "source, provenance_class, price_basis, data_status, is_synthetic, is_eligible_for_training, is_eligible_for_live_analytics) "
                "VALUES (?, '2026-12-24', 'EQ', 100, 105, 95, 102, 102, 50000, "
                "'nse_bhavcopy', 'EXCHANGE_OFFICIAL', 'RAW_EXCHANGE', 'final_settled', 0, 1, 1)",
                (sym,),
            )
        # HAL: complete row + non-financial breakeven 0.0 EBITDA row + all-zero NO_PNL_DATA row
        conn.execute(
            "INSERT INTO financial_statements_quarterly "
            "(symbol, period_end_date, filing_date, source_url, is_audited, revenue, ebitda, net_profit, eps, total_debt, total_equity, cash_flow_from_ops, created_at) "
            "VALUES ('HAL', '2026-09-30', '2026-11-14', NULL, 0, 7613.25, 2569.32, 1935.67, 28.94, 10.03, 43999.42, 0.0, '2026-12-31T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO financial_statements_quarterly "
            "(symbol, period_end_date, filing_date, source_url, is_audited, revenue, ebitda, net_profit, eps, total_debt, total_equity, cash_flow_from_ops, created_at) "
            "VALUES ('HAL', '2025-12-31', '2026-02-14', NULL, 0, 500.0, 0.0, 5.0, 1.2, 1.0, 35000.0, 0.0, '2026-12-31T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO financial_statements_quarterly "
            "(symbol, period_end_date, filing_date, source_url, is_audited, revenue, ebitda, net_profit, eps, total_debt, total_equity, cash_flow_from_ops, created_at) "
            "VALUES ('HAL', '2025-03-31', '2025-05-15', NULL, 0, 0.0, 0.0, 0.0, 0.0, 1.16, 34981.61, 0.0, '2026-12-31T00:00:00Z')"
        )
        # INDUSINDBK: bank with missing EBITDA stored as 0.0 + corrupted snapshot row
        conn.execute(
            "INSERT INTO financial_statements_quarterly "
            "(symbol, period_end_date, filing_date, source_url, is_audited, revenue, ebitda, net_profit, eps, total_debt, total_equity, cash_flow_from_ops, created_at) "
            "VALUES ('INDUSINDBK', '2026-09-30', '2026-11-01', NULL, 0, 6817.38, 0.0, 1241.79, 15.94, 53780.91, 67921.2, 0.0, '2026-12-31T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO financial_statements_quarterly "
            "(symbol, period_end_date, filing_date, source_url, is_audited, revenue, ebitda, net_profit, eps, total_debt, total_equity, cash_flow_from_ops, created_at) "
            "VALUES ('INDUSINDBK', '2026-06-30', '2026-08-01', 'yfinance_quarterly_cr_normalized', 0, 0.0, 0.0, 0.0, 13.31, 0.0, 0.0, 0.0, '2026-12-31T00:00:00Z')"
        )
        # BSE: Company IR URL row missing EBITDA and EPS
        conn.execute(
            "INSERT INTO financial_statements_quarterly "
            "(symbol, period_end_date, filing_date, source_url, is_audited, revenue, ebitda, net_profit, eps, total_debt, total_equity, cash_flow_from_ops, created_at) "
            "VALUES ('BSE', '2026-03-31', '2026-05-10', 'https://www.bseindia.com/investor_relations/financial_results.html', 1, 1580.0, 0.0, 770.0, 0.0, 0.0, 7250.0, 0.0, '2026-12-31T00:00:00Z')"
        )
        # Active job in job_runs only for QUEUEDCO
        conn.execute(
            "INSERT INTO job_runs (job_id, job_type, idempotency_key, status, priority, payload_json, created_at) "
            "VALUES ('job-queuedco-1', 'DYNAMIC_INGEST', 'idem-q1', 'QUEUED', 1, '{\"symbol\": \"QUEUEDCO\"}', '2026-12-31T00:00:00Z')"
        )

    monkeypatch.setattr(rm_mod, "DATABASE_PATH", str(db_p))
    monkeypatch.setattr(main_mod, "DATABASE_PATH", str(db_p))
    monkeypatch.setattr(rm_mod, "sync_yfinance_history_for_symbol", lambda sym: None)

    def _override_db():
        with db.get_connection() as c:
            yield c

    app.dependency_overrides[get_db_connection] = _override_db
    try:
        client = TestClient(app)

        # 1. Semantic quarterly checks on /quarterly & /tearsheet
        ind_ts = client.get("/api/v1/stocks/INDUSINDBK/tearsheet").json()
        q_sep = ind_ts["quarterly_statements"][0]
        assert q_sep["revenue"] == pytest.approx(6817.38)
        assert q_sep["ebitda"] is None
        assert q_sep["field_statuses"]["ebitda"] == "FIELD_UNAVAILABLE"
        assert q_sep["statement_status"] == "PARTIAL_FIELDS"
        q_jun = ind_ts["quarterly_statements"][1]
        assert q_jun["revenue"] is None
        assert q_jun["ebitda"] is None
        assert q_jun["net_profit"] is None
        assert q_jun["eps"] == pytest.approx(13.31)
        assert q_jun["statement_status"] == "CORRUPTED_OR_MISSING_PNL"
        assert q_jun["field_statuses"]["revenue"] == "CORRUPTED_OR_UNAVAILABLE"

        bse_q = client.get("/api/v1/stocks/BSE/quarterly").json()[0]
        assert bse_q["filing_source"] == "Company IR / Exchange (bseindia.com)"
        assert bse_q["ebitda"] is None
        assert bse_q["eps"] is None
        assert bse_q["field_statuses"]["ebitda"] == "FIELD_UNAVAILABLE"
        assert bse_q["field_statuses"]["eps"] == "FIELD_UNAVAILABLE"

        hal_ts = client.get("/api/v1/stocks/HAL/tearsheet").json()
        assert hal_ts["quarterly_statements"][1]["ebitda"] == pytest.approx(0.0)
        assert hal_ts["quarterly_statements"][1]["statement_status"] == "UNVERIFIED_ZERO_FIELDS"
        assert hal_ts["quarterly_statements"][1]["field_statuses"]["ebitda"] == "UNVERIFIED_ZERO_LEGACY"
        assert hal_ts["quarterly_statements"][2]["statement_status"] == "NO_PNL_DATA"
        assert hal_ts["quarterly_statements"][2]["revenue"] is None

        # 2. Truthful quarterly_status (EFCIL NOT_INGESTED vs QUEUEDCO QUEUED)
        efcil_ts = client.get("/api/v1/stocks/EFCIL/tearsheet").json()
        assert efcil_ts["quarterly_status"]["status"] == "NOT_INGESTED"
        assert efcil_ts["quarterly_status"]["active_job_id"] is None

        queued_ts = client.get("/api/v1/stocks/QUEUEDCO/tearsheet").json()
        assert queued_ts["quarterly_status"]["status"] == "QUEUED"
        assert queued_ts["quarterly_status"]["active_job_id"] == "job-queuedco-1"

        # 3. Data-readiness + universe-audit endpoints
        dr = client.get("/api/v1/system/data-readiness").json()
        assert dr["active_universe_count"] == 5
        assert dr["quarterly_covered_symbols"] == 3
        assert dr["quarterly_missing_symbols"] == 2
        assert dr["quarterly_anomalies"]["ebitda_zero_with_revenue"] == 3

        ua = client.get("/api/v1/system/universe-audit?symbol=EFCIL").json()
        assert ua["symbols"][0]["quarterly"]["completeness"] == "NOT_INGESTED"
        assert ua["symbols"][0]["filing_status"] == "NOT_INGESTED"

        # 4. Server-Timing instrumentation on /screener & /bundle
        s_resp = client.get("/api/v1/screener?limit=10")
        assert s_resp.status_code == 200
        assert "Server-Timing" in s_resp.headers
        assert "total;dur=" in s_resp.headers["Server-Timing"]

        b_resp = client.get("/api/v1/stocks/HAL/bundle")
        assert b_resp.status_code == 200
        assert "Server-Timing" in b_resp.headers
        assert "tearsheet_ms" in b_resp.json()["timings_ms"]
    finally:
        app.dependency_overrides.pop(get_db_connection, None)


def test_azure_blob_client_entra_auth_connection_string_compat_and_fail_closed(monkeypatch):
    """
    Verifies AzureBlobClient supports explicit Entra ID auth (AzureCliCredential /
    DefaultAzureCredential), preserves SharedKey connection-string compatibility, stays
    unconfigured when auth mode is omitted (even in hosted CI/Render), and fails closed
    on credential or HTTP errors without leaking tokens.
    """
    import io
    import sys
    import types
    import urllib.error
    import urllib.request
    from src.storage.durable_state import AzureBlobClient, AZURE_STORAGE_SCOPE

    # 1. Unconfigured when connection string and explicit Entra auth mode are absent
    for var in ("AZURE_STORAGE_CONNECTION_STRING", "AZURE_STORAGE_ACCOUNT_NAME", "AZURE_STORAGE_ACCOUNT", "AZURE_STORAGE_AUTH_MODE"):
        monkeypatch.delenv(var, raising=False)
    unconf = AzureBlobClient()
    assert unconf.is_configured is False
    assert unconf.upload_blob("mil-durable-state", "x.json", b"{}") is False
    assert unconf.download_blob("mil-durable-state", "x.json") is None

    # Setting only account name without explicit AZURE_STORAGE_AUTH_MODE must stay unconfigured
    monkeypatch.setenv("AZURE_STORAGE_ACCOUNT_NAME", "milstatearchive74b8")
    assert AzureBlobClient().is_configured is False

    # 2. SharedKey connection-string compatibility
    fake_key_b64 = "dGVzdGtleTAxMjM0NTY3ODkwMTIzNDU2Nzg5MDE="
    sk_client = AzureBlobClient(connection_string=f"AccountName=milstatearchive74b8;AccountKey={fake_key_b64};EndpointSuffix=core.windows.net")
    assert sk_client.is_configured is True
    assert sk_client._auth_kind == "shared_key"
    assert sk_client._build_authorization("GET", "/mil-durable-state/a.json", {"x-ms-date": "Thu, 01 Jan 2027 00:00:00 GMT"}).startswith("SharedKey milstatearchive74b8:")

    # 3. Explicit Entra CLI auth + Bearer upload/download + token caching
    calls = []
    seen_reqs = []

    class _FakeToken:
        def __init__(self, tok, exp):
            self.token = tok
            self.expires_on = exp

    class _FakeCliCred:
        def get_token(self, scope):
            calls.append(("cli", scope))
            return _FakeToken("fake-entra-bearer-token", 9_999_999_999.0)

    default_kwargs = []

    class _FakeDefaultCred:
        def __init__(self, **kwargs):
            default_kwargs.append(kwargs)

        def get_token(self, scope):
            calls.append(("default", scope))
            return _FakeToken("fake-default-token", 9_999_999_999.0)

    fake_az_id = types.SimpleNamespace(AzureCliCredential=_FakeCliCred, DefaultAzureCredential=_FakeDefaultCred)
    monkeypatch.setitem(sys.modules, "azure.identity", fake_az_id)
    monkeypatch.setenv("AZURE_STORAGE_AUTH_MODE", "entra_cli")

    class _FakeResp:
        def __init__(self, status, body=b""):
            self.status = status
            self._body = body

        def read(self):
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def _fake_urlopen(req, timeout=20):
        seen_reqs.append((req.get_method(), req.full_url, dict(req.header_items())))
        if req.get_method() == "PUT":
            return _FakeResp(201)
        return _FakeResp(200, b"payload-bytes")

    monkeypatch.setattr(urllib.request, "urlopen", _fake_urlopen)

    entra_client = AzureBlobClient()
    assert entra_client.is_configured is True
    assert entra_client._auth_kind == "entra"
    assert entra_client.upload_blob("mil-durable-state", "probe.bin", b"abc") is True
    assert entra_client.download_blob("mil-durable-state", "probe.bin") == b"payload-bytes"
    # Token cached across upload + download
    assert calls == [("cli", AZURE_STORAGE_SCOPE)]
    assert seen_reqs[0][0] == "PUT"
    assert seen_reqs[0][2]["Authorization"] == "Bearer fake-entra-bearer-token"
    assert seen_reqs[1][0] == "GET"
    assert seen_reqs[1][2]["Authorization"] == "Bearer fake-entra-bearer-token"

    # 4. Hosted environment (CI/Render) with entra_default disables CLI credential fallback
    monkeypatch.setenv("AZURE_STORAGE_AUTH_MODE", "entra_default")
    monkeypatch.setenv("CI", "true")
    hosted_client = AzureBlobClient()
    assert hosted_client.download_blob("mil-durable-state", "probe.bin") == b"payload-bytes"
    assert default_kwargs[-1]["exclude_interactive_browser_credential"] is True
    assert default_kwargs[-1]["exclude_cli_credential"] is True

    # 5. Fail-closed on credential error & HTTP 403 Forbidden
    class _BrokenCred:
        def get_token(self, scope):
            raise RuntimeError("az login expired")

    broken_client = AzureBlobClient(account_name="milstatearchive74b8", credential=_BrokenCred())
    assert broken_client.upload_blob("mil-durable-state", "probe.bin", b"abc") is False
    assert broken_client.download_blob("mil-durable-state", "probe.bin") is None

    def _http_403(req, timeout=20):
        raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, io.BytesIO(b""))

    monkeypatch.setattr(urllib.request, "urlopen", _http_403)
    assert hosted_client.upload_blob("mil-durable-state", "probe.bin", b"abc") is False
    assert hosted_client.download_blob("mil-durable-state", "probe.bin") is None


def test_domain_pipeline_persistence_across_restart_retry_and_provenance(tmp_path, monkeypatch):
    """
    End-to-end verification for the durable 4-domain pipeline:
      1. Enqueue idempotency & non-silent queue transitions (RETRY_WAIT backoff, UNAVAILABLE_UPSTREAM).
      2. Official NSE Ind-AS XBRL XML parsing & NULL EBITDA preservation (never coerced to 0).
      3. Provenance quarantine (EXCHANGE_OFFICIAL never overwritten by VENDOR_OBSERVED).
      4. Idempotent reruns (no duplicate OHLCV, quarterly, or factor rows).
      5. Cold-start restart survival via Azure durable domain deltas.
      6. API inspector (/system/data-coverage), non-null ohlcv_covered_symbols on /system/data-readiness,
         and truthful DSSL/HAL quarterly_status states.
    """
    import pytest
    from datetime import date, datetime, timedelta, timezone
    from fastapi.testclient import TestClient
    import src.api.main as main_mod
    import src.api.routes_market as rm_mod
    from src.api.main import app
    from src.api.utils import get_db_connection
    from src.data.domain_pipeline import (
        DomainDataPipeline,
        enqueue_backfill_tasks,
        parse_nse_xbrl_quarterly_xml,
    )
    from src.storage.database import DatabaseManager
    from src.storage.durable_state import DurableStateManager

    # Fake in-memory Azure container so durable domain deltas round-trip cleanly
    fake_blobs: dict[str, bytes] = {}

    class _FakeAzureClient:
        is_configured = True

        def upload_blob(self, container: str, blob_name: str, data: bytes, content_type: str = "application/octet-stream") -> bool:
            fake_blobs[f"{container}/{blob_name}"] = bytes(data)
            return True

        def download_blob(self, container: str, blob_name: str):
            return fake_blobs.get(f"{container}/{blob_name}")

        def get_blob_metadata(self, container: str, blob_name: str):
            return {"etag": "mock"} if f"{container}/{blob_name}" in fake_blobs else None

    monkeypatch.setenv("AZURE_STORAGE_CONNECTION_STRING", "AccountName=mockacct;AccountKey=bW9ja2tleQ==;EndpointSuffix=core.windows.net")
    DurableStateManager._instance = None

    db1_path = str(tmp_path / "pipeline_pre_restart.db")
    db1 = DatabaseManager(db1_path)
    db1.init_schema()

    with db1.write_transaction() as conn:
        conn.executemany(
            "INSERT INTO securities_master (symbol, isin, company_name, sector, industry, macro_sector, updated_at, is_active) VALUES (?, ?, ?, ?, ?, ?, '2026-12-31T00:00:00Z', 1)",
            [
                ("HAL", "INE066F01020", "Hindustan Aeronautics Ltd", "Capital Goods", "Capital Goods", "Capital Goods"),
                ("DSSL", "INE000000001", "Dynacons Systems & Solutions Ltd", "IT", "IT Services", "IT"),
                ("HDFCBANK", "INE040A01034", "HDFC Bank Ltd", "Financial Services", "Banks", "Financial Services"),
            ],
        )
        # Seed HAL with 202 official bars
        d0 = date(2026, 3, 1)
        hal_bars = []
        for i in range(202):
            dt_s = (d0 + timedelta(days=i)).isoformat()
            hal_bars.append(
                (
                    "HAL", dt_s, "EQ",
                    4000.0 + i, 4050.0 + i, 3980.0 + i, 4020.0 + i,
                    100000 + i * 10, 4020.0 + i, "nse_bhavcopy",
                    "EXCHANGE_OFFICIAL", "RAW_EXCHANGE", "final_settled", 0, 1, 1,
                )
            )
        conn.executemany(
            """
            INSERT INTO ohlcv_daily (
                symbol, trading_date, series, open, high, low, close, volume, adj_close,
                source, provenance_class, price_basis, data_status, is_synthetic,
                is_eligible_for_training, is_eligible_for_live_analytics
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            hal_bars,
        )

    dsm1 = DurableStateManager(db=db1)
    dsm1.client = _FakeAzureClient()
    DurableStateManager._instance = dsm1

    # Verify NSE Ind-AS XBRL XML parser extracts Crore values & omits EBITDA for financial companies
    sample_xbrl = b"""<?xml version="1.0" encoding="UTF-8"?>
    <xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance"
                xmlns:in-bse-fin="http://www.bseindia.com/xbrl/fin/2020-03-31/in-bse-fin">
      <xbrli:context id="ctx_dur">
        <xbrli:period><xbrli:startDate>2026-07-01</xbrli:startDate><xbrli:endDate>2026-09-30</xbrli:endDate></xbrli:period>
      </xbrli:context>
      <xbrli:context id="ctx_inst">
        <xbrli:period><xbrli:instant>2026-09-30</xbrli:instant></xbrli:period>
      </xbrli:context>
      <in-bse-fin:DateOfEndOfReportingPeriod contextRef="ctx_dur">2026-09-30</in-bse-fin:DateOfEndOfReportingPeriod>
      <in-bse-fin:RevenueFromOperations contextRef="ctx_dur">3255000000</in-bse-fin:RevenueFromOperations>
      <in-bse-fin:ProfitBeforeTax contextRef="ctx_dur">310000000</in-bse-fin:ProfitBeforeTax>
      <in-bse-fin:FinanceCosts contextRef="ctx_dur">20000000</in-bse-fin:FinanceCosts>
      <in-bse-fin:DepreciationDepletionAndAmortisationExpense contextRef="ctx_dur">15000000</in-bse-fin:DepreciationDepletionAndAmortisationExpense>
      <in-bse-fin:ProfitLossForPeriod contextRef="ctx_dur">240000000</in-bse-fin:ProfitLossForPeriod>
      <in-bse-fin:DilutedEarningsLossPerShareFromContinuingAndDiscontinuedOperations contextRef="ctx_dur">18.45</in-bse-fin:DilutedEarningsLossPerShareFromContinuingAndDiscontinuedOperations>
      <in-bse-fin:TotalEquity contextRef="ctx_inst">2400000000</in-bse-fin:TotalEquity>
    </xbrli:xbrl>
    """
    parsed_nonfin = parse_nse_xbrl_quarterly_xml(
        "DSSL",
        sample_xbrl,
        source_url="https://nsearchives.nseindia.com/corporate/xbrl/INTEGRATED_FILING_INDAS_1.xml",
        is_financial_sector=False,
    )
    assert parsed_nonfin is not None
    assert parsed_nonfin["revenue"] == pytest.approx(325.5)
    assert parsed_nonfin["ebitda"] == pytest.approx(34.5)  # (31 + 2 + 1.5) Cr
    assert parsed_nonfin["net_profit"] == pytest.approx(24.0)
    assert parsed_nonfin["eps"] == pytest.approx(18.45)

    parsed_fin = parse_nse_xbrl_quarterly_xml(
        "HDFCBANK",
        sample_xbrl,
        source_url="https://nsearchives.nseindia.com/corporate/xbrl/INTEGRATED_FILING_INDAS_2.xml",
        is_financial_sector=True,
    )
    assert parsed_fin is not None
    assert parsed_fin["ebitda"] is None  # Financial company EBITDA must remain NULL, not 0.0!

    # Enqueue backfill tasks for DSSL & HAL, verifying idempotent deduplication
    enq1 = enqueue_backfill_tasks(db1, ["DSSL", "HAL"], domains=["ohlcv", "quarterly", "factors"])
    assert enq1["enqueued"] == 6
    enq2 = enqueue_backfill_tasks(db1, ["DSSL", "HAL"], domains=["ohlcv", "quarterly", "factors"])
    assert enq2["enqueued"] == 0
    assert enq2["skipped"] == 6

    # Attempt 1: simulate HTTP 503 on DSSL OHLCV and 0-row upstream unavailable on HAL quarterly
    attempts = {"dssl_ohlcv": 0}

    def _ohlcv_fetcher(sym: str):
        if sym == "DSSL":
            attempts["dssl_ohlcv"] += 1
            if attempts["dssl_ohlcv"] == 1:
                return [], "HTTP 503 Service Unavailable"
            bars = []
            d_start = date(2026, 2, 1)
            for i in range(260):
                dt_s = (d_start + timedelta(days=i)).isoformat()
                bars.append({
                    "symbol": "DSSL",
                    "trading_date": dt_s,
                    "series": "EQ",
                    "open": 900.0 + i,
                    "high": 920.0 + i,
                    "low": 890.0 + i,
                    "close": 910.0 + i,
                    "ltp": 910.0 + i,
                    "volume": 50000 + i * 5,
                    "adj_close": 910.0 + i,
                    "source": "YFINANCE_DYNAMIC_BACKFILL",
                    "auto_adjust": False,
                })
            return bars, None
        # For HAL, try overlapping vendor bar on existing EXCHANGE_OFFICIAL date 2026-03-01
        return [{
            "symbol": "HAL",
            "trading_date": "2026-03-01",
            "series": "EQ",
            "open": 999.0,
            "high": 999.0,
            "low": 999.0,
            "close": 999.0,
            "ltp": 999.0,
            "volume": 1,
            "adj_close": 999.0,
            "source": "YFINANCE_DYNAMIC_BACKFILL",
            "auto_adjust": False,
        }], None

    def _quarterly_fetcher(sym: str, is_fin: bool):
        if sym == "DSSL":
            return [parsed_nonfin], "NSE_INTEGRATED_XBRL", None
        return [], "UNAVAILABLE_UPSTREAM", None

    pipe = DomainDataPipeline(db1, ohlcv_fetcher=_ohlcv_fetcher, quarterly_fetcher=_quarterly_fetcher)
    t0 = datetime(2027, 1, 1, 10, 0, tzinfo=timezone.utc)
    res1 = pipe.process_queue(max_items=10, domains=["ohlcv", "quarterly", "factors"], rate_limit_delay=0.0, now_dt=t0)
    assert res1["retry_wait"] >= 1
    assert res1["unavailable_upstream"] >= 1

    # Verify DSSL OHLCV entered RETRY_WAIT (not silently marked SUCCEEDED), HAL quarterly is UNAVAILABLE_UPSTREAM
    with db1.get_readonly_connection() as conn:
        dssl_q = conn.execute(
            "SELECT status, next_retry_at, last_error FROM data_backfill_queue WHERE symbol='DSSL' AND domain='ohlcv'"
        ).fetchone()
        assert dssl_q["status"] == "RETRY_WAIT"
        assert dssl_q["next_retry_at"] is not None
        assert "503" in str(dssl_q["last_error"])

        hal_q = conn.execute(
            "SELECT status, last_error FROM data_backfill_queue WHERE symbol='HAL' AND domain='quarterly'"
        ).fetchone()
        assert hal_q["status"] == "UNAVAILABLE_UPSTREAM"

        # Verify HAL EXCHANGE_OFFICIAL row was NOT overwritten by vendor bar
        hal_bar = conn.execute(
            "SELECT close, provenance_class FROM ohlcv_daily WHERE symbol='HAL' AND trading_date='2026-03-01'"
        ).fetchone()
        assert hal_bar["close"] == pytest.approx(4020.0)
        assert hal_bar["provenance_class"] == "EXCHANGE_OFFICIAL"

    # Attempt 2 at t0 + 60s (past 30s backoff): DSSL OHLCV succeeds & recompute factors + flush Azure deltas
    t1 = t0 + timedelta(seconds=60)
    res2 = pipe.process_queue(max_items=10, domains=["ohlcv", "factors"], rate_limit_delay=0.0, now_dt=t1)
    assert res2["succeeded"] >= 1

    # Re-enqueue with force=True and re-run DSSL OHLCV & quarterly -> verify 0 duplicate rows created!
    enqueue_backfill_tasks(db1, ["DSSL"], domains=["ohlcv", "quarterly"], force=True)
    pipe.process_queue(max_items=10, domains=["ohlcv", "quarterly", "factors"], rate_limit_delay=0.0, now_dt=t1 + timedelta(seconds=10))
    with db1.get_readonly_connection() as conn:
        dssl_o_cnt = conn.execute("SELECT COUNT(*) FROM ohlcv_daily WHERE symbol='DSSL'").fetchone()[0]
        dssl_q_cnt = conn.execute("SELECT COUNT(*) FROM financial_statements_quarterly WHERE symbol='DSSL'").fetchone()[0]
        dssl_f_cnt = conn.execute("SELECT COUNT(*) FROM quant_factors_daily WHERE symbol='DSSL'").fetchone()[0]
        assert dssl_o_cnt == 260
        assert dssl_q_cnt == 1
        assert dssl_f_cnt == 260

    flush_res = dsm1.flush_domain_deltas(domains=["ohlcv", "quarterly", "factors", "reference"])
    assert flush_res["synced"] is True
    assert set(flush_res["uploaded"].keys()) == {"ohlcv", "quarterly", "factors", "reference"}

    # Simulate fresh Render container cold start on an empty DB2 and restore durable domain deltas
    db2_path = str(tmp_path / "pipeline_post_restart.db")
    db2 = DatabaseManager(db2_path)
    db2.init_schema()
    with db2.write_transaction() as conn:
        conn.executemany(
            "INSERT INTO securities_master (symbol, isin, company_name, sector, industry, macro_sector, updated_at, is_active) VALUES (?, ?, ?, ?, ?, ?, '2026-12-31T00:00:00Z', 1)",
            [
                ("DSSL", "INE000000001", "Dynacons Systems & Solutions Ltd", "IT", "IT Services", "IT"),
                ("HAL", "INE066F01020", "Hindustan Aeronautics Ltd", "Capital Goods", "Capital Goods", "Capital Goods"),
            ],
        )

    dsm2 = DurableStateManager(db=db2)
    dsm2.client = _FakeAzureClient()
    DurableStateManager._instance = dsm2

    restored = dsm2.restore_domain_deltas()
    assert restored["status"] == "RESTORED"
    assert restored["rejected"] == {}
    assert restored["restored"]["ohlcv"]["ohlcv_daily"] >= 260
    assert restored["restored"]["quarterly"]["financial_statements_quarterly"] == 1
    assert restored["restored"]["factors"]["quant_factors_daily"] >= 260

    monkeypatch.setattr(rm_mod, "DATABASE_PATH", db2_path)
    monkeypatch.setattr(main_mod, "DATABASE_PATH", db2_path)
    monkeypatch.setattr(rm_mod, "sync_yfinance_history_for_symbol", lambda sym: None)

    # Verify HTTP endpoints against restored DB2
    def _override_db():
        with db2.get_readonly_connection() as conn:
            yield conn

    app.dependency_overrides[get_db_connection] = _override_db
    try:
        client = TestClient(app)
        cov_resp = client.get("/api/v1/system/data-coverage?symbol=DSSL")
        assert cov_resp.status_code == 200
        cov = cov_resp.json()
        assert cov["summary"]["durability"]["survives_redeploy"] is True
        assert cov["symbols"][0]["symbol"] == "DSSL"
        assert cov["symbols"][0]["domains"]["ohlcv"]["rows_count"] == 260
        assert cov["symbols"][0]["domains"]["ohlcv"]["status"] == "CURRENT"
        assert cov["symbols"][0]["domains"]["quarterly"]["rows_count"] == 1
        assert cov["symbols"][0]["domains"]["quarterly"]["status"] == "CURRENT"

        dr_resp = client.get("/api/v1/system/data-readiness")
        assert dr_resp.status_code == 200
        dr_json = dr_resp.json()
        assert isinstance(dr_json["ohlcv_covered_symbols"], int)
        assert dr_json["ohlcv_covered_symbols"] >= 2

        dssl_ts = client.get("/api/v1/stocks/DSSL/tearsheet").json()
        assert dssl_ts["quarterly_status"]["status"] == "AVAILABLE"
        assert dssl_ts["quarterly_status"]["survives_redeploy"] is True
        assert dssl_ts["quarterly_statements"][0]["revenue"] == pytest.approx(325.5)

        hal_ts = client.get("/api/v1/stocks/HAL/tearsheet").json()
        assert hal_ts["quarterly_status"]["status"] == "UNAVAILABLE"
        assert "NO_QUARTERLY_FILINGS_RETURNED" in str(hal_ts["quarterly_status"]["last_error"])

        # Enqueue & run endpoints respond without writing protected workspace DB
        enq_api = client.post("/api/v1/system/backfill/enqueue", json={"symbols": ["HAL"], "domains": ["reference"]})
        assert enq_api.status_code == 200
        assert enq_api.json()["enqueued"] == 1
    finally:
        app.dependency_overrides.pop(get_db_connection, None)
        DurableStateManager._instance = None


def test_domain_delta_durability_dirty_retention_fail_closed_checksum_and_cas_lock(tmp_path, monkeypatch):
    """
    Verifies all three concrete durability fixes in DurableStateManager / AzureBlobClient:
      1. Dirty flags are retained when metadata pointer upload fails, and cleared only after both succeed.
      2. restore_domain_deltas fails closed when metadata is missing, corrupt, or lacks domain sha256.
      3. Concurrent writers serialize via distributed writer lock and preserve sibling pointers via 412 CAS.
      4. SharedKey signing incorporates If-Match and If-None-Match in canonical slots 9 & 10.
    """
    import datetime as dt_mod
    import json
    from src.storage.database import DatabaseManager
    from src.storage.durable_state import (
        AzureBlobClient,
        CONTAINER_NAME,
        DOMAIN_DELTA_META_BLOB,
        DOMAIN_WRITER_LOCK_BLOB,
        DurableStateManager,
    )

    # 1. SharedKey conditional header signing check
    fake_key_b64 = "dGVzdGtleTAxMjM0NTY3ODkwMTIzNDU2Nzg5MDE="
    sk = AzureBlobClient(
        connection_string=f"AccountName=milstatearchive74b8;AccountKey={fake_key_b64};EndpointSuffix=core.windows.net"
    )
    sig_plain = sk._sign_request("PUT", "/mil-durable-state/x.json", {"x-ms-date": "Thu, 01 Jan 2027 00:00:00 GMT", "Content-Length": "2", "Content-Type": "application/json"})
    sig_if_match = sk._sign_request("PUT", "/mil-durable-state/x.json", {"x-ms-date": "Thu, 01 Jan 2027 00:00:00 GMT", "Content-Length": "2", "Content-Type": "application/json", "If-Match": '"etag-1"'})
    sig_if_none = sk._sign_request("PUT", "/mil-durable-state/x.json", {"x-ms-date": "Thu, 01 Jan 2027 00:00:00 GMT", "Content-Length": "2", "Content-Type": "application/json", "If-None-Match": "*"})
    assert sig_plain != sig_if_match
    assert sig_plain != sig_if_none
    assert sig_if_match != sig_if_none

    class _ETagFakeAzureClient:
        is_configured = True

        def __init__(self):
            self.blobs: dict[str, tuple[bytes, str]] = {}
            self.seq = 0
            self.fail_meta_put = False
            self.on_before_meta_put = None

        def _next_etag(self) -> str:
            self.seq += 1
            return f'"etag-{self.seq}"'

        def upload_blob_conditional(self, container: str, blob_name: str, data: bytes, content_type: str = "application/octet-stream", *, if_match=None, if_none_match=None):
            key = f"{container}/{blob_name}"
            if blob_name == DOMAIN_DELTA_META_BLOB and self.on_before_meta_put is not None:
                cb = self.on_before_meta_put
                self.on_before_meta_put = None
                cb(self)
            if blob_name == DOMAIN_DELTA_META_BLOB and self.fail_meta_put:
                return False, None, 500
            cur = self.blobs.get(key)
            if if_none_match == "*" and cur is not None:
                return False, None, 409
            if if_match is not None:
                if cur is None or cur[1] != if_match:
                    return False, None, 412
            et = self._next_etag()
            self.blobs[key] = (bytes(data), et)
            return True, et, 201

        def upload_blob(self, container: str, blob_name: str, data: bytes, content_type: str = "application/octet-stream") -> bool:
            ok, _, _ = self.upload_blob_conditional(container, blob_name, data, content_type)
            return ok

        def download_blob_with_etag(self, container: str, blob_name: str):
            key = f"{container}/{blob_name}"
            cur = self.blobs.get(key)
            if cur is None:
                return None, None, 404
            return cur[0], cur[1], 200

        def download_blob(self, container: str, blob_name: str):
            body, _, _ = self.download_blob_with_etag(container, blob_name)
            return body

        def delete_blob_conditional(self, container: str, blob_name: str, *, if_match=None) -> bool:
            key = f"{container}/{blob_name}"
            cur = self.blobs.get(key)
            if cur is None:
                return False
            if if_match is not None and cur[1] != if_match:
                return False
            del self.blobs[key]
            return True

    monkeypatch.setenv("AZURE_STORAGE_CONNECTION_STRING", f"AccountName=mock;AccountKey={fake_key_b64};EndpointSuffix=core.windows.net")
    DurableStateManager._instance = None

    db_path = str(tmp_path / "durability_src.db")
    db = DatabaseManager(db_path)
    db.init_schema()
    with db.write_transaction() as conn:
        conn.execute(
            "INSERT INTO securities_master (symbol, isin, company_name, sector, industry, macro_sector, updated_at, is_active) "
            "VALUES ('DSSL', 'INE000000001', 'Dynacons', 'IT', 'IT', 'IT', '2027-01-01T00:00:00Z', 1)"
        )
        conn.execute(
            "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, "
            "source, provenance_class, price_basis, data_status, is_synthetic, is_eligible_for_training, is_eligible_for_live_analytics) "
            "VALUES ('DSSL', '2027-01-01', 'EQ', 900, 910, 895, 905, 905, 50000, "
            "'YFINANCE_DYNAMIC_BACKFILL', 'VENDOR_OBSERVED', 'RAW_EXCHANGE', 'vendor_observed', 0, 0, 1)"
        )

    client = _ETagFakeAzureClient()
    dsm = DurableStateManager(db=db)
    dsm.client = client

    # 2. Metadata upload failure retains dirty flags
    dsm.mark_domain_dirty(["ohlcv", "quarterly"])
    client.fail_meta_put = True
    fail_res = dsm.flush_domain_deltas()
    assert fail_res["synced"] is False
    assert fail_res["metadata_synced"] is False
    assert fail_res["status"] == "PARTIAL"
    assert "ohlcv" in dsm._dirty_domains
    assert "quarterly" in dsm._dirty_domains

    # Retry succeeds and clears dirty flags
    client.fail_meta_put = False
    ok_res = dsm.flush_domain_deltas()
    assert ok_res["synced"] is True
    assert ok_res["metadata_synced"] is True
    assert len(dsm._dirty_domains) == 0

    # 3. Fail-closed restore when metadata is missing, corrupt, or missing a domain checksum
    db_cold = DatabaseManager(str(tmp_path / "durability_cold.db"))
    db_cold.init_schema()
    with db_cold.write_transaction() as conn:
        conn.execute(
            "INSERT INTO securities_master (symbol, isin, company_name, sector, industry, macro_sector, updated_at, is_active) "
            "VALUES ('DSSL', 'INE000000001', 'Dynacons', 'IT', 'IT', 'IT', '2027-01-01T00:00:00Z', 1)"
        )
    dsm_cold = DurableStateManager(db=db_cold)
    dsm_cold.client = client

    saved_meta = client.blobs.pop(f"{CONTAINER_NAME}/{DOMAIN_DELTA_META_BLOB}")
    missing_res = dsm_cold.restore_domain_deltas()
    assert missing_res["status"] == "REJECTED"
    assert missing_res["restored"] == {}
    assert missing_res["rejected"]["ohlcv"] == "missing_metadata_checksum"

    client.blobs[f"{CONTAINER_NAME}/{DOMAIN_DELTA_META_BLOB}"] = (b"{not-valid-json", '"bad-etag"')
    corrupt_res = dsm_cold.restore_domain_deltas()
    assert corrupt_res["status"] == "REJECTED"
    assert corrupt_res["rejected"]["ohlcv"] == "invalid_metadata"

    # Remove ohlcv sha256 while keeping quarterly valid -> ohlcv rejected, quarterly restores
    meta_obj = json.loads(saved_meta[0].decode("utf-8"))
    meta_obj["domains"]["ohlcv"].pop("sha256", None)
    client.blobs[f"{CONTAINER_NAME}/{DOMAIN_DELTA_META_BLOB}"] = (json.dumps(meta_obj).encode("utf-8"), '"partial-meta"')
    partial_res = dsm_cold.restore_domain_deltas()
    assert "quarterly" in partial_res["restored"]
    assert partial_res["rejected"]["ohlcv"] == "missing_metadata_checksum"
    with db_cold.get_readonly_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM ohlcv_daily").fetchone()[0] == 0

    # Restore valid metadata cleanly
    client.blobs[f"{CONTAINER_NAME}/{DOMAIN_DELTA_META_BLOB}"] = saved_meta

    # 4. Concurrent writer lock contention + expired lock takeover + CAS 412 merge
    future_exp = (dt_mod.datetime.now(dt_mod.timezone.utc) + dt_mod.timedelta(minutes=5)).isoformat()
    client.blobs[f"{CONTAINER_NAME}/{DOMAIN_WRITER_LOCK_BLOB}"] = (
        json.dumps({"holder": "other-worker", "expires_at": future_exp}).encode("utf-8"),
        '"active-lock"',
    )
    dsm.mark_domain_dirty(["ohlcv"])
    lock_res = dsm.flush_domain_deltas(lock_attempts=1, lock_retry_sleep_s=0.0)
    assert lock_res["status"] == "LOCK_CONTENTION"
    assert lock_res["synced"] is False
    assert "ohlcv" in dsm._dirty_domains

    # Expired lock is taken over cleanly & CAS 412 preserves concurrent sibling domain pointer
    past_exp = (dt_mod.datetime.now(dt_mod.timezone.utc) - dt_mod.timedelta(minutes=5)).isoformat()
    client.blobs[f"{CONTAINER_NAME}/{DOMAIN_WRITER_LOCK_BLOB}"] = (
        json.dumps({"holder": "crashed-worker", "expires_at": past_exp}).encode("utf-8"),
        '"stale-lock"',
    )

    def _concurrent_sibling_write(c: _ETagFakeAzureClient):
        cur_m = json.loads(c.blobs[f"{CONTAINER_NAME}/{DOMAIN_DELTA_META_BLOB}"][0].decode("utf-8"))
        cur_m["domains"]["factors"] = {"blob_name": "durable_domains/factors_delta.json.gz", "sha256": "deadbeef" * 8}
        c.blobs[f"{CONTAINER_NAME}/{DOMAIN_DELTA_META_BLOB}"] = (json.dumps(cur_m).encode("utf-8"), '"cas-raced-etag"')

    client.on_before_meta_put = _concurrent_sibling_write
    cas_res = dsm.flush_domain_deltas(["ohlcv"])
    assert cas_res["synced"] is True
    final_meta = json.loads(client.blobs[f"{CONTAINER_NAME}/{DOMAIN_DELTA_META_BLOB}"][0].decode("utf-8"))
    assert "ohlcv" in final_meta["domains"]
    assert final_meta["domains"]["factors"]["sha256"] == "deadbeef" * 8
    assert f"{CONTAINER_NAME}/{DOMAIN_WRITER_LOCK_BLOB}" not in client.blobs
    DurableStateManager._instance = None


def test_recurring_domain_backfill_workflow_and_worker_resume(tmp_path, monkeypatch):
    """
    Verifies .github/workflows/cloud_domain_backfill.yml defines a bounded recurring schedule
    with anti-overlap concurrency, and scripts/cloud_worker.py --mode domain_backfill enqueues
    missing symbols, respects RETRY_WAIT timers, and resumes cleanly across runs.
    """
    import io
    import sys
    import types
    import urllib.error
    import urllib.request
    import pytest
    import yaml
    from pathlib import Path
    import scripts.cloud_worker as cw
    from src.storage.database import DatabaseManager
    from src.storage.durable_state import DurableStateManager

    wf_path = Path(".github/workflows/cloud_domain_backfill.yml")
    assert wf_path.exists()
    wf = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
    on_cfg = wf.get("on") or wf.get(True)
    assert "schedule" in on_cfg and len(on_cfg["schedule"]) >= 1
    assert wf["concurrency"]["cancel-in-progress"] is False
    job_cfg = wf["jobs"]["domain-backfill"]
    assert "MIL_ENABLE_DOMAIN_BACKFILL_SCHEDULE" in str(job_cfg.get("if", ""))
    assert "secrets." not in str(job_cfg.get("if", ""))
    assert job_cfg["permissions"].get("id-token") == "write"
    for step in job_cfg["steps"]:
        if "if" in step:
            assert "secrets." not in str(step["if"]), f"GitHub Actions forbids secrets.* in if: {step['if']}"
    oidc_steps = [s for s in job_cfg["steps"] if str(s.get("uses", "")).startswith("azure/login@")]
    assert len(oidc_steps) == 1
    assert "vars.AZURE_STORAGE_AUTH_MODE == 'entra_cli'" in str(oidc_steps[0].get("if", ""))
    run_cmd = job_cfg["steps"][-1]["run"]
    assert "--mode domain_backfill" in run_cmd
    assert "--max-items" in run_cmd
    assert "--require-durable-sync" in run_cmd

    db_path = str(tmp_path / "worker_resume.db")
    db = DatabaseManager(db_path)
    db.init_schema()
    with db.write_transaction() as conn:
        conn.executemany(
            "INSERT INTO securities_master (symbol, isin, company_name, sector, industry, macro_sector, updated_at, is_active, is_nifty50) "
            "VALUES (?, ?, ?, 'IT', 'IT', 'IT', '2027-01-01T00:00:00Z', 1, ?)",
            [
                ("DSSL", "INE000000001", "Dynacons", 0),
                ("TCS", "INE467B01029", "TCS", 1),
            ],
        )

    # Simulate partial run: TCS succeeds, DSSL fails once -> RETRY_WAIT; second run skips TCS & DSSL before retry_after
    import src.data.domain_pipeline as dp_mod
    monkeypatch.setattr(cw, "bootstrap_worker_db", lambda **kw: {})
    calls = []

    class _FakePipe(dp_mod.DomainDataPipeline):
        def __init__(self, db_mgr):
            def _qf(sym, is_fin):
                calls.append(sym)
                if sym == "TCS":
                    return [{
                        "symbol": "TCS", "period_end_date": "2026-09-30", "filing_date": "2026-10-15",
                        "source_url": "https://nsearchives.nseindia.com/x.xml", "is_audited": 1,
                        "revenue": 65000.0, "ebitda": 18000.0, "net_profit": 12000.0, "eps": 33.0,
                        "total_debt": 0.0, "total_equity": 90000.0, "cash_flow_from_ops": None,
                    }], "NSE_INTEGRATED_XBRL", None
                return [], "NSE_INTEGRATED_XBRL", "HTTP 503 transient"
            super().__init__(db_mgr, quarterly_fetcher=_qf)

    monkeypatch.setattr(dp_mod, "DomainDataPipeline", _FakePipe)
    monkeypatch.setattr("sys.argv", [
        "cloud_worker.py", "--mode", "domain_backfill", "--db-path", db_path,
        "--domains", "quarterly", "--max-items", "5", "--rate-limit-delay", "0.0", "--enqueue-missing", "--dry-run"
    ])
    cw.main()
    assert set(calls) == {"TCS", "DSSL"}

    # Immediate second run respects RETRY_WAIT backoff on DSSL and skips already-processed TCS
    calls.clear()
    cw.main()
    assert calls == []

    # Verify --require-durable-sync fails closed BEFORE calling providers if Azure credentials are absent
    for var in ("AZURE_STORAGE_CONNECTION_STRING", "AZURE_STORAGE_ACCOUNT_NAME", "AZURE_STORAGE_ACCOUNT", "AZURE_STORAGE_AUTH_MODE"):
        monkeypatch.delenv(var, raising=False)
    DurableStateManager._instance = None
    monkeypatch.setattr("sys.argv", [
        "cloud_worker.py", "--mode", "domain_backfill", "--db-path", db_path,
        "--domains", "quarterly", "--max-items", "5", "--require-durable-sync"
    ])
    with pytest.raises(SystemExit, match="FAIL-CLOSED"):
        cw.main()
    assert calls == []

    # Verify CI=true + AZURE_STORAGE_AUTH_MODE=entra_cli uses AzureCliCredential (matching azure/login@v2)
    # and fails closed on HTTP 403 BEFORE touching providers
    class _FakeToken:
        def __init__(self, tok):
            self.token = tok
            self.expires_on = 9_999_999_999.0

    cli_calls = []

    class _FakeCliCred:
        def get_token(self, scope):
            cli_calls.append(scope)
            return _FakeToken("oidc-cli-token")

    monkeypatch.setitem(sys.modules, "azure.identity", types.SimpleNamespace(AzureCliCredential=_FakeCliCred, DefaultAzureCredential=object))
    monkeypatch.setenv("CI", "true")
    monkeypatch.setenv("AZURE_STORAGE_ACCOUNT_NAME", "milstatearchive74b8")
    monkeypatch.setenv("AZURE_STORAGE_AUTH_MODE", "entra_cli")

    def _blob_403(req, timeout=20):
        raise urllib.error.HTTPError(req.full_url, 403, "Forbidden", {}, io.BytesIO(b""))

    monkeypatch.setattr(urllib.request, "urlopen", _blob_403)
    DurableStateManager._instance = None
    with pytest.raises(SystemExit, match="HTTP 403"):
        cw.main()
    assert len(cli_calls) == 1
    assert calls == []

    # When Blob preflight returns 404 (empty container, valid RBAC), preflight passes and pipeline proceeds
    def _blob_404(req, timeout=20):
        raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b""))

    monkeypatch.setattr(urllib.request, "urlopen", _blob_404)
    DurableStateManager._instance = None
    cw.main()
    DurableStateManager._instance = None
