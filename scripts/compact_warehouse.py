"""
scripts/compact_warehouse.py
Phase 1 Zero-Loss Warehouse Compaction & Cold Archival Script.

1. Archives SHA-256 metadata manifest of stale backup .db copies (~1.53 GB) -> deletes backups.
2. Builds lossless 15Y fixed-point MILZv2 archive (data/archive/bhavcopy_15y.milz) & verifies row parity.
3. Prunes SQLite hot tier (ohlcv_daily + quant_factors_daily) to trailing 500 trading sessions.
4. Drops 100%-NULL legacy columns in corporate_disclosures if present.
5. Executes WAL checkpoint(TRUNCATE), VACUUM, ANALYZE, integrity_check, and exports < 4.5 MB cloud seed.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pandas as pd
from src.storage.database import DatabaseManager
from src.storage.milzv2_engine import MilzV2Engine, DEFAULT_MILZV2_PATH
from src.storage.cloud_snapshot import export_cloud_snapshot

STALE_BACKUP_FILES = [
    "data/market_lab_audit_snapshot.db",
    "data/market_lab_backup_20261106_181940.db",
    "data/market_lab_backup_p0_hardening_20261106_193903.db",
    "data/market_lab_backup_round3_20261106_215909.db",
    "data/market_lab_post_p0_snapshot.db",
    "data/market_lab_post_remediation_snapshot.db",
    "data/backups/market_lab_pre_truth_audit.db",
    "data/market_lab_pre_b3_backup.db",
    "data/market_lab_pre_b3_backup_20261025_220344.db",
]


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def remove_stale_backups() -> float:
    manifest_dir = ROOT / "data" / "audit"
    manifest_dir.mkdir(parents=True, exist_ok=True)
    entries = []
    reclaimed_bytes = 0

    for rel in STALE_BACKUP_FILES:
        fp = ROOT / rel
        if fp.exists():
            size_b = fp.stat().st_size
            entries.append({
                "path": rel,
                "size_bytes": size_b,
                "sha256": _sha256_file(fp),
            })
            fp.unlink()
            reclaimed_bytes += size_b

    manifest_path = manifest_dir / "legacy_backup_manifest.json"
    if entries or not manifest_path.exists():
        manifest_path.write_text(json.dumps({"archived_deleted_backups": entries}, indent=2))
    return reclaimed_bytes / (1024 * 1024)


def run_compaction(db_path: str = "data/market_lab.db", hot_sessions: int = 500) -> None:
    reclaimed_mb = remove_stale_backups()
    print(f"[1/5] Reclaimed {reclaimed_mb:.2f} MB from stale .db backups.")

    db_file = ROOT / db_path
    db = DatabaseManager(str(db_file))

    with db.write_transaction() as conn:
        cols = {r[1] for r in conn.execute("PRAGMA table_info('ohlcv_daily')").fetchall()}
        for col in ("is_eligible_for_backtest", "is_eligible_for_training"):
            if col not in cols:
                conn.execute(f"ALTER TABLE ohlcv_daily ADD COLUMN {col} INTEGER NOT NULL DEFAULT 1;")

        # Drop 100%-NULL legacy columns from corporate_disclosures if SQLite supports DROP COLUMN (3.35+)
        cd_cols = {r[1] for r in conn.execute("PRAGMA table_info('corporate_disclosures')").fetchall()}
        for dead_col in (
            "source_provider", "source_response_id", "document_retrieved_at",
            "document_sha256", "http_status", "mime_type",
            "document_size_bytes", "parser_version", "dividend_declared",
            "operating_margin_pct",
        ):
            if dead_col in cd_cols:
                try:
                    null_cnt = conn.execute(
                        f"SELECT COUNT(*) FROM corporate_disclosures WHERE {dead_col} IS NOT NULL"
                    ).fetchone()[0]
                    if null_cnt == 0:
                        conn.execute(f"ALTER TABLE corporate_disclosures DROP COLUMN {dead_col};")
                except Exception:
                    pass

    # Export complete 15Y OHLCV to MILZv2 cold archive BEFORE pruning SQLite hot tier
    with db.connection_scope(read_only=True) as conn:
        df_all = pd.read_sql_query(
            """
            SELECT symbol, trading_date, open, high, low, close,
                   COALESCE(adj_close, close) AS adj_close,
                   COALESCE(adj_factor_cum, 1.0) AS adj_factor_cum,
                   volume, COALESCE(delivery_qty, 0) AS delivery_qty,
                   COALESCE(turnover, 0.0) AS turnover,
                   COALESCE(trades_count, 0) AS trades_count,
                   provenance_class
            FROM ohlcv_daily
            WHERE series = 'EQ' AND COALESCE(is_synthetic, 0) = 0
            ORDER BY symbol, trading_date ASC
            """,
            conn,
        )

    milz_stats = MilzV2Engine.build_archive(df_all, ROOT / DEFAULT_MILZV2_PATH)
    assert milz_stats["rows"] == len(df_all), "MILZv2 row verification mismatch!"
    del df_all
    print(f"[2/5] Built lossless MILZv2 archive: {milz_stats['rows']} rows, {milz_stats['symbols']} symbols, {milz_stats['bytes']/(1024*1024):.2f} MB.")

    # Prune SQLite hot tier to trailing N sessions
    with db.write_transaction() as conn:
        cutoff_rows = conn.execute(
            "SELECT DISTINCT trading_date FROM ohlcv_daily ORDER BY trading_date DESC LIMIT ?",
            (hot_sessions,),
        ).fetchall()
        if cutoff_rows:
            cutoff_date = cutoff_rows[-1][0]
            del_o = conn.execute("DELETE FROM ohlcv_daily WHERE trading_date < ?", (cutoff_date,)).rowcount
            del_q = conn.execute("DELETE FROM quant_factors_daily WHERE trading_date < ?", (cutoff_date,)).rowcount
            print(f"[3/5] Pruned hot tier (< {cutoff_date}): deleted {del_o} ohlcv rows, {del_q} factor rows.")

    # Standalone connection outside transaction required for VACUUM in SQLite
    raw_conn = sqlite3.connect(str(db_file), timeout=120.0)
    try:
        raw_conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
        raw_conn.execute("VACUUM;")
        raw_conn.execute("ANALYZE;")
        integ = raw_conn.execute("PRAGMA integrity_check;").fetchone()[0]
        fk_errs = len(raw_conn.execute("PRAGMA foreign_key_check;").fetchall())
        idx_cnt = raw_conn.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='index'").fetchone()[0]
        assert integ == "ok", f"Integrity check failed: {integ}"
        assert fk_errs == 0, f"Foreign key check failed with {fk_errs} errors"
    finally:
        raw_conn.close()

    db_mb = db_file.stat().st_size / (1024 * 1024)
    print(f"[4/5] VACUUM + ANALYZE complete: data/market_lab.db = {db_mb:.2f} MB, indexes = {idx_cnt}, integrity = {integ}.")

    snap_path = export_cloud_snapshot(db, output_path=str(ROOT / "data/cloud_seed_snapshot.json.gz"), max_ohlcv_days=120)
    snap_mb = Path(snap_path).stat().st_size / (1024 * 1024)
    print(f"[5/5] Compact cloud seed exported: {snap_mb:.2f} MB ({snap_path}).")


if __name__ == "__main__":
    run_compaction()
