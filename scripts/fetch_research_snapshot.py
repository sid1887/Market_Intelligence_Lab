#!/usr/bin/env python3
"""
scripts/fetch_research_snapshot.py

Deterministically fetches and verifies the research-grade snapshot (.json.gz)
against an explicit manifest (dataset_version + SHA-256 + embedded metadata checksum).
Fails closed on missing, unconfigured, corrupt, or mismatched research data.
Never falls back to the 10-day runtime seed (data/cloud_seed_snapshot.json.gz).
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional

import httpx


def compute_file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_research_snapshot_file(
    snapshot_path: Path,
    manifest: Optional[Dict[str, Any]] = None,
    expected_sha256: Optional[str] = None,
    expected_dataset_version: Optional[str] = None,
) -> Dict[str, Any]:
    """Verifies file existence, SHA-256, gzip/JSON readability, and __metadata__ checksum."""
    if not snapshot_path.exists() or snapshot_path.stat().st_size == 0:
        raise RuntimeError(f"RESEARCH_SNAPSHOT_NOT_FOUND:{snapshot_path}")

    actual_sha = compute_file_sha256(snapshot_path)
    req_sha = (expected_sha256 or (manifest or {}).get("sha256") or "").strip()
    if not req_sha:
        raise RuntimeError("RESEARCH_SNAPSHOT_UNCONFIGURED:missing_sha256_in_manifest")
    if actual_sha.lower() != req_sha.lower():
        raise RuntimeError(
            f"RESEARCH_SNAPSHOT_CHECKSUM_MISMATCH:expected={req_sha}:actual={actual_sha}"
        )

    try:
        with gzip.open(snapshot_path, "rt", encoding="utf-8") as gz:
            snap_obj = json.load(gz)
    except Exception as exc:
        raise RuntimeError(f"RESEARCH_SNAPSHOT_INVALID_GZIP_OR_JSON:{exc}") from exc

    if not isinstance(snap_obj, dict):
        raise RuntimeError("RESEARCH_SNAPSHOT_INVALID_PAYLOAD:not_a_dict")

    meta = snap_obj.get("__metadata__")
    if not isinstance(meta, dict) or not meta.get("checksum"):
        raise RuntimeError("RESEARCH_SNAPSHOT_INVALID_METADATA:missing___metadata___checksum")

    meta_body = {k: v for k, v in meta.items() if k != "checksum"}
    expected_meta_checksum = hashlib.sha256(
        json.dumps(meta_body, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()
    if str(meta.get("checksum")) != expected_meta_checksum:
        raise RuntimeError(
            f"RESEARCH_SNAPSHOT_METADATA_CHECKSUM_MISMATCH:expected={expected_meta_checksum}:actual={meta.get('checksum')}"
        )

    req_meta_cs = ((manifest or {}).get("metadata_checksum") or "").strip()
    if req_meta_cs and req_meta_cs.lower() != expected_meta_checksum.lower():
        raise RuntimeError(
            f"RESEARCH_SNAPSHOT_MANIFEST_METADATA_MISMATCH:expected={req_meta_cs}:actual={expected_meta_checksum}"
        )

    req_ver = (expected_dataset_version or (manifest or {}).get("dataset_version") or "").strip()
    if manifest is not None and not req_ver:
        raise RuntimeError("RESEARCH_SNAPSHOT_UNCONFIGURED:missing_dataset_version_in_manifest")

    row_counts = meta.get("row_counts") or {}
    if int(row_counts.get("ohlcv_daily", 0) or 0) <= 0 or int(row_counts.get("quant_factors_daily", 0) or 0) <= 0:
        raise RuntimeError("RESEARCH_SNAPSHOT_EMPTY_MARKET_TABLES")

    return {
        "snapshot_path": str(snapshot_path),
        "dataset_version": req_ver or None,
        "sha256": actual_sha,
        "metadata_checksum": expected_meta_checksum,
        "row_counts": row_counts,
        "date_bounds": meta.get("date_bounds") or {},
    }


def fetch_and_verify_research_snapshot(
    manifest_path: Path,
    output_path: Path,
    override_url: Optional[str] = None,
) -> Dict[str, Any]:
    """Loads manifest, fetches research snapshot if not already present, and verifies integrity."""
    if not manifest_path.exists():
        raise RuntimeError(f"RESEARCH_MANIFEST_NOT_FOUND:{manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("status") == "PENDING_PART_A_AUTHORIZATION" or not manifest.get("sha256") or not manifest.get("dataset_version"):
        raise RuntimeError(
            f"RESEARCH_SNAPSHOT_UNCONFIGURED:status={manifest.get('status')}:requires_authorized_part_a_publication"
        )

    output_path.parent.mkdir(parents=True, exist_ok=True)
    if not output_path.exists():
        url = "".join((override_url or os.getenv("MIL_RESEARCH_SNAPSHOT_URL", "")).split())
        conn_str = os.getenv("AZURE_STORAGE_CONNECTION_STRING", "").strip()
        if url:
            with httpx.stream("GET", url, timeout=120.0, follow_redirects=True) as resp:
                resp.raise_for_status()
                tmp = output_path.with_suffix(".tmp")
                with tmp.open("wb") as f:
                    for chunk in resp.iter_bytes(1024 * 1024):
                        f.write(chunk)
                tmp.replace(output_path)
        elif conn_str:
            from azure.storage.blob import BlobServiceClient

            storage = manifest.get("storage") or {}
            container_name = storage.get("container", "mil-durable-state")
            blob_name = storage.get("blob_name", "cloud_research_snapshot.json.gz")
            bsc = BlobServiceClient.from_connection_string(conn_str)
            blob_client = bsc.get_blob_client(container=container_name, blob=blob_name)
            tmp = output_path.with_suffix(".tmp")
            with tmp.open("wb") as f:
                stream = blob_client.download_blob()
                stream.readinto(f)
            tmp.replace(output_path)
        else:
            raise RuntimeError(
                f"RESEARCH_SNAPSHOT_FETCH_UNAVAILABLE:missing_local_file={output_path}_and_no_URL_or_AZURE_STORAGE_CONNECTION_STRING"
            )

    return verify_research_snapshot_file(output_path, manifest=manifest)


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch and verify MIL research snapshot.")
    parser.add_argument("--manifest", default="data/research_snapshot_manifest.json", help="Research snapshot manifest JSON.")
    parser.add_argument("--output", default="/tmp/mil_research_snapshot.json.gz", help="Destination path for verified research snapshot.")
    parser.add_argument("--url", default=None, help="Optional HTTPS URL override.")
    args = parser.parse_args()
    try:
        info = fetch_and_verify_research_snapshot(
            manifest_path=Path(args.manifest),
            output_path=Path(args.output),
            override_url=args.url,
        )
        print(json.dumps(info, indent=2))
        return 0
    except Exception as exc:
        print(f"[RESEARCH-GATE] Failed closed: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
