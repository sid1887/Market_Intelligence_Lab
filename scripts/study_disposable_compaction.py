"""
Reproducible, read-only compaction feasibility study for Phase 1 (C-12).

Never mutates data/market_lab.db, data/cloud_seed_snapshot.json.gz,
data/pit_warehouse_manifest.json, or data/archive/bhavcopy_15y.milz.
Measures lossless options on disposable copies inside tempfile.TemporaryDirectory().

Evidence guarantees:
  - SHA-256 before/after check for all four protected originals
  - Unambiguously typed, length-prefixed 256-bit order-independent multiset hash
    over every row and column of every table (including exact IEEE-754 float64 bits)
  - Explicit query-plan contract checked at ALL stages:
    baseline, after_vacuum, after_safe_drops, and diagnostic after_unsafe_idx_cd_id_drop
  - Exits non-zero if after_vacuum or after_safe_drops violates the plan contract
"""

from __future__ import annotations

import hashlib
import json
import lzma
import re
import sqlite3
import struct
import tempfile
import zlib
from pathlib import Path
from typing import Any, Dict, List, Tuple

SRC_DB = Path("data/market_lab.db")
SRC_SNAPSHOT = Path("data/cloud_seed_snapshot.json.gz")
SRC_MANIFEST = Path("data/pit_warehouse_manifest.json")
SRC_ARCHIVE = Path("data/archive/bhavcopy_15y.milz")

PROTECTED_ORIGINALS: Tuple[Path, ...] = (
    SRC_DB,
    SRC_SNAPSHOT,
    SRC_MANIFEST,
    SRC_ARCHIVE,
)

# Safe redundant indexes: duplicated by DESC equivalents covering the same leading keys
SAFE_REDUNDANT_INDEXES: Tuple[str, ...] = (
    "idx_ohlcv_symbol_date",    # duplicated by idx_ohlcv_sym_date_desc (symbol, trading_date DESC)
    "idx_factors_symbol_date",  # duplicated by idx_qf_sym_date_desc (symbol, trading_date DESC)
)

# Excluded from safe savings because dropping it turns cd_by_id into SCAN corporate_disclosures
EXCLUDED_UNSAFE_INDEXES: Tuple[str, ...] = (
    "idx_cd_id",
)

# Explicit query-plan contracts for representative lookup shapes exercising affected indexes
PLAN_CONTRACTS: Dict[str, Dict[str, Any]] = {
    "ohlcv_sym_latest": {
        "sql": "SELECT close FROM ohlcv_daily WHERE symbol='RELIANCE' ORDER BY trading_date DESC LIMIT 1",
        "allowed_indexes": ("idx_ohlcv_sym_date_desc", "idx_ohlcv_symbol_date"),
        "require_search": True,
        "require_covering": False,
        "forbid_temp_btree": True,
    },
    "ohlcv_sym_range_asc": {
        "sql": "SELECT trading_date, close FROM ohlcv_daily WHERE symbol='RELIANCE' AND trading_date BETWEEN '2025-01-01' AND '2025-12-31' ORDER BY trading_date ASC",
        "allowed_indexes": ("idx_ohlcv_symbol_date", "idx_ohlcv_sym_date_desc"),
        "require_search": True,
        "require_covering": False,
        "forbid_temp_btree": True,
    },
    "qf_sym_latest": {
        "sql": "SELECT roe_pct FROM quant_factors_daily WHERE symbol='RELIANCE' ORDER BY trading_date DESC LIMIT 1",
        "allowed_indexes": ("idx_qf_sym_date_desc", "idx_factors_symbol_date"),
        "require_search": True,
        "require_covering": False,
        "forbid_temp_btree": True,
    },
    "qf_sym_range_asc": {
        "sql": "SELECT trading_date, roe_pct FROM quant_factors_daily WHERE symbol='RELIANCE' AND trading_date BETWEEN '2025-01-01' AND '2025-12-31' ORDER BY trading_date ASC",
        "allowed_indexes": ("idx_factors_symbol_date", "idx_qf_sym_date_desc"),
        "require_search": True,
        "require_covering": False,
        "forbid_temp_btree": True,
    },
    "cd_by_id": {
        "sql": "SELECT id FROM corporate_disclosures WHERE id=1",
        "allowed_indexes": ("idx_cd_id",),
        "require_search": True,
        "require_covering": True,
        "forbid_temp_btree": True,
    },
}

MOD_256 = 1 << 256
_INDEX_NAME_RE = re.compile(r"USING (?:COVERING )?INDEX ([A-Za-z0-9_]+)")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _typed_row_token(row: tuple) -> bytes:
    """
    Unambiguously typed, length-prefixed encoding for every value and row boundary:
      - Row starts with column count: b"R<argc>:"
      - None   -> b"N0:"
      - bool   -> b"B1:<0x00|0x01>"
      - int    -> b"I<len>:<ascii_int>"
      - float  -> b"F8:<ieee754_be_8bytes>" (distinguishes -0.0 vs +0.0 and int vs float)
      - bytes  -> b"Y<len>:<raw_bytes>"
      - str    -> b"T<utf8_len>:<utf8_bytes>"
    """
    parts: List[bytes] = [f"R{len(row)}:".encode("ascii")]
    for val in row:
        if val is None:
            parts.append(b"N0:")
        elif isinstance(val, bool):
            parts.append(b"B1:" + (b"\x01" if val else b"\x00"))
        elif isinstance(val, int):
            b = str(val).encode("ascii")
            parts.append(f"I{len(b)}:".encode("ascii") + b)
        elif isinstance(val, float):
            parts.append(b"F8:" + struct.pack(">d", val))
        elif isinstance(val, (bytes, bytearray, memoryview)):
            b = bytes(val)
            parts.append(f"Y{len(b)}:".encode("ascii") + b)
        else:
            b = str(val).encode("utf-8", errors="surrogateescape")
            parts.append(f"T{len(b)}:".encode("ascii") + b)
    return b"".join(parts)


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
    return {
        name: [list(r) for r in conn.execute(f"EXPLAIN QUERY PLAN {spec['sql']}").fetchall()]
        for name, spec in PLAN_CONTRACTS.items()
    }


def _extract_plan_features(plan_rows: List[List[Any]]) -> Dict[str, Any]:
    details = [str(r[-1]) for r in plan_rows]
    has_scan = any(
        d.startswith("SCAN ") and "USING INDEX" not in d and "USING COVERING INDEX" not in d
        for d in details
    )
    has_search = any(d.startswith("SEARCH ") for d in details)
    has_covering = any("USING COVERING INDEX" in d for d in details)
    has_temp_btree = any("USE TEMP B-TREE" in d for d in details)
    indexes = [m.group(1) for d in details for m in _INDEX_NAME_RE.finditer(d)]
    return {
        "has_scan": has_scan,
        "has_search": has_search,
        "has_covering": has_covering,
        "has_temp_btree": has_temp_btree,
        "indexes": indexes,
    }


def evaluate_plan_contract(
    contract: Dict[str, Any],
    baseline_plan: List[List[Any]],
    candidate_plan: List[List[Any]],
) -> Dict[str, Any]:
    """
    Compares a candidate EXPLAIN QUERY PLAN against baseline and an explicit contract.
    Distinguishes equivalent index substitutions from genuine regressions.
    """
    base_f = _extract_plan_features(baseline_plan)
    cand_f = _extract_plan_features(candidate_plan)
    violations: List[str] = []

    if cand_f["has_scan"]:
        violations.append("NEW_TABLE_SCAN")
    if (contract.get("require_search") or base_f["has_search"]) and not cand_f["has_search"]:
        violations.append("LOST_INDEXED_SEARCH")
    if (contract.get("require_covering") or base_f["has_covering"]) and not cand_f["has_covering"]:
        violations.append("LOST_COVERING_INDEX")
    if contract.get("forbid_temp_btree", True) and cand_f["has_temp_btree"]:
        violations.append("TEMP_BTREE_SORT_OR_GROUP")

    allowed = set(contract.get("allowed_indexes") or ())
    if allowed:
        if not cand_f["indexes"]:
            violations.append("MISSING_EXPECTED_INDEX")
        else:
            unexpected = [idx for idx in cand_f["indexes"] if idx not in allowed]
            if unexpected:
                violations.append(f"UNEXPECTED_INDEX:{','.join(unexpected)}")

    substituted = bool(
        not violations
        and base_f["indexes"]
        and cand_f["indexes"]
        and base_f["indexes"] != cand_f["indexes"]
    )
    return {
        "ok": len(violations) == 0,
        "violations": violations,
        "equivalent_index_substitution": substituted,
        "baseline_indexes": base_f["indexes"],
        "candidate_indexes": cand_f["indexes"],
    }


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


def run_study() -> Dict[str, Any]:
    hashes_before = {str(p): _sha256(p) for p in PROTECTED_ORIGINALS}
    with tempfile.TemporaryDirectory(prefix="mil_phase1_compaction_") as td:
        tmp_dir = Path(td)
        copy_db = tmp_dir / "market_lab_copy.db"
        orig_db_bytes = SRC_DB.stat().st_size

        with sqlite3.connect(f"file:{SRC_DB}?mode=ro", uri=True) as sconn:
            with sqlite3.connect(copy_db) as dconn:
                sconn.backup(dconn)

        # Stage 1: Baseline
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

            # Stage 2: VACUUM only
            conn.execute("VACUUM")
            after_vacuum_snap = _parity_snapshot(conn, compute_full_hashes=False)
        after_vacuum_bytes = copy_db.stat().st_size

        # Stage 3: Safe redundant index drops + VACUUM
        safe_dropped: List[str] = []
        with sqlite3.connect(copy_db) as conn:
            for idx in SAFE_REDUNDANT_INDEXES:
                if idx in existing_idxs:
                    conn.execute(f'DROP INDEX "{idx}"')
                    safe_dropped.append(idx)
            conn.execute("VACUUM")
            after_safe_snap = _parity_snapshot(conn, compute_full_hashes=True)
        after_safe_bytes = copy_db.stat().st_size

        # Assert full row-value parity across every table
        assert baseline_snap["row_counts"] == after_safe_snap["row_counts"], "row_counts mismatch (safe drop)"
        assert baseline_snap["content_hashes"] == after_safe_snap["content_hashes"], "content_hashes mismatch (safe drop)"
        assert baseline_snap["ohlcv_stats"] == after_safe_snap["ohlcv_stats"], "ohlcv_stats mismatch (safe drop)"
        assert baseline_snap["provenance"] == after_safe_snap["provenance"], "provenance mismatch (safe drop)"
        assert after_safe_snap["integrity_check"] == "ok", "integrity_check failed (safe drop)"

        # Stage 4: Diagnostic-only experiment dropping idx_cd_id (expected to regress cd_by_id)
        with sqlite3.connect(copy_db) as conn:
            unsafe_dropped: List[str] = []
            for idx in EXCLUDED_UNSAFE_INDEXES:
                if idx in existing_idxs:
                    conn.execute(f'DROP INDEX "{idx}"')
                    unsafe_dropped.append(idx)
            conn.execute("VACUUM")
            after_unsafe_snap = _parity_snapshot(conn, compute_full_hashes=False)
        after_unsafe_bytes = copy_db.stat().st_size

        # Evaluate explicit plan contracts at ALL stages
        plan_comparison: Dict[str, Any] = {}
        safe_stage_violations: List[str] = []
        for qname, contract in PLAN_CONTRACTS.items():
            base_plan = baseline_snap["sample_plans"][qname]
            vac_plan = after_vacuum_snap["sample_plans"][qname]
            safe_plan = after_safe_snap["sample_plans"][qname]
            unsafe_plan = after_unsafe_snap["sample_plans"][qname]

            vac_eval = evaluate_plan_contract(contract, base_plan, vac_plan)
            safe_eval = evaluate_plan_contract(contract, base_plan, safe_plan)
            unsafe_eval = evaluate_plan_contract(contract, base_plan, unsafe_plan)

            if not vac_eval["ok"]:
                safe_stage_violations.append(f"after_vacuum:{qname}:{vac_eval['violations']}")
            if not safe_eval["ok"]:
                safe_stage_violations.append(f"after_safe_drops:{qname}:{safe_eval['violations']}")

            plan_comparison[qname] = {
                "baseline": base_plan,
                "after_vacuum": vac_plan,
                "after_vacuum_eval": vac_eval,
                "after_safe_drops": safe_plan,
                "after_safe_drops_eval": safe_eval,
                "after_unsafe_idx_cd_id_drop": unsafe_plan,
                "after_unsafe_eval": unsafe_eval,
            }

        if safe_stage_violations:
            raise RuntimeError(
                f"Query-plan contract violated in safe stage(s): {safe_stage_violations}"
            )
        if plan_comparison["cd_by_id"]["after_unsafe_eval"]["ok"]:
            raise RuntimeError("Expected diagnostic idx_cd_id drop to violate cd_by_id contract")

        arch_study = _study_archive_outer_wrapper(SRC_ARCHIVE, tmp_dir)

    hashes_after = {str(p): _sha256(p) for p in PROTECTED_ORIGINALS}
    if hashes_before != hashes_after:
        raise RuntimeError(f"Protected original hash changed! before={hashes_before} after={hashes_after}")

    total_rows_hashed = sum(baseline_snap["row_counts"].values())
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
            "parity_level": "FULL_ROW_VALUE_MULTISET_HASH_256BIT_LENGTH_PREFIXED_IEEE754_ALL_TABLES",
            "tables_hashed": len(baseline_snap["content_hashes"]),
            "total_rows_hashed": total_rows_hashed,
            "full_row_value_parity_verified": True,
            "plan_contract_queries": len(PLAN_CONTRACTS),
            "plan_contract_safe_stages_passed": True,
            "query_plan_comparison": plan_comparison,
            "top_objects_mib": [{"name": n, "mib": round(b / (1024 * 1024), 2)} for n, b in top_tables],
        },
        "archive_outer_wrapper_only": arch_study,
        "protected_originals_sha256_before": hashes_before,
        "protected_originals_sha256_after": hashes_after,
        "originals_unchanged": True,
    }


if __name__ == "__main__":
    print(json.dumps(run_study(), indent=2))
