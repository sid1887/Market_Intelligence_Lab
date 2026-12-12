#!/usr/bin/env python3
"""
scripts/b2_disposable_backfill_proof.py
Disposable-database proof for Phase B2 verified market-coverage & TRI recovery.
- Never modifies data/market_lab.db or data/cloud_seed_snapshot.json.gz.
- Uses SQLite's online backup API (conn.backup) + PRAGMA integrity_check + SHA-256 before/after.
- Tests a reproducibly selected, stratified 20-symbol sample across cached Nov 2026 sessions
  AND post-2026-11-20 sessions (recording exact unavailable dates/symbols).
- Verifies source OHLCV, canonical provenance, same-date recomputed factors, and explicit CA fixtures.
- Separately proves NIFTY 50 TRI recovery via IndexClient through the latest settled session.
"""
from __future__ import annotations

import datetime
import hashlib
import json
import random
import shutil
import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Set

import pandas as pd

from src.client.index_client import IndexClient
from src.data.corporate_actions import CorporateActionsManager
from src.data.nse_archive_fetcher import NSEArchiveFetcher
from src.data.price_policy import sql_verified_research_filter, upsert_ohlcv_records
from src.quant.factor_calculator import VectorizedFactorCalculator
from src.storage.database import DatabaseManager


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def run_disposable_proof(
    prod_db_path: str = "data/market_lab.db",
    manifest_path: str = "reports/b2_coverage_gap_manifest.json",
    out_path: str = "reports/b2_disposable_backfill_proof.json",
) -> Dict[str, Any]:
    prod_path = Path(prod_db_path).resolve()
    prod_sha_before = _sha256_file(prod_path)

    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    recoverable = [s for s in manifest["symbols"] if s["partition"] == "officially_recoverable"]
    vendor_pool = sorted(s["symbol"] for s in recoverable if s["exclusion_reason"] == "VENDOR_ADJUSTED_EXCLUDED_NO_OFFICIAL")
    stale_pool = sorted(s["symbol"] for s in recoverable if s["exclusion_reason"] == "STALE_OFFICIAL_SESSION")

    rng = random.Random(42)
    sample_vendor = sorted(rng.sample(vendor_pool, min(10, len(vendor_pool))))
    sample_stale = sorted(rng.sample(stale_pool, min(10, len(stale_pool))))
    sample_syms = sample_vendor + sample_stale
    sample_set = set(sample_syms)

    disp_dir = Path("/tmp/b2_disposable_proof")
    if disp_dir.exists():
        shutil.rmtree(disp_dir)
    disp_dir.mkdir(parents=True, exist_ok=True)
    disp_db_path = disp_dir / "market_lab.db"
    bhav_cache_copy = disp_dir / "bhavcopies"
    shutil.copytree("data/raw/bhavcopies", bhav_cache_copy)

    # Consistent SQLite backup API copy from read-only production DB
    src_conn = sqlite3.connect(f"file:{prod_path}?mode=ro", uri=True)
    try:
        prod_integrity = src_conn.execute("PRAGMA integrity_check").fetchone()[0]
        dst_conn = sqlite3.connect(str(disp_db_path))
        try:
            src_conn.backup(dst_conn)
            disp_integrity_before = dst_conn.execute("PRAGMA integrity_check").fetchone()[0]
            # Collect expected NIFTY 50 PRI sessions from 2026-11-02 onward
            latest_market_session = manifest["summary"]["latest_market_session"]
            nov_dec_sessions = [
                r[0]
                for r in dst_conn.execute(
                    """
                    SELECT DISTINCT trading_date
                    FROM index_daily
                    WHERE index_name = 'NIFTY 50' AND COALESCE(index_type, 'PRI') = 'PRI'
                      AND trading_date >= '2026-11-02' AND trading_date <= ?
                    ORDER BY trading_date ASC
                    """,
                    (latest_market_session,),
                ).fetchall()
            ]
            pri_post_tri_sessions = [
                r[0]
                for r in dst_conn.execute(
                    """
                    SELECT DISTINCT trading_date
                    FROM index_daily
                    WHERE index_name = 'NIFTY 50' AND COALESCE(index_type, 'PRI') = 'PRI'
                      AND trading_date > '2026-10-23' AND trading_date <= ?
                    ORDER BY trading_date ASC
                    """,
                    (latest_market_session,),
                ).fetchall()
            ]
        finally:
            dst_conn.close()
    finally:
        src_conn.close()

    disp_db = DatabaseManager(str(disp_db_path))
    res_filter = sql_verified_research_filter(alias="o", eligibility_col="is_eligible_for_training")

    def _snapshot_metrics() -> Dict[str, Any]:
        with disp_db.get_connection() as conn:
            overall_nov20 = conn.execute(
                f"""
                SELECT COUNT(DISTINCT o.symbol)
                FROM ohlcv_daily o
                JOIN securities_master sm ON o.symbol = sm.symbol
                WHERE sm.is_active = 1 AND sm.instrument_type = 'EQ'
                  AND o.trading_date = '2026-11-20'
                  AND {res_filter}
                """
            ).fetchone()[0]
            overall_latest = conn.execute(
                f"""
                SELECT COUNT(DISTINCT o.symbol)
                FROM ohlcv_daily o
                JOIN securities_master sm ON o.symbol = sm.symbol
                WHERE sm.is_active = 1 AND sm.instrument_type = 'EQ'
                  AND o.trading_date = ?
                  AND {res_filter}
                """,
                (latest_market_session,),
            ).fetchone()[0]
            per_sym = {}
            for sym in sample_syms:
                row = conn.execute(
                    f"""
                    SELECT COUNT(*) AS ver_rows, MIN(o.trading_date) AS min_dt, MAX(o.trading_date) AS max_dt
                    FROM ohlcv_daily o
                    WHERE o.symbol = ? AND {res_filter}
                    """,
                    (sym,),
                ).fetchone()
                fac = conn.execute(
                    """
                    SELECT COUNT(*) AS fac_rows, MAX(trading_date) AS fac_max_dt
                    FROM quant_factors_daily
                    WHERE symbol = ? AND COALESCE(is_orphaned, 0) = 0
                    """,
                    (sym,),
                ).fetchone()
                per_sym[sym] = {
                    "verified_research_rows": int(row["ver_rows"] or 0),
                    "verified_min_date": row["min_dt"],
                    "verified_max_date": row["max_dt"],
                    "factor_rows": int(fac["fac_rows"] or 0),
                    "factor_max_date": fac["fac_max_dt"],
                }
        return {
            "active_eq_verified_at_2026_11_20": int(overall_nov20),
            "active_eq_verified_at_latest_session": int(overall_latest),
            "per_symbol": per_sym,
        }

    before = _snapshot_metrics()

    # 1. Fetch/parse official NSE bhavcopy archives for 2026-11-02 .. latest_market_session
    fetcher = NSEArchiveFetcher(cache_dir=bhav_cache_copy, timeout=10)
    source_bars_by_key: Dict[tuple, Dict[str, Any]] = {}
    bars_to_upsert: List[Dict[str, Any]] = []
    sourced_dates: List[str] = []
    unsourced_dates: List[Dict[str, Any]] = []
    missing_symbol_dates: List[Dict[str, str]] = []
    per_date_audit: List[Dict[str, Any]] = []
    latest_archive_path = None

    for dt_str in nov_dec_sessions:
        d_obj = datetime.datetime.strptime(dt_str, "%Y-%m-%d").date()
        z_path = fetcher.fetch_daily_bhavcopy(d_obj)
        meta = dict(fetcher.last_fetch_meta)
        if z_path is None or not Path(z_path).exists():
            entry = {
                **meta,
                "parsed_row_count": 0,
            }
            per_date_audit.append(entry)
            unsourced_dates.append(entry)
            continue
        if dt_str == latest_market_session:
            latest_archive_path = Path(z_path)
        parsed = fetcher.parse_bhavcopy(z_path, universe_symbols=sample_set)
        sourced_dates.append(dt_str)
        per_date_audit.append({
            **meta,
            "parsed_row_count": len(parsed),
        })
        found_syms = {rec["symbol"] for rec in parsed}
        for missing_sym in sorted(sample_set - found_syms):
            missing_symbol_dates.append({"date": dt_str, "symbol": missing_sym})
        for rec in parsed:
            source_bars_by_key[(rec["symbol"], rec["trading_date"])] = rec
            bars_to_upsert.append(rec)

    with disp_db.get_connection() as conn:
        upserted_count = upsert_ohlcv_records(
            conn,
            bars_to_upsert,
            default_source="NSE_BHAVCOPY_ARCHIVE",
            auto_adjust=False,
        )

    calc = VectorizedFactorCalculator(disp_db)
    factor_recompute_counts: Dict[str, int] = {}
    for sym in sample_syms:
        factor_recompute_counts[sym] = int(calc.compute_for_symbol(sym))

    after = _snapshot_metrics()

    # 2. Verify source OHLCV, provenance, and same-date recomputed factors
    mismatches = []
    invariant_failures = []
    factor_same_date_failures = []
    with disp_db.get_connection() as conn:
        for (sym, dt), src in source_bars_by_key.items():
            row = conn.execute(
                """
                SELECT open, high, low, close, volume, provenance_class, price_basis, data_status, is_synthetic
                FROM ohlcv_daily
                WHERE symbol = ? AND trading_date = ?
                """,
                (sym, dt),
            ).fetchone()
            if not row:
                mismatches.append({"symbol": sym, "date": dt, "error": "MISSING_ROW"})
                continue
            for fld in ("open", "high", "low", "close", "volume"):
                if abs(float(row[fld]) - float(src[fld])) > 1e-4:
                    mismatches.append({"symbol": sym, "date": dt, "field": fld, "db": row[fld], "src": src[fld]})
            if not (float(row["high"]) >= max(float(row["open"]), float(row["close"])) and float(row["low"]) <= min(float(row["open"]), float(row["close"]))):
                invariant_failures.append({"symbol": sym, "date": dt, "error": "OHLC_BOUND_VIOLATION"})
            if row["provenance_class"] != "EXCHANGE_OFFICIAL" or row["price_basis"] != "RAW_EXCHANGE" or int(row["is_synthetic"] or 0) != 0:
                invariant_failures.append({"symbol": sym, "date": dt, "error": "PROVENANCE_MISMATCH"})

            fac_row = conn.execute(
                """
                SELECT close_cache, is_orphaned
                FROM quant_factors_daily
                WHERE symbol = ? AND trading_date = ?
                """,
                (sym, dt),
            ).fetchone()
            if not fac_row or int(fac_row["is_orphaned"] or 0) != 0 or abs(float(fac_row["close_cache"]) - float(row["close"])) > 1e-4:
                factor_same_date_failures.append({"symbol": sym, "date": dt, "error": "FACTOR_SAME_DATE_MISMATCH"})

    # 3. Explicit corporate-action fixture verification in disposable DB (2:1 SPLIT + 5% DIVIDEND)
    ca_sym = sample_syms[0]
    with disp_db.get_connection() as conn:
        ca_df = pd.read_sql_query(
            """
            SELECT symbol, trading_date, open, high, low, close, volume
            FROM ohlcv_daily
            WHERE symbol = ? AND trading_date >= '2026-11-02' AND trading_date <= '2026-11-20'
            ORDER BY trading_date ASC
            """,
            conn,
            params=(ca_sym,),
        )
        ca_dates = ca_df["trading_date"].tolist()
        split_ex = ca_dates[min(4, len(ca_dates) - 1)]
        div_ex = ca_dates[min(9, len(ca_dates) - 1)]
        # Simulate an unadjusted 2:1 split drop on split_ex in ca_df so CorporateActionsManager
        # recognizes the raw drop on ex_date (avoiding its anti-double-adjustment skip).
        split_mask = ca_df["trading_date"] >= split_ex
        for pcol in ("open", "high", "low", "close"):
            ca_df.loc[split_mask, pcol] = ca_df.loc[split_mask, pcol].astype(float) * 0.5
        conn.execute(
            """
            INSERT OR REPLACE INTO corporate_action_adjustments (
                action_id, symbol, ex_date, record_date, action_type, action_category,
                ratio_from, ratio_to, split_multiplier, is_applied, source, created_at
            ) VALUES (?, ?, ?, ?, 'SPLIT', 'CAPITAL_ACTION', 1.0, 2.0, 0.5, 1, 'TEST_FIXTURE', '2026-12-09T00:00:00Z')
            """,
            (f"b2-split-{ca_sym}", ca_sym, split_ex, split_ex),
        )
        conn.execute(
            """
            INSERT OR REPLACE INTO corporate_action_adjustments (
                action_id, symbol, ex_date, record_date, action_type, action_category,
                ratio_from, ratio_to, split_multiplier, is_applied, source, created_at
            ) VALUES (?, ?, ?, ?, 'DIVIDEND', 'DIVIDEND', 1.0, 0.95, 0.95, 1, 'TEST_FIXTURE', '2026-12-09T00:00:00Z')
            """,
            (f"b2-div-{ca_sym}", ca_sym, div_ex, div_ex),
        )
        conn.commit()

    adj_df = CorporateActionsManager(disp_db).apply_adjustments_to_ohlcv(ca_df, include_dividends=True)
    pre_split_row = adj_df[adj_df["trading_date"] < split_ex].iloc[0]
    mid_row = adj_df[(adj_df["trading_date"] >= split_ex) & (adj_df["trading_date"] < div_ex)].iloc[0]
    post_div_row = adj_df[adj_df["trading_date"] >= div_ex].iloc[0]
    ca_fixture_checks = {
        "symbol": ca_sym,
        "split_ex_date": split_ex,
        "div_ex_date": div_ex,
        "pre_split_expected_mult": 0.475,
        "pre_split_actual_ratio": round(float(pre_split_row["adj_close"]) / float(pre_split_row["close"]), 6),
        "mid_expected_mult": 0.95,
        "mid_actual_ratio": round(float(mid_row["adj_close"]) / float(mid_row["close"]), 6),
        "post_div_expected_mult": 1.0,
        "post_div_actual_ratio": round(float(post_div_row["adj_close"]) / float(post_div_row["close"]), 6),
    }
    ca_fixture_checks["all_exact_match"] = (
        abs(ca_fixture_checks["pre_split_actual_ratio"] - 0.475) < 1e-5
        and abs(ca_fixture_checks["mid_actual_ratio"] - 0.95) < 1e-5
        and abs(ca_fixture_checks["post_div_actual_ratio"] - 1.0) < 1e-5
    )

    # 4. Separate NIFTY 50 TRI recovery proof via IndexClient in disposable DB
    tri_proof: Dict[str, Any] = {
        "expected_post_2026_10_23_sessions": len(pri_post_tri_sessions),
        "target_window": {"start": "2026-10-24", "end": latest_market_session},
    }
    try:
        idx_client = IndexClient(disp_db, raw_dir=str(disp_dir / "raw_indices"))
        tri_records, tri_raw_path, tri_raw_cnt = idx_client.fetch_historical_tri(
            index_name="Nifty 50",
            start_date_iso="2026-10-24",
            end_date_iso=latest_market_session,
        )
        tri_upserted = disp_db.upsert_index_daily(tri_records)
        with disp_db.get_connection() as conn:
            tri_rows = conn.execute(
                """
                SELECT trading_date, open, high, low, close, source, index_type
                FROM index_daily
                WHERE index_name = 'NIFTY 50' AND index_type = 'TRI'
                ORDER BY trading_date ASC
                """
            ).fetchall()
            tri_dates_after = [r["trading_date"] for r in tri_rows]
            null_ohlc_ok = all(
                r["open"] is None and r["high"] is None and r["low"] is None and float(r["close"] or 0) > 0
                for r in tri_rows if r["trading_date"] >= "2026-10-24"
            )
            missing_tri_dates = sorted(set(pri_post_tri_sessions) - set(tri_dates_after))
        tri_proof.update({
            "status": "SUCCEEDED",
            "raw_items": int(tri_raw_cnt),
            "upserted_rows": int(tri_upserted),
            "tri_min_date": tri_dates_after[0] if tri_dates_after else None,
            "tri_max_date": tri_dates_after[-1] if tri_dates_after else None,
            "tri_total_rows": len(tri_dates_after),
            "null_ohlc_and_positive_close_ok": null_ohlc_ok,
            "missing_tri_dates_vs_pri": missing_tri_dates,
            "raw_backup_path": tri_raw_path,
        })
    except Exception as tri_err:
        tri_proof.update({
            "status": "FAILED",
            "error": str(tri_err),
        })

    # 5. Universe-wide repair feasibility dry-run across all 1,148 officially_recoverable symbols
    from src.quant.calendar import is_trading_session
    all_active_eq = {s["symbol"] for s in manifest["symbols"] if s["is_active"] and s["instrument_type"] == "EQ"}
    all_recoverable = {s["symbol"] for s in manifest["symbols"] if s["partition"] == "officially_recoverable"}
    latest_univ_found: Set[str] = set()
    if latest_archive_path and latest_archive_path.exists():
        latest_univ_bars = fetcher.parse_bhavcopy(latest_archive_path, universe_symbols=all_active_eq)
        latest_univ_found = {r["symbol"] for r in latest_univ_bars}

    # Check cache coverage across all authoritative sessions (2024-11-28 .. latest_market_session)
    d_cur = datetime.date.fromisoformat(manifest["summary"]["calendar_reconciliation"]["window_min"])
    d_end = datetime.date.fromisoformat(latest_market_session)
    cached_sessions = 0
    uncached_sessions = 0
    while d_cur <= d_end:
        ds = d_cur.isoformat()
        is_sess, _ = is_trading_session(ds)
        if is_sess:
            cands = fetcher.get_candidate_sources(d_cur)
            dest_dir = bhav_cache_copy / str(d_cur.year) / f"{d_cur.month:02d}"
            found_cached = any((dest_dir / c["filename"]).exists() and (dest_dir / c["filename"]).stat().st_size > 100 for c in cands)
            if found_cached:
                cached_sessions += 1
            else:
                uncached_sessions += 1
        d_cur += datetime.timedelta(days=1)

    universe_feasibility = {
        "active_eq_universe": len(all_active_eq),
        "officially_recoverable_symbols": len(all_recoverable),
        "latest_session_date": latest_market_session,
        "latest_session_active_eq_present_in_archive": len(latest_univ_found),
        "latest_session_recoverable_present_in_archive": len(latest_univ_found & all_recoverable),
        "latest_session_active_eq_missing_from_archive": sorted(all_active_eq - latest_univ_found)[:25],
        "latest_session_active_eq_missing_count": len(all_active_eq - latest_univ_found),
        "latest_session_achievable_pct": round((len(latest_univ_found) / len(all_active_eq)) * 100.0, 2) if all_active_eq else 0.0,
        "full_history_sessions": cached_sessions + uncached_sessions,
        "cached_sessions_available_locally": cached_sessions,
        "uncached_sessions_requiring_live_download": uncached_sessions,
        "rate_limit_and_runtime_note": (
            f"{uncached_sessions} uncached sessions require live NSE/BSE archive HTTP fetches "
            "(subject to HTTP 403/429 backoff; ~1-3s/session = ~6-18 min if unblocked)."
        ),
    }

    with disp_db.get_connection() as conn:
        disp_integrity_after = conn.execute("PRAGMA integrity_check").fetchone()[0]

    prod_sha_after = _sha256_file(prod_path)

    report = {
        "disposable_db_path": str(disp_db_path),
        "integrity_and_hashes": {
            "prod_db_sha256_before": prod_sha_before,
            "prod_db_sha256_after": prod_sha_after,
            "prod_db_untouched": prod_sha_before == prod_sha_after,
            "prod_pragma_integrity_check": prod_integrity,
            "disposable_pragma_integrity_before": disp_integrity_before,
            "disposable_pragma_integrity_after": disp_integrity_after,
        },
        "stratified_sample": {
            "vendor_adjusted_excluded_sample": sample_vendor,
            "stale_official_sample": sample_stale,
            "seed": 42,
        },
        "archive_sourcing": {
            "expected_sessions_nov2_to_latest": len(nov_dec_sessions),
            "sourced_dates_count": len(sourced_dates),
            "sourced_date_range": {"min": sourced_dates[0] if sourced_dates else None, "max": sourced_dates[-1] if sourced_dates else None},
            "unsourced_dates": unsourced_dates,
            "missing_symbol_dates_count": len(missing_symbol_dates),
            "missing_symbol_dates": missing_symbol_dates[:30],
            "per_date_audit": per_date_audit,
        },
        "universe_repair_feasibility_dry_run": universe_feasibility,
        "source_bars_parsed": len(bars_to_upsert),
        "canonical_upserted_rows": int(upserted_count),
        "factor_recompute_counts": factor_recompute_counts,
        "before": before,
        "after": after,
        "verification": {
            "source_bar_mismatches": mismatches,
            "invariant_failures": invariant_failures,
            "factor_same_date_failures": factor_same_date_failures,
            "corporate_action_fixture_checks": ca_fixture_checks,
        },
        "nifty_50_tri_recovery_proof": tri_proof,
    }
    out_file = Path(out_path)
    out_file.parent.mkdir(parents=True, exist_ok=True)
    out_file.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


if __name__ == "__main__":
    res = run_disposable_proof()
    print(json.dumps(res, indent=2))
