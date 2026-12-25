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
