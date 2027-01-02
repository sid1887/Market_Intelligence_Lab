"""
src/storage/durable_state.py
Zero-Cost Durable State Persistence Engine for Render Free / Cloud Workloads.
Phase 1 Deliverable — Eliminates ephemeral container data loss on Render.

Scope:
- Exports and restores strictly MUTABLE USER STATE (never multi-GB market OHLCV data).
- Compact gzip JSON snapshots of:
    portfolio_accounts, portfolio_positions, portfolio_orders, backtest_runs,
    real_closed_roundtrips, real_open_holdings, real_capital_ledger, real_dp_charges,
    real_tradebook_audit_log, user_watchlists, copilot_memory_episodes, model_registry.
- Encrypted master tradebook file (data/secure/master_tradebook.enc).
- Uses lightweight stdlib HMAC-SHA256 REST client (< 1 MB RAM overhead).
- Debounced asynchronous background uploader (flushing every 30 seconds after mutation).
- Graceful local fallback (no-op when AZURE_STORAGE_CONNECTION_STRING is unset).
"""

import os
import io
import re
import gzip
import json
import time
import hmac
import base64
import hashlib
import logging
import datetime
import threading
import urllib.request
import urllib.error
from typing import Dict, Any, Iterable, List, Optional, Set, Tuple
from pathlib import Path

import httpx

from src.storage.database import DatabaseManager

logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

logger = logging.getLogger("MIL.DurableState")

CONTAINER_NAME = "mil-durable-state"
STATE_BLOB_NAME = "latest_user_state.json.gz"
TRADEBOOK_ENC_BLOB_NAME = "master_tradebook.enc"
DOMAIN_DELTA_META_BLOB = "durable_domains/domain_delta_meta.json"
DOMAIN_WRITER_LOCK_BLOB = "durable_domains/.writer_lock.json"
DOMAIN_WRITER_LOCK_TTL_SECONDS = 90
VALID_DURABLE_DOMAINS = ("ohlcv", "quarterly", "factors", "reference")
MAX_OHLCV_DELTA_ROWS = 100_000
MAX_FACTORS_DELTA_ROWS = 60_000
AZURE_STORAGE_SCOPE = "https://storage.azure.com/.default"

MUTABLE_USER_TABLES: List[str] = [
    "portfolio_accounts",
    "portfolio_positions",
    "portfolio_orders",
    "rebalance_proposals",
    "backtest_runs",
    "backtest_equity_curve",
    "real_closed_roundtrips",
    "real_open_holdings",
    "real_capital_ledger",
    "real_dp_charges",
    "real_trade_executions",
    "real_tradebook_audit_log",
    "user_watchlists",
    "push_subscriptions",
    "copilot_memory_episodes",
    "copilot_distillation_corpus",
    "llm_usage_telemetry",
    "model_registry",
    "model_horizon_deployments",
    "ml_trial_ledger",
    "supervisor_state",
    "supervisor_jobs",
    "job_runs",
    "job_checkpoints",
    "backfill_sync_checkpoints",
    "data_domain_watermarks",
    "data_backfill_queue",
]

DEFAULT_TRADEBOOK_ENC_PATHS = [
    Path("data/secure/master_tradebook.enc"),
    Path("data/master_tradebook.enc"),
    Path("master_tradebook.enc")
]


class AzureBlobClient:
    """
    Lightweight Azure Blob Storage client using Python standard library HTTPS requests.
    Supports both SharedKey connection strings (AZURE_STORAGE_CONNECTION_STRING) and
    explicit Microsoft Entra ID Bearer authentication via azure-identity
    (AZURE_STORAGE_ACCOUNT_NAME + AZURE_STORAGE_AUTH_MODE=entra_cli|entra_default|entra).
    """

    def __init__(
        self,
        connection_string: Optional[str] = None,
        account_name: Optional[str] = None,
        auth_mode: Optional[str] = None,
        credential: Optional[Any] = None,
        endpoint_suffix: Optional[str] = None,
    ):
        self.connection_string = (
            connection_string
            if connection_string is not None
            else os.environ.get("AZURE_STORAGE_CONNECTION_STRING", "")
        )
        self.account_name: Optional[str] = None
        self.account_key: Optional[str] = None
        self.endpoint_suffix: str = (endpoint_suffix or "core.windows.net").strip()
        self.auth_mode: Optional[str] = None
        self._auth_kind: Optional[str] = None
        self._credential: Optional[Any] = credential
        self._cached_token: Optional[str] = None
        self._cached_token_expires_on: float = 0.0
        self._parse_connection_string()
        if not (self.account_name and self.account_key):
            self._configure_entra(account_name=account_name, auth_mode=auth_mode, credential=credential)

    def _parse_connection_string(self) -> None:
        if not self.connection_string:
            return
        m_name = re.search(r"AccountName=([^;]+)", self.connection_string)
        m_key = re.search(r"AccountKey=([^;]+)", self.connection_string)
        m_suffix = re.search(r"EndpointSuffix=([^;]+)", self.connection_string)
        if m_name and m_key:
            self.account_name = m_name.group(1).strip()
            self.account_key = m_key.group(1).strip()
            self._auth_kind = "shared_key"
            self.auth_mode = "shared_key"
            if m_suffix:
                self.endpoint_suffix = m_suffix.group(1).strip()

    def _configure_entra(
        self,
        account_name: Optional[str] = None,
        auth_mode: Optional[str] = None,
        credential: Optional[Any] = None,
    ) -> None:
        env_acct = (
            account_name
            if account_name is not None
            else (
                os.environ.get("AZURE_STORAGE_ACCOUNT_NAME", "")
                or os.environ.get("AZURE_STORAGE_ACCOUNT", "")
            )
        ).strip()
        raw_mode = (
            auth_mode
            if auth_mode is not None
            else os.environ.get("AZURE_STORAGE_AUTH_MODE", "")
        ).strip().lower()
        if credential is not None and env_acct:
            self.account_name = env_acct
            self._credential = credential
            self.auth_mode = raw_mode or "entra_custom"
            self._auth_kind = "entra"
            return
        if env_acct and raw_mode in ("entra", "entra_default", "entra_cli"):
            self.account_name = env_acct
            self.auth_mode = raw_mode
            self._auth_kind = "entra"

    @property
    def is_configured(self) -> bool:
        if self._auth_kind == "shared_key":
            return bool(self.account_name and self.account_key)
        if self._auth_kind == "entra":
            return bool(self.account_name and (self._credential is not None or self.auth_mode))
        return False

    def _resolve_entra_credential(self) -> Any:
        if self._credential is not None:
            return self._credential
        try:
            from azure.identity import AzureCliCredential, DefaultAzureCredential
        except ImportError as exc:
            raise RuntimeError(
                "azure-identity is required for Entra authentication (install azure-identity)."
            ) from exc

        if self.auth_mode == "entra_cli":
            self._credential = AzureCliCredential()
        else:
            is_hosted = bool(os.environ.get("RENDER") or os.environ.get("CI"))
            self._credential = DefaultAzureCredential(
                exclude_interactive_browser_credential=True,
                exclude_cli_credential=is_hosted,
            )
        return self._credential

    def _get_entra_bearer_token(self) -> str:
        now = time.time()
        if self._cached_token and (self._cached_token_expires_on - 60.0) > now:
            return f"Bearer {self._cached_token}"
        cred = self._resolve_entra_credential()
        token_obj = cred.get_token(AZURE_STORAGE_SCOPE)
        token_val = getattr(token_obj, "token", None)
        if not token_val:
            raise RuntimeError("Entra credential returned an empty access token.")
        self._cached_token = str(token_val)
        self._cached_token_expires_on = float(getattr(token_obj, "expires_on", now + 300.0) or (now + 300.0))
        return f"Bearer {self._cached_token}"

    def _build_authorization(self, verb: str, path: str, headers: Dict[str, str]) -> str:
        if self._auth_kind == "shared_key":
            return self._sign_request(verb, path, headers)
        if self._auth_kind == "entra":
            return self._get_entra_bearer_token()
        raise RuntimeError("AzureBlobClient is not configured.")

    def _sign_request(self, verb: str, path: str, headers: Dict[str, str]) -> str:
        """Computes Azure Storage SharedKey HMAC-SHA256 authorization signature."""
        canonical_headers = ""
        ms_headers = sorted([(k.lower(), v) for k, v in headers.items() if k.lower().startswith("x-ms-")])
        for k, v in ms_headers:
            canonical_headers += f"{k}:{v}\n"
        canonical_resource = f"/{self.account_name}{path}"
        content_length = headers.get("Content-Length", "")
        content_type = headers.get("Content-Type", "")
        if_match = headers.get("If-Match", "")
        if_none_match = headers.get("If-None-Match", "")
        string_to_sign = (
            f"{verb}\n\n\n{content_length}\n\n{content_type}\n\n\n"
            f"{if_match}\n{if_none_match}\n\n\n"
            f"{canonical_headers}{canonical_resource}"
        )
        decoded_key = base64.b64decode(self.account_key)
        sig = base64.b64encode(hmac.new(decoded_key, string_to_sign.encode("utf-8"), hashlib.sha256).digest()).decode("utf-8")
        return f"SharedKey {self.account_name}:{sig}"

    def upload_blob_conditional(
        self,
        container: str,
        blob_name: str,
        data: bytes,
        content_type: str = "application/octet-stream",
        *,
        if_match: Optional[str] = None,
        if_none_match: Optional[str] = None,
    ) -> Tuple[bool, Optional[str], Optional[int]]:
        """Conditional PUT BlockBlob returning (ok, etag, http_status)."""
        if not self.is_configured:
            return False, None, None
        path = f"/{container}/{blob_name}"
        url = f"https://{self.account_name}.blob.{self.endpoint_suffix}{path}"
        now_str = datetime.datetime.now(datetime.timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
        headers = {
            "x-ms-date": now_str,
            "x-ms-version": "2020-10-02",
            "x-ms-blob-type": "BlockBlob",
            "Content-Type": content_type,
            "Content-Length": str(len(data)),
        }
        if if_match:
            headers["If-Match"] = if_match
        if if_none_match:
            headers["If-None-Match"] = if_none_match
        try:
            headers["Authorization"] = self._build_authorization("PUT", path, headers)
            req = urllib.request.Request(url, data=data, headers=headers, method="PUT")
            with urllib.request.urlopen(req, timeout=20) as resp:
                etag = resp.headers.get("ETag") if hasattr(resp, "headers") and resp.headers else None
                return resp.status in (200, 201), etag, int(resp.status)
        except urllib.error.HTTPError as he:
            if he.code not in (409, 412):
                logger.warning(f"[DURABLE-STATE-UPLOAD-FAIL] HTTP {he.code} uploading {blob_name} to {container}: {he.reason}")
            return False, None, int(he.code)
        except Exception as e:
            logger.warning(f"[DURABLE-STATE-UPLOAD-FAIL] Failed to upload {blob_name} to {container}: {type(e).__name__}")
            return False, None, None

    def upload_blob(self, container: str, blob_name: str, data: bytes, content_type: str = "application/octet-stream") -> bool:
        """Uploads binary data to Azure Blob Storage as a BlockBlob."""
        ok, _, _ = self.upload_blob_conditional(container, blob_name, data, content_type)
        return ok

    def download_blob_with_etag(self, container: str, blob_name: str) -> Tuple[Optional[bytes], Optional[str], Optional[int]]:
        """Downloads binary data along with its ETag and HTTP status."""
        if not self.is_configured:
            return None, None, None
        path = f"/{container}/{blob_name}"
        url = f"https://{self.account_name}.blob.{self.endpoint_suffix}{path}"
        now_str = datetime.datetime.now(datetime.timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
        headers = {
            "x-ms-date": now_str,
            "x-ms-version": "2020-10-02",
        }
        try:
            headers["Authorization"] = self._build_authorization("GET", path, headers)
            req = urllib.request.Request(url, headers=headers, method="GET")
            with urllib.request.urlopen(req, timeout=20) as resp:
                if resp.status == 200:
                    etag = resp.headers.get("ETag") if hasattr(resp, "headers") and resp.headers else None
                    return resp.read(), etag, 200
                return None, None, int(resp.status)
        except urllib.error.HTTPError as he:
            if he.code == 404:
                logger.info(f"[DURABLE-STATE-404] Blob {blob_name} does not exist yet in {container}.")
            else:
                logger.warning(f"[DURABLE-STATE-DOWNLOAD-FAIL] HTTP {he.code} downloading {blob_name}: {he.reason}")
            return None, None, int(he.code)
        except Exception as e:
            logger.warning(f"[DURABLE-STATE-DOWNLOAD-FAIL] Exception downloading {blob_name}: {type(e).__name__}")
            return None, None, None

    def download_blob(self, container: str, blob_name: str) -> Optional[bytes]:
        """Downloads binary data from Azure Blob Storage."""
        body, _, _ = self.download_blob_with_etag(container, blob_name)
        return body

    def delete_blob_conditional(self, container: str, blob_name: str, *, if_match: Optional[str] = None) -> bool:
        """Deletes a blob optionally guarded by If-Match ETag."""
        if not self.is_configured:
            return False
        path = f"/{container}/{blob_name}"
        url = f"https://{self.account_name}.blob.{self.endpoint_suffix}{path}"
        now_str = datetime.datetime.now(datetime.timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
        headers = {
            "x-ms-date": now_str,
            "x-ms-version": "2020-10-02",
        }
        if if_match:
            headers["If-Match"] = if_match
        try:
            headers["Authorization"] = self._build_authorization("DELETE", path, headers)
            req = urllib.request.Request(url, headers=headers, method="DELETE")
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.status in (200, 202, 204)
        except urllib.error.HTTPError as he:
            if he.code in (404, 412):
                return False
            logger.warning(f"[DURABLE-STATE-DELETE-FAIL] HTTP {he.code} deleting {blob_name}: {he.reason}")
            return False
        except Exception as e:
            logger.warning(f"[DURABLE-STATE-DELETE-FAIL] Exception deleting {blob_name}: {type(e).__name__}")
            return False


class GitHubRepoStateClient:
    """
    Cardless, zero-cost durable state client using GitHub's REST Contents API
    against a private repository (e.g., sid1887/mil-user-state) via httpx.
    """

    def __init__(
        self,
        token: Optional[str] = None,
        repo: Optional[str] = None,
        state_path: Optional[str] = None,
    ):
        env_token = os.environ.get("MIL_STATE_GITHUB_TOKEN", "").strip() or os.environ.get("GITHUB_STATE_TOKEN", "").strip()
        env_repo = os.environ.get("MIL_STATE_GITHUB_REPO", "").strip() or os.environ.get("GITHUB_STATE_REPO", "").strip()
        env_path = (
            os.environ.get("MIL_STATE_GITHUB_PATH", "").strip()
            or os.environ.get("GITHUB_STATE_PATH", "").strip()
            or "state/user_state_bundle.json.gz"
        )
        self.token = (token if token is not None else env_token).strip()
        self.repo = (repo if repo is not None else env_repo).strip().strip("/")
        self.state_path = (
            state_path if state_path is not None else env_path
        ).strip().lstrip("/")
        self.tradebook_path = "state/master_tradebook.enc"
        self.api_base = "https://api.github.com"

    @property
    def is_configured(self) -> bool:
        return bool(self.token and self.repo)

    def _headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self.token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }

    def _get_file_meta(self, path: str) -> Optional[Dict[str, Any]]:
        if not self.is_configured:
            return None
        url = f"{self.api_base}/repos/{self.repo}/contents/{path.lstrip('/')}"
        with httpx.Client(timeout=20.0) as client:
            resp = client.get(url, headers=self._headers())
            if resp.status_code == 404:
                return None
            resp.raise_for_status()
            return resp.json()

    def download_file(self, path: Optional[str] = None) -> Optional[bytes]:
        """Downloads and base64-decodes a file from the private GitHub state repo."""
        if not self.is_configured:
            return None
        target = (path or self.state_path).lstrip("/")
        meta = self._get_file_meta(target)
        if not meta:
            return None

        content_b64 = meta.get("content")
        if content_b64:
            return base64.b64decode(content_b64)

        download_url = meta.get("download_url")
        if download_url:
            with httpx.Client(timeout=30.0) as client:
                dl_resp = client.get(download_url, headers=self._headers())
                dl_resp.raise_for_status()
                return dl_resp.content
        return None

    def upload_file(
        self,
        data: bytes,
        path: Optional[str] = None,
        commit_message: str = "chore(state): sync MIL durable user state",
    ) -> bool:
        """Uploads (creates or updates with SHA) a file to the private GitHub state repo."""
        if not self.is_configured:
            return False
        target = (path or self.state_path).lstrip("/")
        url = f"{self.api_base}/repos/{self.repo}/contents/{target}"

        sha: Optional[str] = None
        try:
            meta = self._get_file_meta(target)
            if meta:
                sha = meta.get("sha")
        except Exception as meta_err:
            logger.warning(f"[DURABLE-STATE-GH] Metadata check failed for {target}: {meta_err}")

        payload: Dict[str, Any] = {
            "message": commit_message,
            "content": base64.b64encode(data).decode("ascii"),
        }
        if sha:
            payload["sha"] = sha

        with httpx.Client(timeout=30.0) as client:
            resp = client.put(url, headers=self._headers(), json=payload)
            resp.raise_for_status()
            return resp.status_code in (200, 201)


class DurableStateManager:
    """
    Manages debounced asynchronous state backups and startup hydration
    for all mutable user state and encrypted tradebook files.
    """

    _instance: Optional["DurableStateManager"] = None
    _lock = threading.Lock()

    def __init__(
        self,
        db: Optional[DatabaseManager] = None,
        client: Optional[AzureBlobClient] = None,
        github_client: Optional[GitHubRepoStateClient] = None,
    ):
        self.db = db or DatabaseManager()
        self.client = client or AzureBlobClient()
        self.github_client = github_client or GitHubRepoStateClient()
        self.debounce_seconds: float = 30.0
        self.max_wait_seconds: float = 120.0
        self._is_dirty: bool = False
        self._dirty_domains: Set[str] = set()
        self._last_dirty_time: float = 0.0
        self._last_flush_time: float = time.time()
        self._last_domain_flush_at: Optional[str] = None
        self._last_domain_meta: Dict[str, Any] = {}
        self._daemon_started: bool = False
        self._daemon_thread: Optional[threading.Thread] = None
        self._last_sync_status: str = self._compute_initial_status()

    def _compute_initial_status(self) -> str:
        az = self.client.is_configured
        gh = self.github_client.is_configured
        if az and gh:
            return "IN_SYNC_DUAL"
        if az:
            return "IN_SYNC_AZURE"
        if gh:
            return "IN_SYNC_GITHUB_FALLBACK"
        return "LOCAL_ONLY"

    @property
    def has_any_backend(self) -> bool:
        return self.client.is_configured or self.github_client.is_configured

    def get_active_backends(self) -> List[str]:
        backends: List[str] = []
        if self.client.is_configured:
            backends.append("azure_blob")
        if self.github_client.is_configured:
            backends.append("github_repo")
        return backends

    def get_status_summary(self) -> Dict[str, Any]:
        if (self._is_dirty or self._dirty_domains) and self.has_any_backend:
            status = "DIRTY_SYNC_PENDING"
        else:
            status = self._last_sync_status
        return {
            "durable_state_status": status,
            "durable_backends_active": self.get_active_backends(),
            "dirty_domains": sorted(self._dirty_domains),
            "last_domain_flush_at": self._last_domain_flush_at,
        }

    def get_durability_summary(self) -> Dict[str, Any]:
        """Returns operational domain persistence truth for coverage/health inspectors."""
        summary = self.get_status_summary()
        summary["azure_blob_configured"] = bool(self.client.is_configured)
        summary["github_failover_configured"] = bool(self.github_client.is_configured)
        summary["survives_redeploy"] = bool(self.client.is_configured)
        summary["domain_meta"] = dict(self._last_domain_meta)
        return summary

    @classmethod
    def get_instance(cls, db: Optional[DatabaseManager] = None) -> "DurableStateManager":
        with cls._lock:
            if cls._instance is None:
                cls._instance = cls(db=db)
            return cls._instance

    def mark_state_dirty(self) -> None:
        """Flags that mutable state has changed; initiates debounced background sync timer."""
        self._is_dirty = True
        self._last_dirty_time = time.time()
        self._ensure_daemon()

    def mark_domain_dirty(self, domains: Optional[Iterable[str]] = None) -> None:
        """Flags one or more operational data domains as dirty for durable Azure delta sync."""
        targets = [d for d in (domains or VALID_DURABLE_DOMAINS) if d in VALID_DURABLE_DOMAINS]
        if not targets:
            return
        with self._lock:
            self._dirty_domains.update(targets)
            self._is_dirty = True
            self._last_dirty_time = time.time()
        self._ensure_daemon()

    def _ensure_daemon(self) -> None:
        if self._daemon_started and self._daemon_thread and self._daemon_thread.is_alive():
            return
        if not self.has_any_backend:
            return  # No-op in local dev / unconfigured environments
        with self._lock:
            if not self._daemon_started or not (self._daemon_thread and self._daemon_thread.is_alive()):
                self._daemon_started = True
                self._daemon_thread = threading.Thread(target=self._debounce_worker, daemon=True, name="DurableStateUploader")
                self._daemon_thread.start()

    def _debounce_worker(self) -> None:
        """Background daemon polling debounced state & domain delta writes."""
        while True:
            time.sleep(5.0)
            if not self._is_dirty and not self._dirty_domains:
                continue
            now = time.time()
            time_since_dirty = now - self._last_dirty_time
            time_since_flush = now - self._last_flush_time
            if (time_since_dirty >= self.debounce_seconds) or (time_since_flush >= self.max_wait_seconds):
                if self._is_dirty:
                    self.flush_sync()
                if self._dirty_domains:
                    self.flush_domain_deltas()

    def export_mutable_state(self) -> bytes:
        """
        Exports all MUTABLE_USER_TABLES from SQLite into a compact gzip JSON stream.
        Strictly excludes multi-GB market tables (ohlcv_daily, index_daily).
        """
        state_dict: Dict[str, Any] = {
            "version": "1.0",
            "exported_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "tables": {}
        }

        with self.db.get_connection() as conn:
            cur = conn.cursor()
            for tbl in MUTABLE_USER_TABLES:
                # Check table existence
                exists = cur.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (tbl,)
                ).fetchone()
                if not exists:
                    continue
                rows = cur.execute(f"SELECT * FROM {tbl}").fetchall()
                cols = [desc[0] for desc in cur.description] if cur.description else []
                state_dict["tables"][tbl] = {
                    "columns": cols,
                    "rows": [list(r) for r in rows]
                }

        json_bytes = json.dumps(state_dict, separators=(",", ":")).encode("utf-8")
        out_buf = io.BytesIO()
        with gzip.GzipFile(fileobj=out_buf, mode="wb", compresslevel=6) as gz:
            gz.write(json_bytes)
        return out_buf.getvalue()

    def restore_mutable_state(self, gz_data: bytes) -> Dict[str, int]:
        """
        Restores mutable tables from a gzip JSON stream into SQLite WAL using INSERT OR REPLACE.
        """
        if not gz_data:
            return {}

        with gzip.GzipFile(fileobj=io.BytesIO(gz_data), mode="rb") as gz:
            json_bytes = gz.read()
        payload = json.loads(json_bytes.decode("utf-8"))
        tables = payload.get("tables", {})
        restored_counts: Dict[str, int] = {}

        with self.db.get_connection() as conn:
            cur = conn.cursor()
            for tbl, data in tables.items():
                if tbl not in MUTABLE_USER_TABLES:
                    continue
                exists = cur.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (tbl,)
                ).fetchone()
                if not exists:
                    continue
                cols = data.get("columns", [])
                rows = data.get("rows", [])
                if not cols or not rows:
                    restored_counts[tbl] = 0
                    continue
                col_names = ", ".join([f'"{c}"' for c in cols])
                placeholders = ", ".join(["?"] * len(cols))
                query = f"INSERT OR REPLACE INTO {tbl} ({col_names}) VALUES ({placeholders})"
                cur.executemany(query, rows)
                restored_counts[tbl] = len(rows)
            conn.commit()

        logger.info(f"[DURABLE-STATE-RESTORE] Restored {sum(restored_counts.values())} rows across {len(restored_counts)} tables.")
        return restored_counts

    def export_tradebook_enc(self) -> Optional[bytes]:
        """Reads master_tradebook.enc if it exists on disk."""
        for p in DEFAULT_TRADEBOOK_ENC_PATHS:
            if p.exists() and p.is_file():
                try:
                    return p.read_bytes()
                except Exception as e:
                    logger.warning(f"[DURABLE-STATE] Could not read {p}: {e}")
        return None

    def restore_tradebook_enc(self, data: bytes) -> bool:
        """Writes master_tradebook.enc to disk."""
        if not data:
            return False
        for p in DEFAULT_TRADEBOOK_ENC_PATHS:
            try:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_bytes(data)
                logger.info(f"[DURABLE-STATE] Restored encrypted tradebook to {p} ({len(data)} bytes).")
                return True
            except Exception as e:
                logger.warning(f"[DURABLE-STATE] Failed writing to {p}: {e}")
        return False

    def flush_sync(self) -> bool:
        """
        Executes an immediate synchronous snapshot export and dual-cloud upload
        (Azure Blob primary + Private GitHub Repo secondary/failover).
        """
        if not self.has_any_backend:
            self._is_dirty = False
            self._last_sync_status = "LOCAL_ONLY"
            return False

        try:
            gz_bytes = self.export_mutable_state()
            enc_data = self.export_tradebook_enc()
        except Exception as exp_err:
            logger.error(f"[DURABLE-STATE-SYNC-ERROR] Snapshot export failed: {exp_err}")
            return False

        azure_ok = False
        if self.client.is_configured:
            try:
                s_ok = self.client.upload_blob(CONTAINER_NAME, STATE_BLOB_NAME, gz_bytes, "application/gzip")
                e_ok = True
                if enc_data:
                    e_ok = self.client.upload_blob(CONTAINER_NAME, TRADEBOOK_ENC_BLOB_NAME, enc_data, "application/octet-stream")
                azure_ok = bool(s_ok and e_ok)
            except Exception as az_err:
                logger.warning(f"[DURABLE-STATE-AZURE-FAIL] Azure upload failed (failing over if GitHub configured): {az_err}")
                azure_ok = False

        github_ok = False
        if self.github_client.is_configured:
            try:
                gh_s_ok = self.github_client.upload_file(
                    gz_bytes,
                    path=self.github_client.state_path,
                    commit_message="chore(state): sync user_state_bundle.json.gz",
                )
                gh_e_ok = True
                if enc_data:
                    gh_e_ok = self.github_client.upload_file(
                        enc_data,
                        path=self.github_client.tradebook_path,
                        commit_message="chore(state): sync master_tradebook.enc",
                    )
                github_ok = bool(gh_s_ok and gh_e_ok)
            except Exception as gh_err:
                logger.warning(f"[DURABLE-STATE-GH-FAIL] GitHub state upload failed: {gh_err}")
                github_ok = False

        if azure_ok and github_ok:
            self._last_sync_status = "IN_SYNC_DUAL"
        elif azure_ok:
            self._last_sync_status = "IN_SYNC_AZURE"
        elif github_ok:
            self._last_sync_status = "IN_SYNC_GITHUB_FALLBACK"
        else:
            return False

        self._is_dirty = False
        self._last_flush_time = time.time()
        logger.info(
            f"[DURABLE-STATE-SYNC-SUCCESS] Flushed user state ({len(gz_bytes)} bytes) -> status={self._last_sync_status}"
        )
        return True

    def sync_user_state(self) -> bool:
        """Alias for flush_sync() supporting dual-cloud sync."""
        return self.flush_sync()

    @staticmethod
    def _extract_bundle_exported_at(gz_data: Optional[bytes]) -> Optional[datetime.datetime]:
        if not gz_data:
            return None
        try:
            payload = json.loads(gzip.decompress(gz_data).decode("utf-8"))
            ts = payload.get("exported_at")
            if ts:
                dt = datetime.datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
                return dt if dt.tzinfo else dt.replace(tzinfo=datetime.timezone.utc)
        except Exception:
            pass
        return None

    def restore_on_startup(self) -> Dict[str, Any]:
        """
        Attempts restore from Azure Blob and Private GitHub Repo, comparing bundle
        exported_at timestamps when both are available so stale primary backups do
        not shadow fresher failover state.
        """
        if not self.has_any_backend:
            self._last_sync_status = "LOCAL_ONLY"
            logger.info("[DURABLE-STATE-BOOT] No cloud state backend configured. Using local SQLite state.")
            return {"status": "LOCAL_ONLY", "tables": {}, "tradebook_restored": False}

        results: Dict[str, Any] = {"status": "LOCAL_ONLY", "tables": {}, "tradebook_restored": False, "provider": None}
        az_gz: Optional[bytes] = None
        az_enc: Optional[bytes] = None
        gh_gz: Optional[bytes] = None
        gh_enc: Optional[bytes] = None

        # 1. Fetch from Primary: Azure Blob Storage
        if self.client.is_configured:
            try:
                logger.info("[DURABLE-STATE-BOOT] Checking for durable state in Azure Blob Storage...")
                az_gz = self.client.download_blob(CONTAINER_NAME, STATE_BLOB_NAME)
                az_enc = self.client.download_blob(CONTAINER_NAME, TRADEBOOK_ENC_BLOB_NAME)
            except Exception as az_err:
                logger.warning(f"[DURABLE-STATE-BOOT] Azure restore failed ({az_err}); checking GitHub failover...")

        # 2. Fetch from Secondary / Cardless Failover: Private GitHub Repo
        if self.github_client.is_configured:
            try:
                logger.info("[DURABLE-STATE-BOOT] Checking for durable state in Private GitHub Repo...")
                gh_gz = self.github_client.download_file(self.github_client.state_path)
                gh_enc = self.github_client.download_file(self.github_client.tradebook_path)
            except Exception as gh_err:
                logger.warning(f"[DURABLE-STATE-BOOT] GitHub failover restore error: {gh_err}")

        az_ts = self._extract_bundle_exported_at(az_gz)
        gh_ts = self._extract_bundle_exported_at(gh_gz)
        use_github = False
        if gh_gz is not None or gh_enc is not None:
            if az_gz is None and az_enc is None:
                use_github = True
            elif gh_ts is not None and (az_ts is None or gh_ts > az_ts):
                logger.info(
                    f"[DURABLE-STATE-BOOT] GitHub backup ({gh_ts.isoformat()}) is newer than Azure ({az_ts}); selecting GitHub."
                )
                use_github = True

        chosen_gz = gh_gz if use_github else az_gz
        chosen_enc = gh_enc if use_github else az_enc
        if chosen_gz is not None:
            results["tables"] = self.restore_mutable_state(chosen_gz)
        if chosen_enc is not None:
            results["tradebook_restored"] = self.restore_tradebook_enc(chosen_enc)

        if chosen_gz is not None or chosen_enc is not None:
            if use_github:
                self._last_sync_status = "IN_SYNC_GITHUB_FALLBACK"
                results["status"] = "IN_SYNC_GITHUB_FALLBACK"
                results["provider"] = "github_repo"
            else:
                self._last_sync_status = "IN_SYNC_DUAL" if self.github_client.is_configured else "IN_SYNC_AZURE"
                results["status"] = self._last_sync_status
                results["provider"] = "azure_blob"
            return results

        return results

    def restore_user_state(self) -> Dict[str, Any]:
        """Alias for restore_on_startup() supporting dual-cloud failover."""
        return self.restore_on_startup()

    def _export_table_rows(
        self,
        conn,
        table_name: str,
        select_cols: List[str],
        where_sql: str = "1=1",
        params: tuple = (),
        order_sql: str = "",
        limit: Optional[int] = None,
    ) -> Dict[str, Any]:
        exists = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table_name,)
        ).fetchone()
        if not exists:
            return {"columns": [], "rows": []}
        existing_cols = {
            r[1] for r in conn.execute(f"PRAGMA table_info(\"{table_name}\")").fetchall()
        }
        cols = [c for c in select_cols if c in existing_cols]
        if not cols:
            return {"columns": [], "rows": []}
        col_sql = ", ".join(f'"{c}"' for c in cols)
        limit_sql = f" LIMIT {int(limit)}" if limit is not None else ""
        sql = f'SELECT {col_sql} FROM "{table_name}" WHERE {where_sql} {order_sql}{limit_sql}'
        rows = [list(r) for r in conn.execute(sql, params).fetchall()]
        return {"columns": cols, "rows": rows}

    def export_domain_delta(self, domain: str) -> bytes:
        """
        Exports a bounded, compact gzip JSON delta for a single operational domain
        ('ohlcv', 'quarterly', 'factors', 'reference') so Render runtime progress
        survives redeploys without shipping the full historical warehouse.
        """
        if domain not in VALID_DURABLE_DOMAINS:
            raise ValueError(f"Unknown durable domain: {domain!r}")

        payload: Dict[str, Any] = {
            "version": "1.0",
            "domain": domain,
            "exported_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "tables": {},
        }
        with self.db.get_connection() as conn:
            if domain == "ohlcv":
                wm_syms = [
                    str(r[0])
                    for r in conn.execute(
                        "SELECT symbol FROM data_domain_watermarks WHERE domain = 'ohlcv'"
                    ).fetchall()
                ] if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='data_domain_watermarks'").fetchone() else []
                recent_dates = [
                    str(r[0])
                    for r in conn.execute(
                        "SELECT DISTINCT trading_date FROM ohlcv_daily WHERE COALESCE(is_synthetic, 0) = 0 ORDER BY trading_date DESC LIMIT 15"
                    ).fetchall()
                ]
                min_recent = recent_dates[-1] if recent_dates else "9999-12-31"
                wm_ph = ",".join("?" for _ in wm_syms) if wm_syms else "'__NONE__'"
                where_sql = (
                    f"COALESCE(is_synthetic, 0) = 0 AND series = 'EQ' AND ("
                    f"COALESCE(provenance_class, '') = 'VENDOR_OBSERVED' "
                    f"OR trading_date >= ? "
                    f"OR symbol IN ({wm_ph}))"
                )
                params = (min_recent, *wm_syms) if wm_syms else (min_recent,)
                payload["tables"]["ohlcv_daily"] = self._export_table_rows(
                    conn,
                    "ohlcv_daily",
                    [
                        "symbol", "trading_date", "series", "open", "high", "low", "close",
                        "ltp", "prev_close", "volume", "turnover", "delivery_qty", "trades_count",
                        "source", "retrieval_timestamp", "data_status", "provenance_class",
                        "price_basis", "is_synthetic", "is_eligible_for_live_analytics",
                        "is_eligible_for_backtest", "is_eligible_for_training",
                    ],
                    where_sql=where_sql,
                    params=params,
                    order_sql="ORDER BY trading_date DESC, symbol ASC",
                    limit=MAX_OHLCV_DELTA_ROWS,
                )
            elif domain == "quarterly":
                payload["tables"]["financial_statements_quarterly"] = self._export_table_rows(
                    conn,
                    "financial_statements_quarterly",
                    [
                        "symbol", "period_end_date", "filing_date", "published_at_ist",
                        "reporting_basis", "source_url", "is_audited", "revenue", "ebitda",
                        "net_profit", "eps", "total_debt", "total_equity",
                        "cash_flow_from_ops", "created_at",
                    ],
                    where_sql="1=1",
                    order_sql="ORDER BY period_end_date DESC, symbol ASC",
                    limit=50_000,
                )
            elif domain == "factors":
                wm_syms = [
                    str(r[0])
                    for r in conn.execute(
                        "SELECT symbol FROM data_domain_watermarks WHERE domain = 'factors'"
                    ).fetchall()
                ] if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='data_domain_watermarks'").fetchone() else []
                recent_fdates = [
                    str(r[0])
                    for r in conn.execute(
                        "SELECT DISTINCT trading_date FROM quant_factors_daily WHERE COALESCE(is_orphaned, 0) = 0 ORDER BY trading_date DESC LIMIT 10"
                    ).fetchall()
                ]
                min_fdt = recent_fdates[-1] if recent_fdates else "9999-12-31"
                wm_ph = ",".join("?" for _ in wm_syms) if wm_syms else "'__NONE__'"
                where_sql = f"COALESCE(is_orphaned, 0) = 0 AND (trading_date >= ? OR symbol IN ({wm_ph}))"
                params = (min_fdt, *wm_syms) if wm_syms else (min_fdt,)
                payload["tables"]["quant_factors_daily"] = self._export_table_rows(
                    conn,
                    "quant_factors_daily",
                    [
                        "symbol", "trading_date", "close_cache", "adj_close_cache",
                        "ret_1d", "ret_5d", "ret_20d", "ret_60d", "ret_120d", "ret_252d",
                        "sma_20", "sma_50", "sma_100", "sma_200", "ema_9", "ema_21",
                        "vol_20d_annualized", "vol_60d_annualized", "volatility_annualized",
                        "rsi_14", "macd_line", "macd_signal", "macd_hist",
                        "bb_upper", "bb_lower", "bb_pct_b", "bb_bandwidth", "atr_14",
                        "momentum_1y", "beta_60d_nifty", "volume_ratio_20d", "volume_zscore_50d",
                        "distance_52w_high", "distance_52w_low", "sessions_available",
                        "burn_in_complete", "roe_pct", "opm_pct", "debt_to_equity", "ttm_pe",
                        "is_orphaned", "updated_at",
                    ],
                    where_sql=where_sql,
                    params=params,
                    order_sql="ORDER BY trading_date DESC, symbol ASC",
                    limit=MAX_FACTORS_DELTA_ROWS,
                )
            elif domain == "reference":
                payload["tables"]["securities_master"] = self._export_table_rows(
                    conn,
                    "securities_master",
                    [
                        "symbol", "company_name", "isin", "industry", "sector", "macro_sector",
                        "sebi_cap_tier", "adv_20d_cr", "instrument_type", "is_active",
                        "is_nifty50", "listing_date", "delisting_date", "updated_at",
                    ],
                    where_sql="is_active = 1",
                    order_sql="ORDER BY symbol ASC",
                    limit=5_000,
                )
                payload["tables"]["shareholding_patterns"] = self._export_table_rows(
                    conn,
                    "shareholding_patterns",
                    [
                        "symbol", "period_end_date", "eligible_from_date", "promoter_pct",
                        "fii_pct", "dii_pct", "promoter_pledge_pct", "source", "retrieval_timestamp",
                    ],
                    where_sql="1=1",
                    order_sql="ORDER BY period_end_date DESC, symbol ASC",
                    limit=25_000,
                )
                payload["tables"]["corporate_actions"] = self._export_table_rows(
                    conn,
                    "corporate_actions",
                    [
                        "id", "symbol", "action_type", "ex_date", "record_date",
                        "announcement_date", "effective_date", "purpose",
                        "adjustment_factor", "adjustment_ratio", "face_value",
                        "source", "retrieval_timestamp",
                    ],
                    where_sql="ex_date >= '2024-01-01'",
                    order_sql="ORDER BY ex_date DESC, symbol ASC",
                    limit=25_000,
                )
                idx_dates = [
                    str(r[0])
                    for r in conn.execute(
                        "SELECT DISTINCT trading_date FROM index_daily ORDER BY trading_date DESC LIMIT 120"
                    ).fetchall()
                ] if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='index_daily'").fetchone() else []
                min_idx_dt = idx_dates[-1] if idx_dates else "9999-12-31"
                payload["tables"]["index_daily"] = self._export_table_rows(
                    conn,
                    "index_daily",
                    [
                        "index_name", "trading_date", "index_type", "open", "high", "low", "close",
                        "volume", "pe_ratio", "pb_ratio", "div_yield", "source", "retrieval_timestamp",
                    ],
                    where_sql="trading_date >= ?",
                    params=(min_idx_dt,),
                    order_sql="ORDER BY trading_date DESC",
                    limit=15_000,
                )

            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='data_domain_watermarks'").fetchone():
                payload["tables"]["data_domain_watermarks"] = self._export_table_rows(
                    conn,
                    "data_domain_watermarks",
                    [
                        "symbol", "domain", "source", "provenance_class", "status",
                        "rows_count", "official_rows", "vendor_rows", "min_date", "max_date",
                        "last_attempt_at", "last_success_at", "next_retry_at",
                        "consecutive_failures", "last_error", "error_code", "updated_at",
                    ],
                    where_sql="domain = ?",
                    params=(domain,),
                    order_sql="ORDER BY symbol ASC",
                    limit=10_000,
                )
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='data_backfill_queue'").fetchone():
                payload["tables"]["data_backfill_queue"] = self._export_table_rows(
                    conn,
                    "data_backfill_queue",
                    [
                        "queue_id", "symbol", "domain", "priority", "status",
                        "attempt_count", "max_attempts", "next_retry_at",
                        "last_attempt_at", "last_error", "rows_written",
                        "source_attempted", "created_at", "updated_at",
                    ],
                    where_sql="domain = ?",
                    params=(domain,),
                    order_sql="ORDER BY priority ASC, symbol ASC",
                    limit=10_000,
                )

        raw_bytes = json.dumps(payload, separators=(",", ":"), default=str).encode("utf-8")
        out_buf = io.BytesIO()
        with gzip.GzipFile(fileobj=out_buf, mode="wb", compresslevel=6) as gz:
            gz.write(raw_bytes)
        return out_buf.getvalue()

    def _apply_domain_delta_payload(self, domain: str, gz_data: bytes) -> Dict[str, int]:
        """Merges a single decompressed domain delta payload idempotently into SQLite."""
        if not gz_data:
            return {}
        with gzip.GzipFile(fileobj=io.BytesIO(gz_data), mode="rb") as gz:
            payload = json.loads(gz.read().decode("utf-8"))
        tables = payload.get("tables") or {}
        applied: Dict[str, int] = {}

        with self.db.write_transaction() as conn:
            from src.storage.hydration import ensure_domain_pipeline_tables
            ensure_domain_pipeline_tables(conn)
            if domain == "ohlcv" and "ohlcv_daily" in tables:
                t_obj = tables["ohlcv_daily"]
                cols = t_obj.get("columns") or []
                rows = t_obj.get("rows") or []
                if cols and rows:
                    from src.data.price_policy import upsert_ohlcv_records
                    recs = [dict(zip(cols, r)) for r in rows]
                    for rec in recs:
                        rec["auto_adjust"] = str(rec.get("price_basis") or "") == "VENDOR_ADJUSTED"
                    applied["ohlcv_daily"] = upsert_ohlcv_records(
                        conn, recs, default_source="DURABLE_DOMAIN_DELTA", auto_adjust=False
                    )
            elif domain == "quarterly" and "financial_statements_quarterly" in tables:
                t_obj = tables["financial_statements_quarterly"]
                cols = t_obj.get("columns") or []
                rows = t_obj.get("rows") or []
                if cols and rows:
                    existing_cols = {
                        r[1] for r in conn.execute("PRAGMA table_info('financial_statements_quarterly')").fetchall()
                    }
                    use_indices = [i for i, c in enumerate(cols) if c in existing_cols]
                    use_cols = [cols[i] for i in use_indices]
                    if use_cols and "symbol" in use_cols and "period_end_date" in use_cols:
                        col_sql = ", ".join(f'"{c}"' for c in use_cols)
                        ph_sql = ", ".join(["?"] * len(use_cols))
                        update_cols = [c for c in use_cols if c not in ("symbol", "period_end_date")]
                        upd_parts = []
                        for c in update_cols:
                            if c == "source_url":
                                upd_parts.append(
                                    'source_url = CASE '
                                    'WHEN LOWER(COALESCE(financial_statements_quarterly.source_url, \'\')) LIKE \'http%\' '
                                    'AND NOT LOWER(COALESCE(excluded.source_url, \'\')) LIKE \'http%\' '
                                    'THEN financial_statements_quarterly.source_url '
                                    'ELSE COALESCE(excluded.source_url, financial_statements_quarterly.source_url) END'
                                )
                            elif c == "is_audited":
                                upd_parts.append(
                                    "is_audited = MAX(COALESCE(financial_statements_quarterly.is_audited, 0), COALESCE(excluded.is_audited, 0))"
                                )
                            else:
                                upd_parts.append(f'"{c}" = COALESCE(excluded."{c}", financial_statements_quarterly."{c}")')
                        upd_sql = ", ".join(upd_parts) if upd_parts else "created_at = financial_statements_quarterly.created_at"
                        filtered_rows = [[r[i] for i in use_indices] for r in rows]
                        before = conn.total_changes
                        conn.executemany(
                            f'INSERT INTO financial_statements_quarterly ({col_sql}) VALUES ({ph_sql}) '
                            f'ON CONFLICT(symbol, period_end_date) DO UPDATE SET {upd_sql}',
                            filtered_rows,
                        )
                        applied["financial_statements_quarterly"] = max(0, conn.total_changes - before)
            elif domain == "factors" and "quant_factors_daily" in tables:
                t_obj = tables["quant_factors_daily"]
                cols = t_obj.get("columns") or []
                rows = t_obj.get("rows") or []
                if cols and rows:
                    existing_cols = {
                        r[1] for r in conn.execute("PRAGMA table_info('quant_factors_daily')").fetchall()
                    }
                    use_indices = [i for i, c in enumerate(cols) if c in existing_cols]
                    use_cols = [cols[i] for i in use_indices]
                    if use_cols and "symbol" in use_cols and "trading_date" in use_cols:
                        col_sql = ", ".join(f'"{c}"' for c in use_cols)
                        ph_sql = ", ".join(["?"] * len(use_cols))
                        update_cols = [c for c in use_cols if c not in ("symbol", "trading_date")]
                        upd_sql = ", ".join(
                            f'"{c}" = COALESCE(excluded."{c}", quant_factors_daily."{c}")'
                            for c in update_cols
                        )
                        filtered_rows = [[r[i] for i in use_indices] for r in rows]
                        before = conn.total_changes
                        conn.executemany(
                            f'INSERT INTO quant_factors_daily ({col_sql}) VALUES ({ph_sql}) '
                            f'ON CONFLICT(symbol, trading_date) DO UPDATE SET {upd_sql}',
                            filtered_rows,
                        )
                        applied["quant_factors_daily"] = max(0, conn.total_changes - before)
            elif domain == "reference":
                for tbl in ("securities_master", "shareholding_patterns", "corporate_actions", "index_daily"):
                    t_obj = tables.get(tbl)
                    if not t_obj:
                        continue
                    cols = t_obj.get("columns") or []
                    rows = t_obj.get("rows") or []
                    if not cols or not rows:
                        continue
                    existing_cols = {
                        r[1] for r in conn.execute(f'PRAGMA table_info("{tbl}")').fetchall()
                    }
                    use_indices = [i for i, c in enumerate(cols) if c in existing_cols]
                    use_cols = [cols[i] for i in use_indices]
                    if not use_cols:
                        continue
                    col_sql = ", ".join(f'"{c}"' for c in use_cols)
                    ph_sql = ", ".join(["?"] * len(use_cols))
                    filtered_rows = [[r[i] for i in use_indices] for r in rows]
                    before = conn.total_changes
                    conn.executemany(
                        f'INSERT OR IGNORE INTO "{tbl}" ({col_sql}) VALUES ({ph_sql})',
                        filtered_rows,
                    )
                    applied[tbl] = max(0, conn.total_changes - before)

            # Restore domain-scoped watermarks and queue telemetry so status/retry state survives independently
            for meta_tbl in ("data_domain_watermarks", "data_backfill_queue"):
                t_obj = tables.get(meta_tbl)
                if not t_obj:
                    continue
                cols = t_obj.get("columns") or []
                rows = t_obj.get("rows") or []
                if not cols or not rows:
                    continue
                existing_cols = {
                    r[1] for r in conn.execute(f'PRAGMA table_info("{meta_tbl}")').fetchall()
                }
                use_indices = [i for i, c in enumerate(cols) if c in existing_cols]
                use_cols = [cols[i] for i in use_indices]
                if "symbol" not in use_cols or "domain" not in use_cols:
                    continue
                col_sql = ", ".join(f'"{c}"' for c in use_cols)
                ph_sql = ", ".join(["?"] * len(use_cols))
                conflict_cols = "(symbol, domain)"
                upd_cols = [c for c in use_cols if c not in ("queue_id", "symbol", "domain")]
                upd_sql = ", ".join(
                    f'"{c}" = excluded."{c}"'
                    for c in upd_cols
                )
                filtered_rows = [[r[i] for i in use_indices] for r in rows]
                before = conn.total_changes
                conn.executemany(
                    f'INSERT INTO "{meta_tbl}" ({col_sql}) VALUES ({ph_sql}) '
                    f'ON CONFLICT{conflict_cols} DO UPDATE SET {upd_sql}',
                    filtered_rows,
                )
                applied[meta_tbl] = max(0, conn.total_changes - before)
        return applied

    def acquire_domain_writer_lock(
        self,
        *,
        holder: Optional[str] = None,
        ttl_seconds: int = DOMAIN_WRITER_LOCK_TTL_SECONDS,
        max_attempts: int = 3,
        retry_sleep_s: float = 0.2,
    ) -> Tuple[bool, Optional[str]]:
        """
        Acquires an optimistic distributed writer lock (If-None-Match: * / expired-TTL If-Match)
        when the Azure client supports conditional blob operations. Returns (acquired, lock_etag).
        """
        if not self.client.is_configured:
            return False, None
        if not (hasattr(self.client, "upload_blob_conditional") and hasattr(self.client, "download_blob_with_etag")):
            return True, None

        writer_id = holder or f"pid-{os.getpid()}"
        for attempt in range(max(1, int(max_attempts))):
            now_dt = datetime.datetime.now(datetime.timezone.utc)
            exp_dt = now_dt + datetime.timedelta(seconds=max(10, int(ttl_seconds)))
            lock_payload = json.dumps(
                {
                    "holder": writer_id,
                    "acquired_at": now_dt.isoformat(),
                    "expires_at": exp_dt.isoformat(),
                },
                separators=(",", ":"),
            ).encode("utf-8")

            ok, etag, status_code = self.client.upload_blob_conditional(
                CONTAINER_NAME,
                DOMAIN_WRITER_LOCK_BLOB,
                lock_payload,
                "application/json",
                if_none_match="*",
            )
            if ok:
                return True, etag

            if status_code in (409, 412):
                cur_bytes, cur_etag, _ = self.client.download_blob_with_etag(CONTAINER_NAME, DOMAIN_WRITER_LOCK_BLOB)
                is_expired = False
                if cur_bytes:
                    try:
                        cur_obj = json.loads(cur_bytes.decode("utf-8"))
                        exp_str = str(cur_obj.get("expires_at") or "")
                        if exp_str and datetime.datetime.fromisoformat(exp_str) <= now_dt:
                            is_expired = True
                    except Exception:
                        is_expired = True
                if is_expired and cur_etag:
                    takeover_ok, takeover_etag, _ = self.client.upload_blob_conditional(
                        CONTAINER_NAME,
                        DOMAIN_WRITER_LOCK_BLOB,
                        lock_payload,
                        "application/json",
                        if_match=cur_etag,
                    )
                    if takeover_ok:
                        return True, takeover_etag
                if attempt + 1 < max_attempts and retry_sleep_s > 0:
                    time.sleep(retry_sleep_s)
                    continue
                return False, None
            return False, None
        return False, None

    def release_domain_writer_lock(self, lock_etag: Optional[str]) -> None:
        if not lock_etag or not hasattr(self.client, "delete_blob_conditional"):
            return
        try:
            self.client.delete_blob_conditional(CONTAINER_NAME, DOMAIN_WRITER_LOCK_BLOB, if_match=lock_etag)
        except Exception as exc:
            logger.debug(f"[DURABLE-DOMAINS] Lock release skipped: {exc}")

    def flush_domain_deltas(
        self,
        domains: Optional[Iterable[str]] = None,
        *,
        lock_attempts: int = 3,
        lock_retry_sleep_s: float = 0.2,
    ) -> Dict[str, Any]:
        """
        Uploads dirty (or explicitly requested) durable domain deltas to Azure Blob Storage.
        Guarded by a distributed conditional writer lock and optimistic CAS on domain_delta_meta.json.
        Dirty flags are cleared ONLY after both blob and metadata uploads succeed.
        """
        if not self.client.is_configured:
            return {"status": "LOCAL_ONLY", "uploaded": {}, "synced": False}

        with self._lock:
            target_domains = (
                [d for d in domains if d in VALID_DURABLE_DOMAINS]
                if domains is not None
                else sorted(self._dirty_domains)
            )
        if not target_domains:
            return {"status": "CLEAN", "uploaded": {}, "synced": True}

        lock_acquired, lock_etag = self.acquire_domain_writer_lock(
            max_attempts=lock_attempts,
            retry_sleep_s=lock_retry_sleep_s,
        )
        if not lock_acquired:
            logger.warning("[DURABLE-DOMAINS] Skipped flush due to active concurrent domain writer lock.")
            return {
                "status": "LOCK_CONTENTION",
                "uploaded": {},
                "synced": False,
                "error": "concurrent_domain_writer_active",
            }

        has_cond = hasattr(self.client, "upload_blob_conditional") and hasattr(self.client, "download_blob_with_etag")
        uploaded: Dict[str, Any] = {}
        pending_meta_entries: Dict[str, Dict[str, Any]] = {}
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        all_blobs_ok = True

        try:
            for dom in target_domains:
                try:
                    gz_bytes = self.export_domain_delta(dom)
                    blob_name = f"durable_domains/{dom}_delta.json.gz"
                    sha = hashlib.sha256(gz_bytes).hexdigest()
                    if has_cond:
                        # Optional ETag-matched overwrite or unconditional PutBlob while holding writer lock
                        ok, blob_etag, _ = self.client.upload_blob_conditional(
                            CONTAINER_NAME, blob_name, gz_bytes, "application/gzip"
                        )
                    else:
                        ok = bool(self.client.upload_blob(CONTAINER_NAME, blob_name, gz_bytes, "application/gzip"))
                        blob_etag = None
                    if ok:
                        entry: Dict[str, Any] = {
                            "blob_name": blob_name,
                            "sha256": sha,
                            "size_bytes": len(gz_bytes),
                            "updated_at": now_iso,
                        }
                        if blob_etag:
                            entry["etag"] = blob_etag
                        pending_meta_entries[dom] = entry
                        uploaded[dom] = {"blob_name": blob_name, "size_bytes": len(gz_bytes), "sha256": sha}
                    else:
                        all_blobs_ok = False
                except Exception as dom_err:
                    logger.warning(f"[DURABLE-DOMAINS] Failed exporting/uploading {dom}: {dom_err}")
                    all_blobs_ok = False

            meta_ok = False
            if pending_meta_entries:
                for cas_attempt in range(4):
                    meta: Dict[str, Any] = {"domains": {}}
                    meta_etag: Optional[str] = None
                    if has_cond:
                        existing_meta_bytes, meta_etag, meta_http = self.client.download_blob_with_etag(
                            CONTAINER_NAME, DOMAIN_DELTA_META_BLOB
                        )
                    else:
                        existing_meta_bytes = self.client.download_blob(CONTAINER_NAME, DOMAIN_DELTA_META_BLOB)
                        meta_http = 200 if existing_meta_bytes is not None else 404

                    if existing_meta_bytes:
                        try:
                            parsed_meta = json.loads(existing_meta_bytes.decode("utf-8"))
                            if isinstance(parsed_meta, dict) and isinstance(parsed_meta.get("domains"), dict):
                                meta = parsed_meta
                        except Exception:
                            meta = {"domains": {}}

                    for dom, info in pending_meta_entries.items():
                        meta["domains"][dom] = info
                    meta["updated_at"] = now_iso
                    meta_bytes = json.dumps(meta, indent=2).encode("utf-8")

                    if has_cond:
                        if meta_etag:
                            m_ok, _, m_status = self.client.upload_blob_conditional(
                                CONTAINER_NAME, DOMAIN_DELTA_META_BLOB, meta_bytes, "application/json", if_match=meta_etag
                            )
                        elif meta_http == 404 or existing_meta_bytes is None:
                            m_ok, _, m_status = self.client.upload_blob_conditional(
                                CONTAINER_NAME, DOMAIN_DELTA_META_BLOB, meta_bytes, "application/json", if_none_match="*"
                            )
                        else:
                            m_ok, _, m_status = self.client.upload_blob_conditional(
                                CONTAINER_NAME, DOMAIN_DELTA_META_BLOB, meta_bytes, "application/json"
                            )
                        if m_ok:
                            meta_ok = True
                            break
                        if m_status in (409, 412) and cas_attempt < 3:
                            continue
                        break
                    else:
                        if self.client.upload_blob(CONTAINER_NAME, DOMAIN_DELTA_META_BLOB, meta_bytes, "application/json"):
                            meta_ok = True
                        break

                if meta_ok:
                    self._last_domain_flush_at = now_iso
                    self._last_domain_meta = meta.get("domains", {})
                    # Only clear dirty state AFTER both blob and metadata pointer uploads succeed!
                    with self._lock:
                        for dom in pending_meta_entries:
                            self._dirty_domains.discard(dom)
                else:
                    logger.warning("[DURABLE-DOMAINS] Metadata pointer upload failed; retaining dirty flags for retry.")
            else:
                meta_ok = False
        finally:
            self.release_domain_writer_lock(lock_etag)

        synced = bool(all_blobs_ok and meta_ok)
        return {
            "status": "SYNCED" if synced else "PARTIAL",
            "uploaded": uploaded,
            "metadata_synced": meta_ok,
            "synced": synced,
        }

    def restore_domain_deltas(self) -> Dict[str, Any]:
        """
        Restores persisted domain deltas from Azure Blob Storage on cold start.
        Fails closed: rejects any domain delta lacking valid metadata or a matching SHA-256 checksum.
        """
        if not self.client.is_configured:
            return {"status": "LOCAL_ONLY", "restored": {}, "rejected": {}}

        expected_shas: Dict[str, str] = {}
        meta_status = "MISSING"
        try:
            meta_bytes = self.client.download_blob(CONTAINER_NAME, DOMAIN_DELTA_META_BLOB)
            if meta_bytes:
                meta = json.loads(meta_bytes.decode("utf-8"))
                if not isinstance(meta, dict) or not isinstance(meta.get("domains"), dict):
                    meta_status = "INVALID"
                else:
                    meta_status = "OK"
                    dom_meta = meta["domains"]
                    self._last_domain_meta = dom_meta
                    self._last_domain_flush_at = meta.get("updated_at")
                    for dom, info in dom_meta.items():
                        if isinstance(info, dict) and info.get("sha256"):
                            expected_shas[dom] = str(info["sha256"]).lower()
        except Exception as meta_err:
            meta_status = "INVALID"
            logger.warning(f"[DURABLE-DOMAINS] Metadata read/parse failed (fail-closed): {meta_err}")

        restored: Dict[str, Any] = {}
        rejected: Dict[str, str] = {}
        for dom in VALID_DURABLE_DOMAINS:
            blob_name = f"durable_domains/{dom}_delta.json.gz"
            try:
                blob_bytes = self.client.download_blob(CONTAINER_NAME, blob_name)
                if not blob_bytes:
                    continue
                if meta_status == "INVALID":
                    rejected[dom] = "invalid_metadata"
                    logger.warning(f"[DURABLE-DOMAINS] Rejected {blob_name}: metadata invalid.")
                    continue
                exp_sha = expected_shas.get(dom)
                if meta_status != "OK" or not exp_sha:
                    rejected[dom] = "missing_metadata_checksum"
                    logger.warning(f"[DURABLE-DOMAINS] Rejected {blob_name}: missing metadata checksum.")
                    continue
                act_sha = hashlib.sha256(blob_bytes).hexdigest().lower()
                if not hmac.compare_digest(act_sha, exp_sha):
                    rejected[dom] = "sha256_mismatch"
                    logger.warning(f"[DURABLE-DOMAINS] Rejected {blob_name}: SHA-256 mismatch.")
                    continue
                restored[dom] = self._apply_domain_delta_payload(dom, blob_bytes)
            except Exception as dom_err:
                rejected[dom] = str(dom_err)[:160]
                logger.warning(f"[DURABLE-DOMAINS] Restore error for {dom}: {dom_err}")

        return {
            "status": "RESTORED" if restored else ("REJECTED" if rejected else "NONE"),
            "restored": restored,
            "rejected": rejected,
        }


def is_state_dirty() -> bool:
    """Convenience helper to check if durable state has uncommitted mutations."""
    try:
        inst = DurableStateManager.get_instance()
        return bool(inst._is_dirty or inst._dirty_domains)
    except Exception:
        return False


def mark_state_dirty() -> None:
    """Convenience helper to flag state mutation from API routes and background tasks."""
    try:
        DurableStateManager.get_instance().mark_state_dirty()
    except Exception as e:
        logger.debug(f"mark_state_dirty non-fatal failure: {e}")


def mark_domain_dirty(domains: Optional[Iterable[str]] = None) -> None:
    """Flags operational market/fundamental/factor/reference deltas for durable Azure sync."""
    try:
        DurableStateManager.get_instance().mark_domain_dirty(domains)
    except Exception as e:
        logger.debug(f"mark_domain_dirty non-fatal failure: {e}")


def flush_domain_deltas_sync(domains: Optional[Iterable[str]] = None) -> Dict[str, Any]:
    """Synchronously flushes durable domain deltas and user/watermark state when cloud backend is configured."""
    try:
        inst = DurableStateManager.get_instance()
        if inst._is_dirty:
            inst.flush_sync()
        return inst.flush_domain_deltas(domains=domains)
    except Exception as e:
        logger.debug(f"flush_domain_deltas_sync non-fatal failure: {e}")
        return {"status": "ERROR", "error": str(e), "synced": False}
