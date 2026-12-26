#!/usr/bin/env python3
"""
scripts/dry_run_part_a_readiness.py

Reproducible Part A Verified Historical Data Readiness Dry-Run on a disposable DB.
- Never modifies data/market_lab.db, data/cloud_seed_snapshot.json.gz,
  data/pit_warehouse_manifest.json, or data/archive/bhavcopy_15y.milz.
- Clones data/market_lab.db via sqlite3.Connection.backup into /tmp/parta_dry_run/.
- Ingests cached official NSE Bhavcopy zips (data/raw/bhavcopies/2026) via
  NSEArchiveFetcher.parse_bhavcopy + upsert_ohlcv_records_with_stats.
- Recomputes quant_factors_daily via VectorizedFactorCalculator.compute_for_all_parallel.
- Exports a disposable candidate snapshot via export_cloud_snapshot, tests
  cold-start hydrate_from_snapshot + MUTABLE_USER_TABLES preservation, and runs
  train_and_package_champions.run_and_verify() preflight on both the candidate
  snapshot and the disposable full DB.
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
from src.storage.cloud_snapshot import export_cloud_snapshot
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


def _collect_db_metrics(conn: sqlite3.Connection) -> Dict[str, Any]:
    rf = sql_verified_research_filter("o")
    prov_rows = conn.execute(
        """
        SELECT COALESCE(provenance_class, ''), COALESCE(data_status, ''), COALESCE(source, ''),
               COUNT(*), COUNT(DISTINCT symbol), MIN(trading_date), MAX(trading_date)
        FROM ohlcv_daily
        GROUP BY provenance_class, data_status, source
        ORDER BY COUNT(*) DESC
        """
    ).fetchall()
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
        "ohlcv_by_provenance": [
            {
                "provenance_class": r[0],
                "data_status": r[1],
                "source": r[2],
                "rows": int(r[3]),
                "symbols": int(r[4]),
                "min_date": r[5],
                "max_date": r[6],
            }
            for r in prov_rows
        ],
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

    work_dir = Path("/tmp/parta_dry_run")
    if work_dir.exists():
        shutil.rmtree(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    disp_db_path = work_dir / "market_lab_parta.db"

    # 1. Consistent read-only backup of data/market_lab.db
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
    with disp_db.connection_scope(read_only=True) as conn:
        before_metrics = _collect_db_metrics(conn)
        active_eq_syms = [
            r[0]
            for r in conn.execute(
                "SELECT symbol FROM securities_master WHERE is_active = 1 AND instrument_type = 'EQ' ORDER BY symbol"
            ).fetchall()
        ]
    active_set = set(active_eq_syms)

    # 2. Ingest cached official NSE bhavcopy zips from data/raw/bhavcopies/2026
    fetcher = NSEArchiveFetcher(cache_dir=Path("data/raw/bhavcopies"), timeout=5)
    zip_paths = sorted(Path("data/raw/bhavcopies/2026").rglob("*.zip"))
    parsed_total = 0
    upsert_stats = {"inserted_or_updated": 0, "skipped_invalid": 0, "quarantined": 0, "blocked_official": 0}
    all_bars: List[Dict[str, Any]] = []
    for zp in zip_paths:
        bars = fetcher.parse_bhavcopy(zp, universe_symbols=active_set)
        parsed_total += len(bars)
        all_bars.extend(bars)

    if all_bars:
        with disp_db.write_transaction() as conn:
            st = upsert_ohlcv_records_with_stats(
                conn,
                all_bars,
                default_source="NSE_BHAVCOPY_ARCHIVE",
                auto_adjust=False,
            )
            upsert_stats = st

    # 3. Recompute quant_factors_daily for active EQ symbols
    calc = VectorizedFactorCalculator(disp_db)
    factor_res = calc.compute_for_all_parallel(symbols=active_eq_syms)

    with disp_db.connection_scope(read_only=True) as conn:
        after_metrics = _collect_db_metrics(conn)

    # 4. Export disposable candidate snapshot & check <4.5 MB target
    cand_snap_path = str(work_dir / "cloud_seed_candidate.json.gz")
    export_cloud_snapshot(disp_db, output_path=cand_snap_path, max_ohlcv_days=120)
    cand_snap_bytes = Path(cand_snap_path).stat().st_size

    # 5. Test cold-start hydration + MUTABLE_USER_TABLES preservation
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
    hydrated_ok = hydrate_from_snapshot(cold_db, snapshot_path=cand_snap_path)
    with cold_db.connection_scope(read_only=True) as conn:
        cold_acct_cnt = conn.execute("SELECT COUNT(*) FROM portfolio_accounts WHERE account_id='test_acct'").fetchone()[0]
        cold_wl_cnt = conn.execute("SELECT COUNT(*) FROM user_watchlists WHERE symbol='RELIANCE'").fetchone()[0]
        cold_metrics = _collect_db_metrics(conn)

    # 6. Run ML preflight on (a) candidate snapshot runner DB and (b) disposable full DB
    snap_ml_db = str(work_dir / "ml_runner_from_cand_snap.db")
    snap_ml_models = str(work_dir / "models_from_cand_snap")
    ml_snap_manifest = run_and_verify(
        db_path=snap_ml_db,
        models_dir=snap_ml_models,
        horizons=[5, 20, 60],
        snapshot_path=cand_snap_path,
    )

    full_ml_models = str(work_dir / "models_from_full_parta")
    ml_full_manifest = run_and_verify(
        db_path=str(disp_db_path),
        models_dir=full_ml_models,
        horizons=[5, 20, 60],
        snapshot_path=None,
    )

    hashes_after = {str(p): _sha256(p) for p in PROTECTED_FILES}
    protected_intact = hashes_before == hashes_after

    report = {
        "duration_sec": round(time.time() - t0, 2),
        "protected_files_intact": protected_intact,
        "hashes_before": hashes_before,
        "hashes_after": hashes_after,
        "active_eq_universe_count": len(active_eq_syms),
        "cached_2026_bhavcopy_zips": len(zip_paths),
        "parsed_official_bars": parsed_total,
        "upsert_stats": upsert_stats,
        "factor_recompute": factor_res,
        "before_metrics": before_metrics,
        "after_metrics": after_metrics,
        "candidate_snapshot": {
            "path": cand_snap_path,
            "size_bytes": cand_snap_bytes,
            "size_mib": round(cand_snap_bytes / (1024 * 1024), 3),
            "under_4_5_mb_target": cand_snap_bytes < int(4.5 * 1024 * 1024),
        },
        "cold_start_hydration": {
            "hydrated_ok": hydrated_ok,
            "preserved_portfolio_account": bool(cold_acct_cnt == 1),
            "preserved_user_watchlist": bool(cold_wl_cnt == 1),
            "hydrated_db_metrics": cold_metrics,
        },
        "ml_preflight_candidate_snapshot": {
            "status": ml_snap_manifest.get("status"),
            "reason": ml_snap_manifest.get("reason"),
            "data_provenance": ml_snap_manifest.get("data_provenance"),
            "horizons": ml_snap_manifest.get("horizons"),
        },
        "ml_preflight_full_disposable_db": {
            "status": ml_full_manifest.get("status"),
            "reason": ml_full_manifest.get("reason"),
            "data_provenance": ml_full_manifest.get("data_provenance"),
            "horizons": ml_full_manifest.get("horizons"),
        },
    }
    out_json = work_dir / "parta_dry_run_report.json"
    out_json.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps({
        "duration_sec": report["duration_sec"],
        "protected_files_intact": protected_intact,
        "parsed_official_bars": parsed_total,
        "upsert_stats": upsert_stats,
        "before_res_ohlcv": before_metrics["research_eligible_ohlcv"],
        "after_res_ohlcv": after_metrics["research_eligible_ohlcv"],
        "before_res_factors": before_metrics["quant_factors_research_eligible"],
        "after_res_factors": after_metrics["quant_factors_research_eligible"],
        "after_lookbacks": after_metrics["pure_official_lookbacks"],
        "cand_snap_mib": report["candidate_snapshot"]["size_mib"],
        "cold_start_preserved": (cold_acct_cnt == 1 and cold_wl_cnt == 1),
        "ml_cand_snap": report["ml_preflight_candidate_snapshot"]["status"] + ":" + str(report["ml_preflight_candidate_snapshot"].get("reason")),
        "ml_full_db": report["ml_preflight_full_disposable_db"]["status"] + ":" + str(report["ml_preflight_full_disposable_db"].get("reason")),
    }, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
