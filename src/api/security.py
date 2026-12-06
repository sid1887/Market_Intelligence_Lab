"""
Market Intelligence Lab — Shared API Security & Authentication Dependencies.
Provides constant-time verification for admin/worker sync routes and UI session routes.
Fails closed in cloud production (RENDER=true or CLOUD_LIGHTWEIGHT_MODE=true).
"""

from __future__ import annotations

import hmac
import logging
import os
from typing import Optional

from fastapi import Header, HTTPException, Request

logger = logging.getLogger("MIL.Security")


def is_cloud_production() -> bool:
    """Returns True when running in a hosted/cloud container environment."""
    return (
        os.getenv("RENDER", "").strip().lower() in ("true", "1")
        or os.getenv("CLOUD_LIGHTWEIGHT_MODE", "").strip().lower() in ("true", "1")
        or os.getenv("ENV", "").strip().lower() in ("prod", "production")
        or os.getenv("ENVIRONMENT", "").strip().lower() in ("prod", "production")
    )


def _configured_admin_keys() -> list[str]:
    return [
        val
        for val in (
            os.getenv("MIL_API_KEY", "").strip(),
            os.getenv("MIL_INTERNAL_SYNC_SECRET", "").strip(),
            os.getenv("INTERNAL_SYNC_TOKEN", "").strip(),
        )
        if val
    ]


def verify_admin_or_sync_auth(
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
    x_internal_token: Optional[str] = Header(default=None, alias="X-Internal-Token"),
    x_internal_sync_secret: Optional[str] = Header(default=None, alias="X-Internal-Sync-Secret"),
    authorization: Optional[str] = Header(default=None),
) -> str:
    """
    Fail-closed authentication guard for privileged/compute endpoints:
    /ml/train*, /system/universe/expand, /system/ingest, /copilot/distill,
    /system/logs, /telegram/register-webhook, and internal/portfolio mutations.
    """
    expected = _configured_admin_keys()
    if not expected:
        if is_cloud_production():
            logger.error("[AUTH] Cloud production rejected call: no MIL_API_KEY / internal sync secret configured.")
            raise HTTPException(
                status_code=503,
                detail="Server security keys are not configured for production mode.",
            )
        return "local_dev_bypass"

    bearer = None
    if authorization and authorization.lower().startswith("bearer "):
        bearer = authorization[7:].strip()

    presented = [
        tok.strip()
        for tok in (x_api_key, x_internal_token, x_internal_sync_secret, bearer)
        if tok and tok.strip()
    ]
    for cand in presented:
        for exp in expected:
            if hmac.compare_digest(cand.encode("utf-8"), exp.encode("utf-8")):
                return "authorized"

    raise HTTPException(status_code=401, detail="Invalid or missing API credentials.")


def verify_ui_session_or_api_key(
    request: Request,
    x_mil_access_token: Optional[str] = Header(default=None, alias="x-mil-access-token"),
    x_api_key: Optional[str] = Header(default=None, alias="X-API-Key"),
    x_internal_token: Optional[str] = Header(default=None, alias="X-Internal-Token"),
    x_internal_sync_secret: Optional[str] = Header(default=None, alias="X-Internal-Sync-Secret"),
    authorization: Optional[str] = Header(default=None),
) -> str:
    """
    Two-tier authentication guard for user-triggered state/cost endpoints
    (/watchlist, /copilot/*, /api/v1/jobs, /push/subscribe, /push/test, /backtest/*):
      1. Valid MIL_UI_ACCESS_TOKEN (via x-mil-access-token header)
      2. Valid server/BFF API key (MIL_API_KEY / internal secret)
      3. Non-cloud local loopback bypass ONLY when neither UI token nor admin keys are configured.
    """
    ui_token = os.getenv("MIL_UI_ACCESS_TOKEN", "").strip()
    if ui_token and x_mil_access_token and hmac.compare_digest(
        x_mil_access_token.strip().encode("utf-8"),
        ui_token.encode("utf-8"),
    ):
        return "ui_session"

    expected_admin = _configured_admin_keys()
    if expected_admin or is_cloud_production():
        return verify_admin_or_sync_auth(
            x_api_key=x_api_key,
            x_internal_token=x_internal_token,
            x_internal_sync_secret=x_internal_sync_secret,
            authorization=authorization,
        )

    client_ip = request.client.host if (request and request.client) else "unknown"
    if client_ip in ("127.0.0.1", "localhost", "::1", "testclient"):
        return "local_dev_bypass"

    raise HTTPException(status_code=401, detail="Invalid or missing UI session or API credentials.")
