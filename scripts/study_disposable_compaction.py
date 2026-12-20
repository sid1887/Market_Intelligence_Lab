"""
Reproducible, read-only compaction feasibility study for Phase 1 (C-12).
Never mutates data/market_lab.db, data/cloud_seed_snapshot.json.gz, or data/archive/bhavcopy_15y.milz.
Measures lossless options on disposable copies inside tempfile.TemporaryDirectory().
"""

from __future__ import annotations

import hashlib
import json
import lzma
import sqlite3
import struct
import tempfile
import zlib
from pathlib import Path
from typing import Any, Dict, List

SRC_DB = Path("data/market_lab.db")
SRC_ARCHIVE = Path("data/archive/bhavcopy_15y.milz")

STRICTLY_REDUNDANT_INDEXES = (
    "idx_cd_id",              # duplicates sqlite_autoindex_corporate_disclosures_1 UNIQUE(id)
    "idx_ohlcv_symbol_date",  # duplicates idx_ohlcv_sym_date_desc (symbol, trading_date DESC)
    "idx_factors_symbol_date",# duplicates idx_qf_sym_date_desc (symbol, trading_date DESC)
)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _parity_snapshot(conn: sqlite3.Connection) -> Dict[str, Any]:
    tables = [
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
    ]
    row_counts = {t: conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0] for t in tables}
    ohlcv_stats = conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT symbol), MIN(trading_date), MAX(trading_date) FROM ohlcv_daily"
    ).fetchone()
    provenance = conn.execute(
        "SELECT COALESCE(provenance_class,''), COALESCE(data_status,''), COUNT(*) "
        "FROM ohlcv_daily GROUP BY 1, 2 ORDER BY 1, 2"
    ).fetchall()
    sample_plans = {
        "ohlcv_sym_latest": conn.execute(
            "EXPLAIN QUERY PLAN SELECT close FROM ohlcv_daily WHERE symbol='RELIANCE' ORDER BY trading_date DESC LIMIT 1"
        ).fetchall(),
        "qf_sym_latest": conn.execute(
            "EXPLAIN QUERY PLAN SELECT roe_pct FROM quant_factors_daily WHERE symbol='RELIANCE' ORDER BY trading_date DESC LIMIT 1"
        ).fetchall(),
        "cd_by_id": conn.execute(
            "EXPLAIN QUERY PLAN SELECT id FROM corporate_disclosures WHERE id=1"
        ).fetchall(),
    }
    return {
        "row_counts": row_counts,
        "ohlcv_stats": list(ohlcv_stats),
        "provenance": [list(r) for r in provenance],
        "integrity_check": conn.execute("PRAGMA integrity_check").fetchone()[0],
        "sample_plans": {k: [list(r) for r in v] for k, v in sample_plans.items()},
    }


def _study_archive(src_archive: Path, tmp_dir: Path) -> Dict[str, Any]:
    raw = src_archive.read_bytes()
    orig_bytes = len(raw)
    magic = raw[:8].decode("ascii", errors="replace")
    # Also measure raw outer-stream recompression feasibility on a disposable copy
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
            "Outer recompression shows how much entropy remains inside the MILZ0002 binary blocks. "
            "Hitting 35-42 MiB losslessly requires re-encoding per-symbol chunks with stronger codec "
            "(e.g. zstd/lzma) or delta/columnar packing rather than zlib-per-symbol."
        ),
    }


def run_study() -> Dict[str, Any]:
    result: Dict[str, Any] = {}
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
            baseline_snap = _parity_snapshot(conn)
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

            conn.execute("VACUUM")
        after_vacuum_bytes = copy_db.stat().st_size

        with sqlite3.connect(copy_db) as conn:
            existing_idxs = {
                r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'").fetchall()
            }
            dropped: List[str] = []
            for idx in STRICTLY_REDUNDANT_INDEXES:
                if idx in existing_idxs:
                    conn.execute(f'DROP INDEX "{idx}"')
                    dropped.append(idx)
            conn.execute("VACUUM")
            after_drop_snap = _parity_snapshot(conn)
        after_drop_bytes = copy_db.stat().st_size

        # Assert 100% lossless data parity
        assert baseline_snap["row_counts"] == after_drop_snap["row_counts"], "row_counts mismatch"
        assert baseline_snap["ohlcv_stats"] == after_drop_snap["ohlcv_stats"], "ohlcv_stats mismatch"
        assert baseline_snap["provenance"] == after_drop_snap["provenance"], "provenance mismatch"
        assert after_drop_snap["integrity_check"] == "ok", "integrity_check failed"

        arch_study = _study_archive(SRC_ARCHIVE, tmp_dir)

        assert _sha256(SRC_DB) == orig_db_sha, "Original DB hash changed!"
        assert _sha256(SRC_ARCHIVE) == orig_arch_sha, "Original archive hash changed!"

        core_sum_mib = sum(core_table_bytes.values()) / (1024 * 1024)
        result = {
            "db": {
                "path": str(SRC_DB),
                "original_mib": round(orig_db_bytes / (1024 * 1024), 2),
                "freelist_pages": freelist,
                "duplicate_ohlcv_keys": dup_ohlcv,
                "after_vacuum_mib": round(after_vacuum_bytes / (1024 * 1024), 2),
                "vacuum_saved_mib": round((orig_db_bytes - after_vacuum_bytes) / (1024 * 1024), 2),
                "dropped_redundant_indexes": dropped,
                "after_drop_indexes_and_vacuum_mib": round(after_drop_bytes / (1024 * 1024), 2),
                "total_saved_lossless_mib": round((orig_db_bytes - after_drop_bytes) / (1024 * 1024), 2),
                "core_3_tables_only_mib": round(core_sum_mib, 2),
                "core_3_tables_breakdown_mib": {k: round(v / (1024 * 1024), 2) for k, v in core_table_bytes.items()},
                "target_mib": 380.0,
                "target_achievable_by_vacuum_and_index_drop_alone": after_drop_bytes / (1024 * 1024) < 380.0,
                "parity_verified": True,
                "after_drop_query_plans": after_drop_snap["sample_plans"],
                "top_objects_mib": [{"name": n, "mib": round(b / (1024 * 1024), 2)} for n, b in top_tables],
            },
            "archive": arch_study,
            "originals_unchanged": True,
        }
    return result


if __name__ == "__main__":
    print(json.dumps(run_study(), indent=2))
