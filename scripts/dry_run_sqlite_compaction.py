"""
Reproducible dry-run migration for safe SQLite compaction on a disposable backup.

Never mutates data/market_lab.db or any protected original. Performs:
1. SHA-256 before/after verification of all protected originals
2. Read-only SQLite backup into tempfile.TemporaryDirectory()
3. Preflight integrity_check, quick_check, and schema/index verification
4. Capture of exact CREATE INDEX DDL before dropping safe redundant indexes
5. Safe index drops (idx_ohlcv_symbol_date, idx_factors_symbol_date) + VACUUM
6. Explicit preservation check for idx_cd_id
7. Post-migration integrity_check, full 256-bit row-value multiset hash parity,
   and all 5 representative EXPLAIN QUERY PLAN contracts
8. Measured size delta and exact rollback instructions
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional

from scripts.study_disposable_compaction import (
    EXCLUDED_UNSAFE_INDEXES,
    PLAN_CONTRACTS,
    PROTECTED_ORIGINALS,
    SAFE_REDUNDANT_INDEXES,
    SRC_DB,
    _parity_snapshot,
    _sha256,
    evaluate_plan_contract,
)

PRESERVED_INDEXES = EXCLUDED_UNSAFE_INDEXES  # ("idx_cd_id",)


def _fetch_index_ddl(conn: sqlite3.Connection, index_names: tuple[str, ...]) -> Dict[str, Optional[str]]:
    placeholders = ",".join("?" for _ in index_names)
    rows = conn.execute(
        f"SELECT name, sql FROM sqlite_master WHERE type='index' AND name IN ({placeholders})",
        tuple(index_names),
    ).fetchall()
    found = {row[0]: row[1] for row in rows}
    return {name: found.get(name) for name in index_names}


def _build_rollback_instructions(
    src_db: Path,
    baseline_sha256: str,
    captured_ddl: Dict[str, Optional[str]],
) -> Dict[str, Any]:
    recreate_sql: List[str] = []
    for idx_name in SAFE_REDUNDANT_INDEXES:
        ddl = captured_ddl.get(idx_name)
        if ddl:
            recreate_sql.append(f"{ddl};")
    return {
        "strategy": "Restore pre-migration verified backup OR recreate dropped indexes online",
        "pre_migration_backup_sha256": baseline_sha256,
        "option_a_online_index_restore_sql": recreate_sql,
        "option_b_atomic_backup_restore": (
            f"Verify pre-migration backup SHA-256 == {baseline_sha256}, stop writers, "
            f"and atomically replace {src_db} via os.replace(verified_backup, {src_db})."
        ),
    }


def run_dry_run_compaction(
    src_db: Path = SRC_DB,
    *,
    require_preserved_indexes: bool = True,
    check_protected_originals: bool = True,
) -> Dict[str, Any]:
    """Execute the safe SQLite compaction dry-run on a disposable backup."""
    if not src_db.exists():
        raise FileNotFoundError(f"Source database not found: {src_db}")

    protected_before = (
        {str(p): _sha256(p) for p in PROTECTED_ORIGINALS if p.exists()}
        if check_protected_originals
        else {}
    )
    src_sha256 = _sha256(src_db)

    with tempfile.TemporaryDirectory(prefix="mil_compaction_dry_run_") as td:
        work_db = Path(td) / "disposable_dry_run.db"

        # Read-only backup so the source DB is never opened for writing
        ro_uri = f"file:{src_db.resolve()}?mode=ro"
        with sqlite3.connect(ro_uri, uri=True) as src_conn:
            with sqlite3.connect(work_db) as dst_conn:
                src_conn.backup(dst_conn)

        baseline_bytes = work_db.stat().st_size

        with sqlite3.connect(work_db) as conn:
            preflight_integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
            preflight_quick = conn.execute("PRAGMA quick_check").fetchone()[0]
            if preflight_integrity != "ok" or preflight_quick != "ok":
                raise RuntimeError(
                    f"Preflight check failed: integrity={preflight_integrity!r}, quick={preflight_quick!r}"
                )

            safe_ddl_before = _fetch_index_ddl(conn, SAFE_REDUNDANT_INDEXES)
            preserved_ddl_before = _fetch_index_ddl(conn, PRESERVED_INDEXES)
            missing_preserved = [k for k, v in preserved_ddl_before.items() if not v]
            if require_preserved_indexes and missing_preserved:
                raise RuntimeError(f"Missing required preserved index(es): {missing_preserved}")

            baseline_snap = _parity_snapshot(conn, compute_full_hashes=True)

            # Execute safe compaction migration on disposable backup
            for idx_name in SAFE_REDUNDANT_INDEXES:
                conn.execute(f'DROP INDEX IF EXISTS "{idx_name}"')
            conn.commit()
            conn.execute("VACUUM")

            post_integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
            if post_integrity != "ok":
                raise RuntimeError(f"Post-migration integrity_check failed: {post_integrity!r}")

            safe_ddl_after = _fetch_index_ddl(conn, SAFE_REDUNDANT_INDEXES)
            preserved_ddl_after = _fetch_index_ddl(conn, PRESERVED_INDEXES)
            if any(v is not None for v in safe_ddl_after.values()):
                raise RuntimeError(f"Safe indexes still present after drop: {safe_ddl_after}")
            if require_preserved_indexes and any(v is None for v in preserved_ddl_after.values()):
                raise RuntimeError(f"Preserved index(es) lost during migration: {preserved_ddl_after}")

            post_snap = _parity_snapshot(conn, compute_full_hashes=True)

        post_bytes = work_db.stat().st_size

        # Row-value parity verification
        row_counts_equal = baseline_snap["row_counts"] == post_snap["row_counts"]
        content_hashes_equal = baseline_snap["content_hashes"] == post_snap["content_hashes"]
        ohlcv_stats_equal = baseline_snap["ohlcv_stats"] == post_snap["ohlcv_stats"]
        provenance_equal = baseline_snap["provenance"] == post_snap["provenance"]
        parity_ok = all((row_counts_equal, content_hashes_equal, ohlcv_stats_equal, provenance_equal))
        if not parity_ok:
            raise RuntimeError("Row-value parity check failed after disposable compaction")

        # 5 Query-plan contracts verification
        plan_checks: Dict[str, Dict[str, Any]] = {}
        plan_violations: List[str] = []
        for qname, contract in PLAN_CONTRACTS.items():
            res = evaluate_plan_contract(
                contract,
                baseline_snap["sample_plans"][qname],
                post_snap["sample_plans"][qname],
            )
            plan_checks[qname] = res
            if not res["ok"]:
                plan_violations.append(f"{qname}:{','.join(res['violations'])}")
        if plan_violations:
            raise RuntimeError(f"Query-plan contract violation(s): {plan_violations}")

    protected_after = (
        {str(p): _sha256(p) for p in PROTECTED_ORIGINALS if p.exists()}
        if check_protected_originals
        else {}
    )
    if check_protected_originals and protected_before != protected_after:
        raise RuntimeError("Protected original file hash changed during dry-run compaction!")

    return {
        "status": "DRY_RUN_PASSED",
        "source_db": str(src_db),
        "source_db_sha256": src_sha256,
        "preflight": {
            "integrity_check": preflight_integrity,
            "quick_check": preflight_quick,
            "safe_indexes_found": {k: bool(v) for k, v in safe_ddl_before.items()},
            "preserved_indexes_found": {k: bool(v) for k, v in preserved_ddl_before.items()},
        },
        "migration": {
            "dropped_indexes": list(SAFE_REDUNDANT_INDEXES),
            "preserved_indexes": list(PRESERVED_INDEXES),
            "vacuum_executed": True,
        },
        "size": {
            "baseline_bytes": baseline_bytes,
            "baseline_mib": round(baseline_bytes / (1024 * 1024), 2),
            "post_bytes": post_bytes,
            "post_mib": round(post_bytes / (1024 * 1024), 2),
            "saved_bytes": baseline_bytes - post_bytes,
            "saved_mib": round((baseline_bytes - post_bytes) / (1024 * 1024), 2),
        },
        "parity": {
            "tables_checked": len(baseline_snap["row_counts"]),
            "total_rows_checked": sum(baseline_snap["row_counts"].values()),
            "row_counts_equal": row_counts_equal,
            "content_hashes_equal": content_hashes_equal,
            "ohlcv_stats_equal": ohlcv_stats_equal,
            "provenance_equal": provenance_equal,
            "post_integrity_check": post_integrity,
        },
        "query_plan_contracts": plan_checks,
        "rollback": _build_rollback_instructions(src_db, src_sha256, safe_ddl_before),
        "protected_originals_unchanged": (protected_before == protected_after) if check_protected_originals else None,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Dry-run safe SQLite compaction on a disposable backup.")
    parser.add_argument("--src-db", type=Path, default=SRC_DB, help="Read-only source SQLite DB path")
    parser.add_argument("--out-json", type=Path, default=None, help="Optional path to write JSON report")
    args = parser.parse_args()

    result = run_dry_run_compaction(src_db=args.src_db)
    if args.out_json is not None:
        args.out_json.parent.mkdir(parents=True, exist_ok=True)
        args.out_json.write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
