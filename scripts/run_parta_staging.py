#!/usr/bin/env python3
"""
scripts/run_parta_staging.py

Authorized Approval A — Staged Part A Data Recovery (Staging Only).
- Creates a persistent backup of data/market_lab.db + MUTABLE_USER_TABLES + runtime seed
  under /home/siddharth/Desktop/mil_parta_backups/parta_<TS>/.
- Builds the repaired warehouse on /tmp/mil_parta_staging/market_lab_staging.db.
- Reuses cached official Bhavcopies, fetches missing official OHLCV & NIFTY 50 TRI
  sessions, recomputes quant_factors_daily, reconciles all counts/lookbacks/folds,
  and exports & verifies staging runtime + research snapshots.
- NEVER modifies data/market_lab.db, data/cloud_seed_snapshot.json.gz,
  data/pit_warehouse_manifest.json, or data/archive/bhavcopy_15y.milz.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import os
import shutil
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Dict, List

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.fetch_research_snapshot import compute_file_sha256, verify_research_snapshot_file
from scripts.train_and_package_champions import _assess_horizon_trainability
from src.client.index_client import IndexClient
from src.data.nse_archive_fetcher import NSEArchiveFetcher
from src.data.price_policy import (
    sql_has_pure_official_lookback,
    sql_verified_research_filter,
    upsert_ohlcv_records_with_stats,
)
from src.quant.factor_calculator import VectorizedFactorCalculator
from src.quant.ml_trainer import WalkForwardMLTrainer
from src.storage.cloud_snapshot import export_cloud_snapshot, export_research_snapshot
from src.storage.database import DatabaseManager
from src.storage.durable_state import DurableStateManager, MUTABLE_USER_TABLES
from src.storage.hydration import hydrate_from_snapshot

PROTECTED_FILES = [
    Path("data/market_lab.db"),
    Path("data/cloud_seed_snapshot.json.gz"),
    Path("data/pit_warehouse_manifest.json"),
    Path("data/archive/bhavcopy_15y.milz"),
]


def _collect_metrics(conn: sqlite3.Connection) -> Dict[str, Any]:
    rf = sql_verified_research_filter("o")
    res_ohlcv = conn.execute(
        f"SELECT COUNT(*), COUNT(DISTINCT symbol), MIN(trading_date), MAX(trading_date) FROM ohlcv_daily o WHERE {rf}"
    ).fetchone()
    fac_res = conn.execute(
        f"""
        SELECT COUNT(*), COUNT(DISTINCT q.symbol), MIN(q.trading_date), MAX(q.trading_date)
        FROM quant_factors_daily q
        JOIN ohlcv_daily o ON q.symbol = o.symbol AND q.trading_date = o.trading_date
        WHERE COALESCE(q.is_orphaned, 0) = 0 AND {rf}
        """
    ).fetchone()
    lookbacks: Dict[str, Any] = {}
    for n in (21, 50, 61, 200):
        lb = sql_has_pure_official_lookback("o", "is_eligible_for_backtest", n)
        row = conn.execute(
            f"""
            SELECT COUNT(*), COUNT(DISTINCT q.symbol)
            FROM quant_factors_daily q
            JOIN ohlcv_daily o ON q.symbol = o.symbol AND q.trading_date = o.trading_date
            WHERE COALESCE(q.is_orphaned, 0) = 0 AND {rf} AND {lb}
            """
        ).fetchone()
        lookbacks[str(n)] = {"rows": int(row[0] or 0), "symbols": int(row[1] or 0)}
    tri = conn.execute(
        "SELECT COUNT(*), MIN(trading_date), MAX(trading_date) FROM index_daily WHERE index_name='NIFTY 50' AND index_type='TRI'"
    ).fetchone()
    pri = conn.execute(
        "SELECT COUNT(*), MIN(trading_date), MAX(trading_date) FROM index_daily WHERE index_name='NIFTY 50' AND COALESCE(index_type,'PRI')='PRI'"
    ).fetchone()
    return {
        "research_eligible_ohlcv": {
            "rows": int(res_ohlcv[0] or 0),
            "symbols": int(res_ohlcv[1] or 0),
            "min_date": res_ohlcv[2],
            "max_date": res_ohlcv[3],
        },
        "quant_factors_research_eligible": {
            "rows": int(fac_res[0] or 0),
            "symbols": int(fac_res[1] or 0),
            "min_date": fac_res[2],
            "max_date": fac_res[3],
        },
        "pure_official_lookbacks": lookbacks,
        "nifty50_tri": {"rows": int(tri[0] or 0), "min_date": tri[1], "max_date": tri[2]},
        "nifty50_pri": {"rows": int(pri[0] or 0), "min_date": pri[1], "max_date": pri[2]},
    }


def main() -> int:
    t0 = time.monotonic()
    hashes_before = {str(p): compute_file_sha256(p) for p in PROTECTED_FILES}

    ts = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    bak_dir = Path(f"/home/siddharth/Desktop/mil_parta_backups/parta_{ts}")
    bak_dir.mkdir(parents=True, exist_ok=True)

    staging_dir = Path("/tmp/mil_parta_staging")
    if staging_dir.exists():
        shutil.rmtree(staging_dir)
    staging_dir.mkdir(parents=True, exist_ok=True)

    # 1. Persistent Backup (Stage A0)
    t_bak0 = time.monotonic()
    bak_db_path = bak_dir / "market_lab.db.bak"
    src = sqlite3.connect("file:data/market_lab.db?mode=ro", uri=True)
    try:
        bak = sqlite3.connect(str(bak_db_path))
        try:
            src.backup(bak)
            assert bak.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
            assert bak.execute("PRAGMA foreign_key_check").fetchall() == []
        finally:
            bak.close()
    finally:
        src.close()

    # Export user state from a read-only copy (no write lock on data/market_lab.db)
    bak_ro_mgr = DatabaseManager(str(bak_db_path))
    user_bytes = DurableStateManager(bak_ro_mgr).export_mutable_state()
    user_bak_path = bak_dir / "user_state_initial.json.gz"
    user_bak_path.write_bytes(user_bytes)
    seed_bak_path = bak_dir / "cloud_seed_snapshot.json.gz.bak"
    shutil.copy2("data/cloud_seed_snapshot.json.gz", seed_bak_path)

    checksums = {
        "market_lab.db.bak": compute_file_sha256(bak_db_path),
        "user_state_initial.json.gz": compute_file_sha256(user_bak_path),
        "cloud_seed_snapshot.json.gz.bak": compute_file_sha256(seed_bak_path),
        **hashes_before,
    }
    (bak_dir / "checksums.json").write_text(json.dumps(checksums, indent=2), encoding="utf-8")
    t_bak = round(time.monotonic() - t_bak0, 2)

    # 2. Clone backup into staging DB
    staging_db_path = staging_dir / "market_lab_staging.db"
    shutil.copy2(bak_db_path, staging_db_path)
    staging_db = DatabaseManager(str(staging_db_path))
    rf = sql_verified_research_filter("o")

    with staging_db.connection_scope(read_only=True) as conn:
        before_metrics = _collect_metrics(conn)
        active_eq_syms = [
            r[0]
            for r in conn.execute(
                "SELECT symbol FROM securities_master WHERE is_active = 1 AND instrument_type = 'EQ' ORDER BY symbol"
            ).fetchall()
        ]
        pre_official_keys = {
            (r[0], r[1])
            for r in conn.execute(f"SELECT o.symbol, o.trading_date FROM ohlcv_daily o WHERE {rf}").fetchall()
        }
    active_set = set(active_eq_syms)

    # 3. Sync missing NIFTY 50 PRI & TRI (2026-10-24 .. today)
    t_tri0 = time.monotonic()
    today_iso = datetime.date.today().isoformat()
    tri_sync_res: Dict[str, Any] = {}
    try:
        idx_client = IndexClient(staging_db, raw_dir=str(staging_dir / "raw_indices"))
        tri_sync_res = idx_client.sync_index_history(
            index_name="Nifty 50",
            start_date_iso="2026-10-24",
            end_date_iso=today_iso,
        )
    except Exception as e_tri:
        tri_sync_res = {"error": str(e_tri)}
    t_tri = round(time.monotonic() - t_tri0, 2)

    # 4. Seed staging NSE cache from data/raw/bhavcopies/2024 + 2026 and fetch missing 2024+ sessions
    t_ohlcv0 = time.monotonic()
    nse_cache = staging_dir / "nse_cache"
    nse_cache.mkdir(parents=True, exist_ok=True)
    for yr in ("2024", "2026"):
        src_yr = Path("data/raw/bhavcopies") / yr
        if src_yr.exists():
            shutil.copytree(src_yr, nse_cache / yr, dirs_exist_ok=True)

    with staging_db.connection_scope(read_only=True) as conn:
        target_sessions = [
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT trading_date FROM index_daily "
                "WHERE index_name='NIFTY 50' AND COALESCE(index_type,'PRI')='PRI' "
                "AND trading_date >= '2024-01-01' ORDER BY trading_date ASC"
            ).fetchall()
        ]

    fetcher = NSEArchiveFetcher(cache_dir=nse_cache, timeout=10)
    sourced_sessions = 0
    failed_sessions: List[Dict[str, Any]] = []
    dedup_map: Dict[tuple, Dict[str, Any]] = {}
    raw_parsed_total = 0

    for dt_str in target_sessions:
        d_obj = datetime.datetime.strptime(dt_str, "%Y-%m-%d").date()
        z_path = fetcher.fetch_daily_bhavcopy(d_obj)
        if z_path is None or not Path(z_path).exists():
            failed_sessions.append({"date": dt_str, "meta": dict(fetcher.last_fetch_meta)})
            continue
        bars = fetcher.parse_bhavcopy(z_path, universe_symbols=active_set)
        if not bars:
            failed_sessions.append({"date": dt_str, "reason": "EMPTY_PARSED_EQ"})
            continue
        sourced_sessions += 1
        raw_parsed_total += len(bars)
        for b in bars:
            dedup_map[(b["symbol"], b["trading_date"])] = b

    duplicate_in_input = raw_parsed_total - len(dedup_map)
    input_keys = set(dedup_map.keys())
    new_keys = input_keys - pre_official_keys
    updated_keys = input_keys & pre_official_keys

    upsert_stats = {"attempted": 0, "inserted_or_updated": 0, "ignored_by_conflict": 0, "quarantined": 0}
    if dedup_map:
        bars_list = list(dedup_map.values())
        chunk = 25000
        for i in range(0, len(bars_list), chunk):
            with staging_db.write_transaction() as conn:
                st = upsert_ohlcv_records_with_stats(
                    conn,
                    bars_list[i:i + chunk],
                    default_source="NSE_BHAVCOPY_ARCHIVE",
                    auto_adjust=False,
                )
                for k in upsert_stats:
                    upsert_stats[k] += int(st.get(k, 0))
    t_ohlcv = round(time.monotonic() - t_ohlcv0, 2)

    # 5. Recompute quant_factors_daily
    t_fac0 = time.monotonic()
    factor_res = VectorizedFactorCalculator(staging_db).compute_for_all_parallel(symbols=active_eq_syms)
    t_fac = round(time.monotonic() - t_fac0, 2)

    with staging_db.connection_scope(read_only=True) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        after_metrics = _collect_metrics(conn)

    # 6. Export & verify staging runtime & research snapshots
    t_snap0 = time.monotonic()
    rt_path = staging_dir / "cloud_seed_runtime_staging.json.gz"
    export_cloud_snapshot(staging_db, output_path=str(rt_path), max_ohlcv_days=45, max_factor_days=10)
    rt_bytes = rt_path.stat().st_size

    cold_db = DatabaseManager(str(staging_dir / "cold_start_verify.db"))
    with cold_db.write_transaction() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO portfolio_accounts (account_id, cash_balance, total_nav, updated_at, initial_capital, net_capital_deployed) "
            "VALUES ('staging_keep', 100000.0, 100000.0, '2026-12-26T00:00:00Z', 100000.0, 0.0)"
        )
    assert hydrate_from_snapshot(cold_db, snapshot_path=str(rt_path)) is True
    with cold_db.connection_scope(read_only=True) as conn:
        rt_user_kept = conn.execute("SELECT COUNT(*) FROM portfolio_accounts WHERE account_id='staging_keep'").fetchone()[0] == 1

    rs_path = staging_dir / "cloud_research_staging.json.gz"
    export_research_snapshot(staging_db, output_path=str(rs_path), max_ohlcv_days=750, max_factor_days=500)
    rs_sha = compute_file_sha256(rs_path)
    rs_meta = verify_research_snapshot_file(rs_path, expected_sha256=rs_sha)

    ml_db = DatabaseManager(str(staging_dir / "ml_runner_verify.db"))
    assert hydrate_from_snapshot(ml_db, snapshot_path=str(rs_path)) is True
    trainer = WalkForwardMLTrainer(ml_db, models_dir=staging_dir / "ml_models")
    preflight_horizons: Dict[str, Any] = {}
    for h in (5, 20, 60):
        df_h = trainer.extract_training_dataset(horizon_days=h)
        preflight_horizons[f"{h}D"] = _assess_horizon_trainability(df_h, horizon_days=h, n_folds=5)
    t_snap = round(time.monotonic() - t_snap0, 2)

    hashes_after = {str(p): compute_file_sha256(p) for p in PROTECTED_FILES}
    protected_intact = hashes_before == hashes_after

    report = {
        "duration_sec": round(time.monotonic() - t0, 2),
        "timings_sec": {"backup": t_bak, "tri_sync": t_tri, "ohlcv_fetch_upsert": t_ohlcv, "factor_recompute": t_fac, "snapshot_verify": t_snap},
        "protected_files_intact": protected_intact,
        "backup_dir": str(bak_dir),
        "staging_db_path": str(staging_db_path),
        "staging_db_mib": round(staging_db_path.stat().st_size / (1024 * 1024), 2),
        "tri_sync_res": tri_sync_res,
        "target_sessions_total": len(target_sessions),
        "sourced_sessions": sourced_sessions,
        "failed_sessions_count": len(failed_sessions),
        "failed_sessions_sample": failed_sessions[:10],
        "reconciliation": {
            "before_research_eligible": len(pre_official_keys),
            "raw_parsed_total": raw_parsed_total,
            "duplicate_in_input": duplicate_in_input,
            "unique_input_keys": len(input_keys),
            "inserted_new_keys": len(new_keys),
            "updated_existing_official_keys": len(updated_keys),
            "upsert_stats": upsert_stats,
            "expected_final_research_eligible": len(pre_official_keys) + len(new_keys),
            "actual_final_research_eligible": after_metrics["research_eligible_ohlcv"]["rows"],
            "exact_match": (len(pre_official_keys) + len(new_keys)) == after_metrics["research_eligible_ohlcv"]["rows"],
        },
        "factor_recompute": factor_res,
        "before_metrics": before_metrics,
        "after_metrics": after_metrics,
        "runtime_seed": {
            "path": str(rt_path),
            "size_mib": round(rt_bytes / (1024 * 1024), 3),
            "under_4_5_mb": rt_bytes < int(4.5 * 1024 * 1024),
            "user_tables_preserved": rt_user_kept,
        },
        "research_snapshot": {
            "path": str(rs_path),
            "size_mib": round(rs_path.stat().st_size / (1024 * 1024), 3),
            "sha256": rs_sha,
            "metadata_checksum": rs_meta["metadata_checksum"],
            "preflight_horizons": preflight_horizons,
        },
    }
    (staging_dir / "staging_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps({
        "duration_sec": report["duration_sec"],
        "timings_sec": report["timings_sec"],
        "protected_files_intact": protected_intact,
        "backup_dir": str(bak_dir),
        "tri_sync_res": tri_sync_res,
        "sourced_sessions": f"{sourced_sessions}/{len(target_sessions)}",
        "failed_sessions_count": len(failed_sessions),
        "reconciliation_exact_match": report["reconciliation"]["exact_match"],
        "after_metrics": after_metrics,
        "runtime_seed": report["runtime_seed"],
        "preflight_horizons": preflight_horizons,
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
