"""
Reproducible, read-only compaction feasibility study for Phase 1 (C-12).

Never mutates data/market_lab.db, data/cloud_seed_snapshot.json.gz, or data/archive/bhavcopy_15y.milz.
Measures lossless options on disposable copies inside tempfile.TemporaryDirectory().

Parity checks:
  - Row counts & OHLCV / provenance aggregates
  - Full row-value parity for EVERY table via an order-independent 256-bit multiset hash
    over every typed column value of every row (detects any changed/missing/extra/duplicate row)
  - Baseline vs. post-change EXPLAIN QUERY PLAN comparison for each proposed index drop
"""

from __future__ import annotations

import hashlib
import json
import lzma
import sqlite3
import tempfile
import zlib
from pathlib import Path
from typing import Any, Dict, List, Tuple

SRC_DB = Path("data/market_lab.db")
SRC_ARCHIVE = Path("data/archive/bhavcopy_15y.milz")

# Safe redundant indexes: duplicated by DESC equivalents with identical lookup query plans
SAFE_REDUNDANT_INDEXES: Tuple[str, ...] = (
    "idx_ohlcv_symbol_date",    # duplicates idx_ohlcv_sym_date_desc (symbol, trading_date DESC)
    "idx_factors_symbol_date",  # duplicates idx_qf_sym_date_desc (symbol, trading_date DESC)
)

# Excluded from safe savings because dropping it turns cd_by_id into SCAN corporate_disclosures
EXCLUDED_UNSAFE_INDEXES: Tuple[str, ...] = (
    "idx_cd_id",
)

MOD_256 = 1 << 256


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _typed_row_token(row: tuple) -> bytes:
    """Encodes exact Python/SQLite storage type + value so NULL != '' and 0 != 0.0."""
    parts: List[bytes] = []
    for val in row:
        if val is None:
            parts.append(b"N")
        elif isinstance(val, int):
            parts.append(b"I" + str(val).encode("ascii"))
        elif isinstance(val, float):
            parts.append(b"F" + repr(val).encode("ascii"))
        elif isinstance(val, bytes):
            parts.append(b"B" + str(len(val)).encode("ascii") + b":" + val)
        else:
            b = str(val).encode("utf-8", errors="surrogateescape")
            parts.append(b"T" + str(len(b)).encode("ascii") + b":" + b)
    return b"|".join(parts)


def _table_multiset_hash(conn: sqlite3.Connection, table: str) -> Tuple[int, str]:
    """Order-independent 256-bit multiset hash over EVERY row and column of a table."""
    acc = 0
    count = 0
    cur = conn.execute(f'SELECT * FROM "{table}"')
    for row in cur:
        digest = hashlib.blake2b(_typed_row_token(row), digest_size=32).digest()
        acc = (acc + int.from_bytes(digest, "big")) % MOD_256
        count += 1
    return count, f"{acc:064x}"


def _sample_plans(conn: sqlite3.Connection) -> Dict[str, List[List[Any]]]:
    queries = {
        "ohlcv_sym_latest": "EXPLAIN QUERY PLAN SELECT close FROM ohlcv_daily WHERE symbol='RELIANCE' ORDER BY trading_date DESC LIMIT 1",
        "qf_sym_latest": "EXPLAIN QUERY PLAN SELECT roe_pct FROM quant_factors_daily WHERE symbol='RELIANCE' ORDER BY trading_date DESC LIMIT 1",
        "cd_by_id": "EXPLAIN QUERY PLAN SELECT id FROM corporate_disclosures WHERE id=1",
    }
    return {k: [list(r) for r in conn.execute(q).fetchall()] for k, q in queries.items()}


def _parity_snapshot(conn: sqlite3.Connection, compute_full_hashes: bool = True) -> Dict[str, Any]:
    tables = [
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
    ]
    row_counts: Dict[str, int] = {}
    content_hashes: Dict[str, str] = {}
    if compute_full_hashes:
        for t in tables:
            cnt, h = _table_multiset_hash(conn, t)
            row_counts[t] = cnt
            content_hashes[t] = h
    else:
        row_counts = {t: conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in tables}

    ohlcv_stats = list(
        conn.execute(
            "SELECT COUNT(*), COUNT(DISTINCT symbol), MIN(trading_date), MAX(trading_date) FROM ohlcv_daily"
        ).fetchone()
    )
    provenance = [
        list(r)
        for r in conn.execute(
            "SELECT COALESCE(provenance_class,''), COALESCE(data_status,''), COUNT(*) "
            "FROM ohlcv_daily GROUP BY 1, 2 ORDER BY 1, 2"
        ).fetchall()
    ]
    return {
        "row_counts": row_counts,
        "content_hashes": content_hashes,
        "ohlcv_stats": ohlcv_stats,
        "provenance": provenance,
        "integrity_check": conn.execute("PRAGMA integrity_check").fetchone()[0],
        "sample_plans": _sample_plans(conn),
    }


def _study_archive_outer_wrapper(src_archive: Path, tmp_dir: Path) -> Dict[str, Any]:
    raw = src_archive.read_bytes()
    orig_bytes = len(raw)
    magic = raw[:8].decode("ascii", errors="replace")
    copy_xz = tmp_dir / "bhavcopy_15y.milz.xz"
    copy_zlib = tmp_dir / "bhavcopy_15y.milz.zlib9"
    copy_xz.write_bytes(lzma.compress(raw, preset=6))
    copy_zlib.write_bytes(zlib.compress(raw, level=9))
    return {
        "path": str(src_archive),
        "magic": magic,
        "original_bytes": orig_bytes,
        "original_mib": round(orig_bytes / (1024 * 1024), 2),
        "target_mib_range": "35-42 MiB",
        "recompress_outer_zlib9_mib": round(copy_zlib.stat().st_size / (1024 * 1024), 2),
        "recompress_outer_lzma6_mib": round(copy_xz.stat().st_size / (1024 * 1024), 2),
        "note": (
            "Outer stream recompression tests only wrapping the already-compressed MILZ0002 bytes; "
            "little outer savings does NOT prove inner-block entropy is saturated. "
            "See scripts/prototype_milz_inner_reencode.py for actual lossless inner-format measurements."
        ),
    }


def _plan_has_scan(plan_rows: List[List[Any]]) -> bool:
    return any("SCAN " in str(r[-1]) and "INDEX" not in str(r[-1]) for r in plan_rows)


def run_study() -> Dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="mil_phase1_compaction_") as td:
        tmp_dir = Path(td)
        copy_db = tmp_dir / "market_lab_copy.db"

        orig_db_bytes = SRC_DB.stat().st_size
        orig_db_sha = _sha256(SRC_DB)
        orig_arch_sha = _sha256(SRC_ARCHIVE)

        with sqlite3.connect(f"file:{SRC_DB}?mode=ro", uri=True) as sconn:
            with sqlite3.connect(copy_db) as dconn:
                sconn.backup(dconn)

        with sqlite3.connect(copy_db) as conn:
            baseline_snap = _parity_snapshot(conn, compute_full_hashes=True)
            top_tables = conn.execute(
                """
                SELECT name, SUM(pgsize) AS bytes
                FROM dbstat
                GROUP BY name
                ORDER BY bytes DESC
                LIMIT 12
                """
            ).fetchall()
            core_table_bytes = dict(
                conn.execute(
                    """
                    SELECT name, SUM(pgsize)
                    FROM dbstat
                    WHERE name IN ('quant_factors_daily', 'ohlcv_daily', 'corporate_disclosures')
                    GROUP BY name
                    """
                ).fetchall()
            )
            dup_ohlcv = conn.execute(
                "SELECT COUNT(*) - COUNT(DISTINCT symbol || '|' || trading_date || '|' || series) FROM ohlcv_daily"
            ).fetchone()[0]
            freelist = conn.execute("PRAGMA freelist_count").fetchone()[0]
            existing_idxs = {
                r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
            }

            conn.execute("VACUUM")
        after_vacuum_bytes = copy_db.stat().st_size

        # Step 2: Drop ONLY strictly safe redundant indexes (no query-plan regression)
        safe_dropped: List[str] = []
        with sqlite3.connect(copy_db) as conn:
            for idx in SAFE_REDUNDANT_INDEXES:
                if idx in existing_idxs:
                    conn.execute(f'DROP INDEX "{idx}"')
                    safe_dropped.append(idx)
            conn.execute("VACUUM")
            after_safe_snap = _parity_snapshot(conn, compute_full_hashes=True)
        after_safe_bytes = copy_db.stat().st_size

        assert baseline_snap["row_counts"] == after_safe_snap["row_counts"], "row_counts mismatch (safe drop)"
        assert baseline_snap["content_hashes"] == after_safe_snap["content_hashes"], "full row content_hashes mismatch (safe drop)"
        assert baseline_snap["ohlcv_stats"] == after_safe_snap["ohlcv_stats"], "ohlcv_stats mismatch (safe drop)"
        assert baseline_snap["provenance"] == after_safe_snap["provenance"], "provenance mismatch (safe drop)"
        assert after_safe_snap["integrity_check"] == "ok", "integrity_check failed (safe drop)"

        # Step 3: Diagnostic-only experiment dropping idx_cd_id to document its SCAN regression
        with sqlite3.connect(copy_db) as conn:
            unsafe_dropped: List[str] = []
            for idx in EXCLUDED_UNSAFE_INDEXES:
                if idx in existing_idxs:
                    conn.execute(f'DROP INDEX "{idx}"')
                    unsafe_dropped.append(idx)
            conn.execute("VACUUM")
            after_unsafe_snap = _parity_snapshot(conn, compute_full_hashes=False)
        after_unsafe_bytes = copy_db.stat().st_size

        plan_comparison = {}
        for qname, base_plan in baseline_snap["sample_plans"].items():
            safe_plan = after_safe_snap["sample_plans"][qname]
            unsafe_plan = after_unsafe_snap["sample_plans"][qname]
            plan_comparison[qname] = {
                "baseline": base_plan,
                "after_safe_drops": safe_plan,
                "after_safe_drops_regressed": (not _plan_has_scan(base_plan)) and _plan_has_scan(safe_plan),
                "after_unsafe_idx_cd_id_drop": unsafe_plan,
                "after_unsafe_drop_regressed": (not _plan_has_scan(base_plan)) and _plan_has_scan(unsafe_plan),
            }

        arch_study = _study_archive_outer_wrapper(SRC_ARCHIVE, tmp_dir)

        assert _sha256(SRC_DB) == orig_db_sha, "Original DB hash changed!"
        assert _sha256(SRC_ARCHIVE) == orig_arch_sha, "Original archive hash changed!"

        core_sum_mib = sum(core_table_bytes.values()) / (1024 * 1024)
        return {
            "db": {
                "path": str(SRC_DB),
                "original_mib": round(orig_db_bytes / (1024 * 1024), 2),
                "freelist_pages": freelist,
                "duplicate_ohlcv_keys": dup_ohlcv,
                "after_vacuum_mib": round(after_vacuum_bytes / (1024 * 1024), 2),
                "vacuum_saved_mib": round((orig_db_bytes - after_vacuum_bytes) / (1024 * 1024), 2),
                "safe_redundant_indexes_dropped": safe_dropped,
                "after_safe_drops_and_vacuum_mib": round(after_safe_bytes / (1024 * 1024), 2),
                "safe_total_saved_lossless_mib": round((orig_db_bytes - after_safe_bytes) / (1024 * 1024), 2),
                "excluded_unsafe_indexes": unsafe_dropped,
                "diagnostic_only_after_unsafe_idx_cd_id_drop_mib": round(after_unsafe_bytes / (1024 * 1024), 2),
                "core_3_tables_only_mib": round(core_sum_mib, 2),
                "core_3_tables_breakdown_mib": {k: round(v / (1024 * 1024), 2) for k, v in core_table_bytes.items()},
                "target_mib": 380.0,
                "target_achievable_by_safe_vacuum_and_index_drop_alone": after_safe_bytes / (1024 * 1024) < 380.0,
                "parity_level": "FULL_ROW_VALUE_MULTISET_HASH_256BIT_ALL_TABLES",
                "tables_hashed": len(baseline_snap["content_hashes"]),
                "full_row_value_parity_verified": True,
                "query_plan_comparison": plan_comparison,
                "top_objects_mib": [{"name": n, "mib": round(b / (1024 * 1024), 2)} for n, b in top_tables],
            },
            "archive_outer_wrapper_only": arch_study,
            "originals_unchanged": True,
        }


if __name__ == "__main__":
    print(json.dumps(run_study(), indent=2))
