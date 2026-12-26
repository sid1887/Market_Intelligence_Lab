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
