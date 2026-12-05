"""
Market Intelligence Lab — Central Configuration Loader.

Enforces offline-first safeguards and fail-closed network policies.
"""
import json
import os
import logging
from typing import Any, Dict

logger = logging.getLogger("MIL.Config")

_DEFAULT_SETTINGS_PATH = os.path.abspath(
    os.path.join(os.path.dirname(os.path.dirname(__file__)), "config", "settings.json")
)

def get_settings(path: str = _DEFAULT_SETTINGS_PATH) -> Dict[str, Any]:
    """Loads settings.json; fails closed to offline mode if file is missing or corrupted."""
    if os.path.exists(path):
        try:
            with open(path, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception as e:
            logger.warning(f"Error reading configuration at {path}: {e}. Failing closed to offline mode.")
    return {
        "offline_mode": True,
        "network_access_enabled": False,
        "database_path": "data/market_lab.db"
    }

def is_network_allowed(path: str = _DEFAULT_SETTINGS_PATH, allow_worker_env: bool = True) -> bool:
    """
    Enforces strict fail-closed network access policy:
      1. If MIL_OFFLINE_TEST_MODE=1 -> ALWAYS False (hermetic pytest guarantee).
      2. If allow_worker_env and MIL_ALLOW_LIVE_INGEST=1 -> True (explicit worker/CLI override).
      3. Otherwise fails closed if offline_mode=True or network_access_enabled!=True.
    """
    if os.getenv("MIL_OFFLINE_TEST_MODE", "").strip() == "1":
        return False
    if allow_worker_env and os.getenv("MIL_ALLOW_LIVE_INGEST", "").strip() == "1":
        return True
    cfg = get_settings(path)
    if cfg.get("offline_mode", True) is True:
        return False
    if cfg.get("network_access_enabled", False) is not True:
        return False
    return True
