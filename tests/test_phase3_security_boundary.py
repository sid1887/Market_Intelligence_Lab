"""
tests/test_phase3_security_boundary.py
Hermetic Phase 3 security boundary tests:
  - Unauthenticated, unauthorized (wrong-tier), valid, and cross-origin CORS requests
  - All newly guarded mutating routes (/backtest/legacy, /backtest/analytics, /system/client-logs)
  - Deliberate public exception (/api/v1/telegram/webhook) secret-token enforcement
  - Static check that no NEXT_PUBLIC_* secret or localStorage token remains in frontend/src
"""

from pathlib import Path
from fastapi.testclient import TestClient


ROOT = Path(__file__).resolve().parents[1]


def _client():
    from src.api.main import app
    return TestClient(app)


def test_unauthenticated_mutations_rejected(monkeypatch):
    monkeypatch.setenv("MIL_API_KEY", "test-admin-key-p3")
    monkeypatch.setenv("MIL_UI_ACCESS_TOKEN", "test-ui-token-p3")
    monkeypatch.setenv("RENDER", "true")
    client = _client()

    for path, body in [
        ("/api/v1/backtest/legacy", {"strategy_name": "MOMENTUM"}),
        ("/api/v1/backtest/analytics", {"equity_curve": []}),
        ("/api/v1/system/client-logs", {"level": "ERROR", "message": "boom"}),
        ("/api/v1/watchlist", {"symbol": "INFY"}),
        ("/api/v1/ml/train", {"horizons": [20]}),
        ("/api/v1/portfolio/execute", {"account_id": "paper_alpha_1"}),
    ]:
        resp = client.post(path, json=body)
        assert resp.status_code == 401, f"Expected 401 for unauthenticated {path}, got {resp.status_code}"


def test_wrong_tier_and_invalid_tokens_rejected(monkeypatch):
    monkeypatch.setenv("MIL_API_KEY", "test-admin-key-p3")
    monkeypatch.setenv("MIL_UI_ACCESS_TOKEN", "test-ui-token-p3")
    monkeypatch.setenv("RENDER", "true")
    client = _client()

    # UI session token MUST NOT grant access to admin/portfolio mutation endpoints
    for admin_path, body in [
        ("/api/v1/ml/train", {"horizons": [20]}),
        ("/api/v1/portfolio/execute", {"account_id": "paper_alpha_1"}),
    ]:
        resp = client.post(admin_path, json=body, headers={"x-mil-access-token": "test-ui-token-p3"})
        assert resp.status_code == 401, f"Expected 401 for UI token on admin route {admin_path}, got {resp.status_code}"

    # Wrong UI token on UI-tier mutation must return 401
    resp_bad = client.post(
        "/api/v1/system/client-logs",
        json={"level": "WARNING", "message": "test"},
        headers={"x-mil-access-token": "wrong-token"},
    )
    assert resp_bad.status_code == 401


def test_valid_ui_session_mutations_succeed(monkeypatch):
    monkeypatch.setenv("MIL_API_KEY", "test-admin-key-p3")
    monkeypatch.setenv("MIL_UI_ACCESS_TOKEN", "test-ui-token-p3")
    monkeypatch.setenv("RENDER", "true")
    client = _client()

    resp_log = client.post(
        "/api/v1/system/client-logs",
        json={"level": "WARNING", "message": "phase3 valid client log"},
        headers={"x-mil-access-token": "test-ui-token-p3"},
    )
    assert resp_log.status_code == 200
    assert resp_log.json()["status"] == "recorded"

    resp_analytics = client.post(
        "/api/v1/backtest/analytics",
        json={"equity_curve": []},
        headers={"x-mil-access-token": "test-ui-token-p3"},
    )
    assert resp_analytics.status_code == 200
    assert "rolling_series" in resp_analytics.json()


def test_telegram_webhook_public_exception_enforces_secret(monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.delenv("TELEGRAM_WEBHOOK_SECRET", raising=False)
    client = _client()

    # Missing secret in cloud prod -> fail closed 503
    r_503 = client.post("/api/v1/telegram/webhook", json={"update_id": 1})
    assert r_503.status_code == 503

    # Wrong secret -> 403
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "tg-secret-p3")
    r_403 = client.post(
        "/api/v1/telegram/webhook",
        json={"update_id": 1},
        headers={"X-Telegram-Bot-Api-Secret-Token": "wrong"},
    )
    assert r_403.status_code == 403


def test_cors_blocks_untrusted_origin_and_disables_credentials(monkeypatch):
    client = _client()

    r_evil = client.options(
        "/api/v1/system/client-logs",
        headers={
            "Origin": "https://evil.example.com",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert "access-control-allow-origin" not in {k.lower() for k in r_evil.headers.keys()}

    r_trusted = client.options(
        "/api/v1/system/client-logs",
        headers={
            "Origin": "https://market-intelligence-lab-vert.vercel.app",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert r_trusted.headers.get("access-control-allow-origin") == "https://market-intelligence-lab-vert.vercel.app"
    assert r_trusted.headers.get("access-control-allow-credentials", "").lower() != "true"


def test_frontend_src_contains_no_public_secrets_or_direct_bypass():
    src_dir = ROOT / "frontend" / "src"
    forbidden = (
        "NEXT_PUBLIC_MIL_UI_ACCESS_TOKEN",
        "NEXT_PUBLIC_RENDER_BACKEND_URL",
        "mil_ui_access_token",
        "mil-quant-backend.onrender.com",
    )
    for path in src_dir.rglob("*"):
        if path.is_file() and path.suffix in {".ts", ".tsx", ".js", ".jsx"}:
            text = path.read_text(encoding="utf-8")
            for pat in forbidden:
                assert pat not in text, f"Forbidden secret/bypass pattern {pat!r} found in {path}"


def test_session_unlock_gate_does_not_persist_token_in_browser_storage():
    gate_path = ROOT / "frontend" / "src" / "components" / "SessionUnlockGate.tsx"
    text = gate_path.read_text(encoding="utf-8")
    assert 'type="password"' in text
    assert "/api/auth/session" in text
    assert "DELETE" in text
    for forbidden_storage in ("localStorage", "sessionStorage", "document.cookie"):
        assert forbidden_storage not in text


def test_bff_auth_session_lifecycle_cookies_and_logout():
    import os
    import socket
    import subprocess
    import time
    import httpx

    next_dir = ROOT / "frontend"
    if not (next_dir / ".next" / "BUILD_ID").exists():
        raise AssertionError("frontend/.next build must exist before running BFF session lifecycle test")

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]

    env = os.environ.copy()
    env["MIL_UI_ACCESS_TOKEN"] = "sentinel-ui-secret-p3"
    env["MIL_API_KEY"] = "sentinel-api-secret-p3"
    env["NODE_ENV"] = "production"

    proc = subprocess.Popen(
        ["./node_modules/.bin/next", "start", "-H", "127.0.0.1", "-p", str(port)],
        cwd=str(next_dir),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    base = f"http://127.0.0.1:{port}"
    try:
        # Wait up to 10s for Next.js server to listen
        ready = False
        for _ in range(50):
            try:
                r = httpx.get(f"{base}/api/auth/session", timeout=1.0)
                if r.status_code in (200, 401, 503):
                    ready = True
                    break
            except Exception:
                time.sleep(0.2)
        assert ready, "Next.js server failed to start in time"

        # 1. Unauthenticated GET -> 401
        r_unauth = httpx.get(f"{base}/api/auth/session", timeout=2.0)
        assert r_unauth.status_code == 401
        assert r_unauth.json()["authenticated"] is False

        # 2. Invalid token POST -> 401
        r_bad = httpx.post(f"{base}/api/auth/session", json={"token": "wrong"}, timeout=2.0)
        assert r_bad.status_code == 401

        # 3. Cross-origin POST -> 403
        r_csrf = httpx.post(
            f"{base}/api/auth/session",
            json={"token": "sentinel-ui-secret-p3"},
            headers={"Origin": "https://evil.example.com"},
            timeout=2.0,
        )
        assert r_csrf.status_code == 403

        # 4. Valid POST -> 200 + HttpOnly, SameSite=lax, Secure cookie
        with httpx.Client(base_url=base, timeout=2.0) as client:
            r_ok = client.post("/api/auth/session", json={"token": "sentinel-ui-secret-p3"})
            assert r_ok.status_code == 200
            assert r_ok.json()["authenticated"] is True
            set_cookie = r_ok.headers.get("set-cookie", "")
            assert "mil_access_token=sentinel-ui-secret-p3" in set_cookie
            assert "httponly" in set_cookie.lower()
            assert "samesite=lax" in set_cookie.lower()
            assert "secure" in set_cookie.lower()

            # 5. Authenticated GET using cookie (pass cookie header explicitly since client URL is http://)
            r_me = client.get(
                "/api/auth/session",
                headers={"Cookie": "mil_access_token=sentinel-ui-secret-p3"},
            )
            assert r_me.status_code == 200
            assert r_me.json()["authenticated"] is True

            # 6. Logout DELETE -> 200 and clears cookie
            r_del = client.delete("/api/auth/session")
            assert r_del.status_code == 200
            assert r_del.json()["authenticated"] is False
            del_cookie = r_del.headers.get("set-cookie", "").lower()
            assert "mil_access_token=" in del_cookie
            assert ("max-age=0" in del_cookie) or ("expires=thu, 01 jan 1970" in del_cookie)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
