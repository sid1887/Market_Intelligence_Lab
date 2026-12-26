#!/usr/bin/env python3
"""
scripts/dry_run_part_a_readiness.py

Reproducible Part A Verified Historical Data Readiness Dry-Run on a disposable DB.
- Never modifies data/market_lab.db, data/cloud_seed_snapshot.json.gz,
  data/pit_warehouse_manifest.json, or data/archive/bhavcopy_15y.milz.
- Inventories all cached official NSE Bhavcopy zips in data/raw/bhavcopies/,
  ingests 2024 + 2026 official zips into a disposable clone of data/market_lab.db,
  reconciles exact input/inserted/updated/unchanged/quarantined counts, and
  measures 21/50/61/200-session pure official lookbacks.
- Separately exports:
  (1) Runtime seed (< 4.5 MB, max_ohlcv_days=45, max_factor_days=10) and verifies
      cold-start hydration + MUTABLE_USER_TABLES preservation.
  (2) Research snapshot (export_research_snapshot) and runs real 5D/20D/60D
      WalkForwardMLTrainer preflight & evaluation on a fresh hydrated runner DB.
"""
from __future__ import annotations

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

from scripts.train_and_package_champions import run_and_verify
from src.data.nse_archive_fetcher import NSEArchiveFetcher
from src.data.price_policy import (
    sql_has_pure_official_lookback,
    sql_verified_research_filter,
    upsert_ohlcv_records_with_stats,
)
from src.quant.factor_calculator import VectorizedFactorCalculator
from src.storage.cloud_snapshot import export_cloud_snapshot, export_research_snapshot
from src.storage.database import DatabaseManager
from src.storage.hydration import hydrate_from_snapshot

PROTECTED_FILES = [
    Path("data/market_lab.db"),
    Path("data/cloud_seed_snapshot.json.gz"),
    Path("data/pit_warehouse_manifest.json"),
    Path("data/archive/bhavcopy_15y.milz"),
]


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _inventory_cached_bhavcopies(base_dir: Path) -> Dict[str, Any]:
    by_year: Dict[str, Dict[str, Any]] = {}
    total_zips = 0
    for y_dir in sorted(p for p in base_dir.iterdir() if p.is_dir()):
        zips = sorted(y_dir.rglob("*.zip"))
        total_zips += len(zips)
        by_year[y_dir.name] = {
            "zip_count": len(zips),
            "first_file": zips[0].name if zips else None,
            "last_file": zips[-1].name if zips else None,
        }
    return {"total_zips": total_zips, "by_year": by_year}


def _collect_db_metrics(conn: sqlite3.Connection) -> Dict[str, Any]:
    rf = sql_verified_research_filter("o")
    res_ohlcv = conn.execute(
        f"SELECT COUNT(*), COUNT(DISTINCT symbol), MIN(trading_date), MAX(trading_date) FROM ohlcv_daily o WHERE {rf}"
    ).fetchone()
    fac_total = conn.execute(
        "SELECT COUNT(*), COUNT(DISTINCT symbol), MIN(trading_date), MAX(trading_date) FROM quant_factors_daily"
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
        "quant_factors_total": {
            "rows": int(fac_total[0] or 0),
            "symbols": int(fac_total[1] or 0),
            "min_date": fac_total[2],
            "max_date": fac_total[3],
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
    t0 = time.time()
    hashes_before = {str(p): _sha256(p) for p in PROTECTED_FILES}
    bhav_inventory = _inventory_cached_bhavcopies(Path("data/raw/bhavcopies"))

    work_dir = Path("/tmp/parta_dry_run")
    if work_dir.exists():
        shutil.rmtree(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    disp_db_path = work_dir / "market_lab_parta.db"

    src = sqlite3.connect("file:data/market_lab.db?mode=ro", uri=True)
    try:
        dst = sqlite3.connect(str(disp_db_path))
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()

    disp_db = DatabaseManager(str(disp_db_path))
    rf = sql_verified_research_filter("o")
    with disp_db.connection_scope(read_only=True) as conn:
        before_metrics = _collect_db_metrics(conn)
        active_eq_syms = [
            r[0]
            for r in conn.execute(
                "SELECT symbol FROM securities_master WHERE is_active = 1 AND instrument_type = 'EQ' ORDER BY symbol"
            ).fetchall()
        ]
        pre_official_keys = {
            (r[0], r[1])
            for r in conn.execute(
                f"SELECT o.symbol, o.trading_date FROM ohlcv_daily o WHERE {rf}"
            ).fetchall()
        }
        pri_dates_2024_plus = {
            r[0]
            for r in conn.execute(
                "SELECT DISTINCT trading_date FROM index_daily WHERE index_name='NIFTY 50' AND COALESCE(index_type,'PRI')='PRI' AND trading_date >= '2024-01-01'"
            ).fetchall()
        }
    active_set = set(active_eq_syms)

    # Ingest 2024 + 2026 cached official NSE bhavcopy zips
    fetcher = NSEArchiveFetcher(cache_dir=Path("data/raw/bhavcopies"), timeout=5)
    zip_paths = sorted(
        list(Path("data/raw/bhavcopies/2024").rglob("*.zip"))
        + list(Path("data/raw/bhavcopies/2026").rglob("*.zip"))
    )
    all_bars: List[Dict[str, Any]] = []
    ingested_dates = set()
    for zp in zip_paths:
        bars = fetcher.parse_bhavcopy(zp, universe_symbols=active_set)
        for b in bars:
            ingested_dates.add(b["trading_date"])
        all_bars.extend(bars)

    dedup_map: Dict[tuple, Dict[str, Any]] = {}
    for b in all_bars:
        dedup_map[(b["symbol"], b["trading_date"])] = b
    duplicate_in_input = len(all_bars) - len(dedup_map)
    input_keys = set(dedup_map.keys())
    new_official_keys = input_keys - pre_official_keys
    updated_official_keys = input_keys & pre_official_keys
    untouched_official_keys = pre_official_keys - input_keys

    upsert_stats = {"attempted": 0, "inserted_or_updated": 0, "ignored_by_conflict": 0, "quarantined": 0}
    if all_bars:
        with disp_db.write_transaction() as conn:
            upsert_stats = upsert_ohlcv_records_with_stats(
                conn,
                list(dedup_map.values()),
                default_source="NSE_BHAVCOPY_ARCHIVE",
                auto_adjust=False,
            )

    calc = VectorizedFactorCalculator(disp_db)
    factor_res = calc.compute_for_all_parallel(symbols=active_eq_syms)

    with disp_db.connection_scope(read_only=True) as conn:
        after_metrics = _collect_db_metrics(conn)

    missing_pri_sessions = sorted(pri_dates_2024_plus - ingested_dates)

    # Batch 3A: Runtime seed (< 4.5 MB, 45d OHLCV, 10d factors)
    runtime_snap_path = str(work_dir / "cloud_seed_runtime_candidate.json.gz")
    export_cloud_snapshot(disp_db, output_path=runtime_snap_path, max_ohlcv_days=45, max_factor_days=10)
    runtime_snap_bytes = Path(runtime_snap_path).stat().st_size

    cold_db_path = work_dir / "cold_start_hydrated.db"
    cold_db = DatabaseManager(str(cold_db_path))
    with cold_db.write_transaction() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO portfolio_accounts (account_id, cash_balance, total_nav, updated_at, initial_capital, net_capital_deployed) "
            "VALUES ('test_acct', 100000.0, 100000.0, '2026-12-26T00:00:00Z', 100000.0, 0.0)"
        )
        conn.execute(
            "INSERT OR REPLACE INTO user_watchlists (symbol, company_name, sector, added_date, notes) "
            "VALUES ('RELIANCE', 'Reliance Industries', 'Energy', '2026-12-26', 'dry-run preservation check')"
        )
    hydrated_ok = hydrate_from_snapshot(cold_db, snapshot_path=runtime_snap_path)
    with cold_db.connection_scope(read_only=True) as conn:
        cold_acct_cnt = conn.execute("SELECT COUNT(*) FROM portfolio_accounts WHERE account_id='test_acct'").fetchone()[0]
        cold_wl_cnt = conn.execute("SELECT COUNT(*) FROM user_watchlists WHERE symbol='RELIANCE'").fetchone()[0]
        cold_ffd_cnt = conn.execute("SELECT COUNT(*) FROM fundamental_factors_daily").fetchone()[0]
        cold_metrics = _collect_db_metrics(conn)

    # Batch 3B & 4: Research snapshot + real 5D/20D/60D evaluation on a clean hydrated runner DB
    research_snap_path = str(work_dir / "cloud_research_candidate.json.gz")
    export_research_snapshot(disp_db, output_path=research_snap_path, max_ohlcv_days=750, max_factor_days=500)
    research_snap_bytes = Path(research_snap_path).stat().st_size

    research_runner_db = str(work_dir / "ml_runner_from_research_snap.db")
    research_models_dir = str(work_dir / "models_from_research_snap")
    ml_research_manifest = run_and_verify(
        db_path=research_runner_db,
        models_dir=research_models_dir,
        horizons=[5, 20, 60],
        research_snapshot_path=research_snap_path,
    )
    summary_file = Path(research_models_dir) / "walkforward_tournament_summary.json"
    tournament_summary = json.loads(summary_file.read_text(encoding="utf-8")) if summary_file.exists() else {}

    hashes_after = {str(p): _sha256(p) for p in PROTECTED_FILES}
    protected_intact = hashes_before == hashes_after

    reconciliation = {
        "before_research_eligible": len(pre_official_keys),
        "input_parsed_raw": len(all_bars),
        "duplicate_in_input": duplicate_in_input,
        "input_unique_keys": len(input_keys),
        "inserted_new_keys": len(new_official_keys),
        "updated_existing_official_keys": len(updated_official_keys),
        "untouched_preexisting_official_keys": len(untouched_official_keys),
        "upsert_stats": upsert_stats,
        "expected_final_research_eligible": len(pre_official_keys) + len(new_official_keys),
        "actual_final_research_eligible": after_metrics["research_eligible_ohlcv"]["rows"],
        "exact_match": (len(pre_official_keys) + len(new_official_keys)) == after_metrics["research_eligible_ohlcv"]["rows"],
    }

    report = {
        "duration_sec": round(time.time() - t0, 2),
        "protected_files_intact": protected_intact,
        "bhavcopy_inventory": bhav_inventory,
        "ingested_zip_count": len(zip_paths),
        "ingested_date_min": min(ingested_dates) if ingested_dates else None,
        "ingested_date_max": max(ingested_dates) if ingested_dates else None,
        "missing_pri_sessions_2024_plus_count": len(missing_pri_sessions),
        "missing_pri_sessions_first_5": missing_pri_sessions[:5],
        "missing_pri_sessions_last_5": missing_pri_sessions[-5:],
        "reconciliation": reconciliation,
        "factor_recompute": factor_res,
        "before_metrics": before_metrics,
        "after_metrics": after_metrics,
        "runtime_seed_candidate": {
            "path": runtime_snap_path,
            "size_bytes": runtime_snap_bytes,
            "size_mib": round(runtime_snap_bytes / (1024 * 1024), 3),
            "under_4_5_mb_target": runtime_snap_bytes < int(4.5 * 1024 * 1024),
            "hydrated_ok": hydrated_ok,
            "preserved_portfolio_account": bool(cold_acct_cnt == 1),
            "preserved_user_watchlist": bool(cold_wl_cnt == 1),
            "hydrated_fundamental_factors_count": int(cold_ffd_cnt),
            "hydrated_db_metrics": cold_metrics,
        },
        "research_snapshot_candidate": {
            "path": research_snap_path,
            "size_bytes": research_snap_bytes,
            "size_mib": round(research_snap_bytes / (1024 * 1024), 3),
        },
        "ml_preflight_and_eval_research_snapshot": {
            "status": ml_research_manifest.get("status"),
            "reason": ml_research_manifest.get("reason"),
            "tournament_status": ml_research_manifest.get("tournament_status"),
            "data_provenance": ml_research_manifest.get("data_provenance"),
            "horizons": ml_research_manifest.get("horizons"),
            "tournament_summary": tournament_summary,
        },
    }
    (work_dir / "parta_dry_run_report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps({
        "duration_sec": report["duration_sec"],
        "protected_files_intact": protected_intact,
        "reconciliation_exact_match": reconciliation["exact_match"],
        "before_res_ohlcv": before_metrics["research_eligible_ohlcv"],
        "after_res_ohlcv": after_metrics["research_eligible_ohlcv"],
        "after_lookbacks": after_metrics["pure_official_lookbacks"],
        "missing_pri_sessions_2024_plus_count": len(missing_pri_sessions),
        "runtime_seed_mib": report["runtime_seed_candidate"]["size_mib"],
        "runtime_seed_under_4_5_mb": report["runtime_seed_candidate"]["under_4_5_mb_target"],
        "research_snap_mib": report["research_snapshot_candidate"]["size_mib"],
        "ml_research_status": ml_research_manifest.get("status"),
        "ml_research_horizons": ml_research_manifest.get("horizons"),
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
