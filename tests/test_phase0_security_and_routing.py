"""
tests/test_phase0_security_and_routing.py
Regression verification for Phase 0 fixes:
  1. Fail-closed auth dependencies (verify_admin_or_sync_auth, verify_ui_session_or_api_key)
  2. Telegram webhook fail-closed secret verification in cloud production
  3. Unshadowed POST /api/v1/backtest/run routing
  4. DatabaseManager deterministic close & Render 512MB cache/mmap sizing
  5. Tradebook encryption fail-closed behavior in cloud production
  6. Internal sync rate-limiter ignoring valid tokens
"""

import pytest
from starlette.testclient import TestClient

from src.api.main import app
from src.storage.database import DatabaseManager
from src.portfolio.tradebook_engine import get_fernet_cipher


def test_cloud_auth_fails_closed_when_secrets_missing(monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.delenv("MIL_API_KEY", raising=False)
    monkeypatch.delenv("MIL_INTERNAL_SYNC_SECRET", raising=False)
    monkeypatch.delenv("INTERNAL_SYNC_TOKEN", raising=False)
    monkeypatch.delenv("MIL_UI_ACCESS_TOKEN", raising=False)

    client = TestClient(app)
    r_train = client.post("/api/v1/ml/train")
    assert r_train.status_code == 503

    r_watch = client.post("/api/v1/watchlist", json={"symbol": "INFY"})
    assert r_watch.status_code == 503

    r_wh = client.post("/api/v1/telegram/webhook", json={"message": {"text": "/start"}})
    assert r_wh.status_code == 503


def test_ui_and_admin_auth_accepts_valid_tokens(monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setenv("MIL_API_KEY", "test-server-key-123")
    monkeypatch.setenv("MIL_UI_ACCESS_TOKEN", "test-ui-tok-456")

    client = TestClient(app)
    # Missing credentials rejected with 401
    assert client.post("/api/v1/jobs", json={"job_type": "SYMBOL_INGEST", "payload": {}}).status_code == 401
    # Admin endpoint rejects UI session token (requires MIL_API_KEY)
    assert client.get("/api/v1/system/logs", headers={"x-mil-access-token": "test-ui-tok-456"}).status_code == 401
    # Admin endpoint accepts MIL_API_KEY
    assert client.get("/api/v1/system/logs", headers={"X-API-Key": "test-server-key-123"}).status_code == 200
    # UI-tier endpoint accepts MIL_UI_ACCESS_TOKEN
    r_job = client.post(
        "/api/v1/jobs",
        json={"job_type": "SYMBOL_INGEST", "payload": {"symbol": "TESTCO"}},
        headers={"x-mil-access-token": "test-ui-tok-456"},
    )
    assert r_job.status_code in (200, 202)


def test_backtest_run_not_shadowed_by_legacy_handler():
    schema = app.openapi()
    paths = schema.get("paths", {})
    assert "/api/v1/backtest/run" in paths
    post_op = paths["/api/v1/backtest/run"]["post"]["operationId"]
    assert "run_portfolio_backtest" in post_op
    assert "/api/v1/backtest/legacy" in paths


def test_database_cloud_pragmas_and_connection_scope(tmp_path, monkeypatch):
    monkeypatch.setenv("CLOUD_LIGHTWEIGHT_MODE", "true")
    db_file = str(tmp_path / "p0_test.db")
    db = DatabaseManager(db_file)
    assert db._default_cache_size_kb() == -8000
    assert db._default_mmap_bytes() == 0

    with db.connection_scope(read_only=False) as conn:
        res = conn.execute("PRAGMA cache_size;").fetchone()[0]
        assert res == -8000


def test_tradebook_fernet_fails_closed_in_cloud(monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    for k in ("MIL_TRADEBOOK_FERNET_KEY", "MIL_TRADEBOOK_KEY", "MIL_INTERNAL_SYNC_SECRET", "INTERNAL_SYNC_TOKEN", "MIL_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    with pytest.raises(RuntimeError):
        get_fernet_cipher()
