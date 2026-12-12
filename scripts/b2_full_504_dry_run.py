#!/usr/bin/env python3
"""
scripts/b2_full_504_dry_run.py
Full 504-session (2024-11-28 .. 2026-12-09) read-only archive availability & parse dry-run.
Strictly opens data/market_lab.db in read-only URI mode (?mode=ro) and writes cache only to /tmp/b2_dry_run_cache.
"""
from __future__ import annotations

import csv
import datetime
import io
import json
import shutil
import sqlite3
import zipfile
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, Dict, List, Set, Tuple

from src.data.nse_archive_fetcher import NSEArchiveFetcher
from src.data.price_policy import sql_verified_research_filter
from src.quant.calendar import is_trading_session

DUPLICATE_ALIASES = {
    "AMARAJABAT", "CENTURYTEX", "ICICIPRULI", "INDMART",
    "L&TFH", "TATAMOTORS", "TVSHMOTOR", "ZOMATO",
}
REIT_RR_SYMBOLS = {"BAGMANE", "BIRET"}
BE_T2T_SYMBOLS = {
    "AFFORDABLE", "ARVEE", "BALAXI", "BALKRISHNA", "BANKA",
    "BLUECHIP", "BNALTD", "DCI", "DIGJAMLMTD", "FLEXITUFF",
    "GLOBAL", "GOYALALUM", "HALEOSLABS", "HARDWYN", "MOREPENLAB",
}


def run_dry_run(
    db_path: str = "data/market_lab.db",
    out_path: str = "reports/b2_full_504_dry_run.json",
) -> Dict[str, Any]:
    conn = sqlite3.connect(f"file:{Path(db_path).resolve()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    try:
        res_filter = sql_verified_research_filter(eligibility_col="is_eligible_for_training")
        sec_rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT symbol, is_active, instrument_type, listing_date, delisting_date
                FROM securities_master
                WHERE is_active = 1 AND instrument_type = 'EQ'
                ORDER BY symbol ASC
                """
            ).fetchall()
        ]
        product_eligible = [
            r for r in sec_rows
            if r["symbol"] not in REIT_RR_SYMBOLS
            and r["symbol"] not in DUPLICATE_ALIASES
            and r["symbol"] not in BE_T2T_SYMBOLS
        ]
        eligible_syms = {r["symbol"] for r in product_eligible}

        ver_dates_by_sym: Dict[str, Set[str]] = defaultdict(set)
        for r in conn.execute(f"SELECT symbol, trading_date FROM ohlcv_daily WHERE {res_filter}").fetchall():
            if r[0] in eligible_syms:
                ver_dates_by_sym[r[0]].add(r[1])

        # Authoritative 504 sessions
        d_cur = datetime.date(2024, 11, 28)
        d_end = datetime.date(2026, 12, 9)
        sessions: List[str] = []
        while d_cur <= d_end:
            ds = d_cur.isoformat()
            ok, _ = is_trading_session(ds)
            if ok:
                sessions.append(ds)
            d_cur += datetime.timedelta(days=1)

        # Exact per-symbol missing sessions bounded by listing_date / delisting_date
        per_sym_missing_count: Dict[str, int] = {}
        missing_by_date: Dict[str, Set[str]] = defaultdict(set)
        for r in product_eligible:
            sym = r["symbol"]
            eff_start = max("2024-11-28", r["listing_date"]) if r["listing_date"] else "2024-11-28"
            eff_end = min("2026-12-09", r["delisting_date"]) if r["delisting_date"] else "2026-12-09"
            exp = {d for d in sessions if eff_start <= d <= eff_end}
            miss = exp - ver_dates_by_sym.get(sym, set())
            per_sym_missing_count[sym] = len(miss)
            for d in miss:
                missing_by_date[d].add(sym)

        total_bounded_missing_symbol_sessions = sum(per_sym_missing_count.values())
    finally:
        conn.close()

    # Prepare isolated cache in /tmp/b2_dry_run_cache seeded from local caches
    cache_dir = Path("/tmp/b2_dry_run_cache")
    if not cache_dir.exists():
        shutil.copytree("data/raw/bhavcopies", cache_dir)
        proof_dec = Path("/tmp/b2_disposable_proof/bhavcopies/2026")
        if proof_dec.exists():
            for p in proof_dec.rglob("*"):
                if p.is_file():
                    rel = p.relative_to("/tmp/b2_disposable_proof/bhavcopies")
                    dest = cache_dir / rel
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    if not dest.exists():
                        shutil.copy2(p, dest)

    fetcher = NSEArchiveFetcher(cache_dir=cache_dir, timeout=8)
    source_counts: Counter = Counter()
    failure_reasons: Counter = Counter()
    per_session_summary: List[Dict[str, Any]] = []
    expected_recoverable_upserts = 0
    sourced_sessions = 0
    failed_sessions = 0

    # Full 504-session tracking for classifying ALL unrecovered pairs
    parsed_eq_by_date: Dict[str, Set[str]] = {}
    other_series_by_date: Dict[str, Dict[str, str]] = {}
    all_seen_by_date: Dict[str, Set[str]] = {}
    parser_excluded_by_date: Dict[str, Dict[str, str]] = {}
    sym_first_seen: Dict[str, str] = {}
    sym_last_seen: Dict[str, str] = {}

    def _scan_raw_archive(z_path: Path, target_syms: Set[str]) -> Tuple[Dict[str, str], Set[str]]:
        other_srs: Dict[str, str] = {}
        all_target_seen: Set[str] = set()
        raw_text = ""
        if z_path.suffix.lower() == ".zip":
            with zipfile.ZipFile(z_path, "r") as zf:
                csv_names = [n for n in zf.namelist() if n.lower().endswith(".csv")]
                if csv_names:
                    raw_text = zf.read(csv_names[0]).decode("utf-8", errors="replace")
        else:
            raw_text = z_path.read_text(encoding="utf-8", errors="replace")
        if not raw_text:
            return other_srs, all_target_seen
        reader = csv.reader(io.StringIO(raw_text))
        try:
            headers = [h.strip() for h in next(reader)]
        except StopIteration:
            return other_srs, all_target_seen
        is_udiff = "TckrSymb" in headers
        sym_col = "TckrSymb" if is_udiff else ("SYMBOL" if "SYMBOL" in headers else ("Symbol" if "Symbol" in headers else None))
        srs_col = "SctySrs" if is_udiff else ("SERIES" if "SERIES" in headers else ("Series" if "Series" in headers else None))
        if not sym_col or not srs_col or sym_col not in headers or srs_col not in headers:
            return other_srs, all_target_seen
        s_idx = headers.index(sym_col)
        r_idx = headers.index(srs_col)
        for row in reader:
            if len(row) <= max(s_idx, r_idx):
                continue
            sym = row[s_idx].strip()
            if sym in target_syms or sym == "LTM":
                srs = row[r_idx].strip()
                all_target_seen.add(sym)
                if srs != "EQ" and sym not in other_srs:
                    other_srs[sym] = srs
        return other_srs, all_target_seen

    scan_syms = eligible_syms | {"LTM"}
    for idx, dt_str in enumerate(sessions, 1):
        d_obj = datetime.date.fromisoformat(dt_str)
        z_path = fetcher.fetch_daily_bhavcopy(d_obj)
        meta = dict(fetcher.last_fetch_meta)
        if z_path is not None and Path(z_path).exists():
            parsed = fetcher.parse_bhavcopy(z_path, universe_symbols=eligible_syms)
            parsed_syms = {r["symbol"] for r in parsed}
            parsed_eq_by_date[dt_str] = parsed_syms
            other_srs, all_seen = _scan_raw_archive(Path(z_path), scan_syms)
            other_series_by_date[dt_str] = other_srs
            all_seen_by_date[dt_str] = all_seen
            for s in parsed_syms | (all_seen & eligible_syms):
                if s not in sym_first_seen or dt_str < sym_first_seen[s]:
                    sym_first_seen[s] = dt_str
                if s not in sym_last_seen or dt_str > sym_last_seen[s]:
                    sym_last_seen[s] = dt_str
            # Detect EQ rows excluded by parse_bhavcopy (e.g. non-positive price/volume)
            eq_excluded = (all_seen & eligible_syms) - parsed_syms - set(other_srs.keys())
            if eq_excluded:
                parser_excluded_by_date[dt_str] = {s: "PARSER_EXCLUDED_EQ" for s in eq_excluded}
            needed_on_day = missing_by_date.get(dt_str, set())
            recoverable_on_day = len(parsed_syms & needed_on_day)
            expected_recoverable_upserts += recoverable_on_day
            sourced_sessions += 1
            src_id = meta.get("source_id") or "UNKNOWN"
            source_counts[src_id] += 1
            per_session_summary.append({
                "date": dt_str,
                "source_id": src_id,
                "from_cache": bool(meta.get("from_cache")),
                "parsed_eligible_eq_count": len(parsed_syms),
                "expected_upserts_for_missing_rows": recoverable_on_day,
                "failure_reason": None,
            })
        else:
            parsed_eq_by_date[dt_str] = set()
            other_series_by_date[dt_str] = {}
            failed_sessions += 1
            reason = meta.get("failure_reason") or "UNAVAILABLE"
            failure_reasons[reason] += 1
            per_session_summary.append({
                "date": dt_str,
                "source_id": None,
                "from_cache": False,
                "parsed_eligible_eq_count": 0,
                "expected_upserts_for_missing_rows": 0,
                "failure_reason": reason,
            })
        if idx % 100 == 0 or idx == len(sessions):
            print(f"[DRY-RUN] {idx}/{len(sessions)} sessions | sourced={sourced_sessions} failed={failed_sessions} upserts={expected_recoverable_upserts}", flush=True)

    # Classify ALL unrecovered bounded symbol-session pairs across all 504 sessions
    unrecovered_reason_counts: Counter = Counter()
    unrecovered_by_symbol: Counter = Counter()
    non_eq_series_breakdown: Counter = Counter()
    listing_map = {r["symbol"]: r["listing_date"] for r in product_eligible}
    delisting_map = {r["symbol"]: r["delisting_date"] for r in product_eligible}

    for dt_str, needed_syms in missing_by_date.items():
        parsed_syms = parsed_eq_by_date.get(dt_str, set())
        unrec_syms = needed_syms - parsed_syms
        other_srs = other_series_by_date.get(dt_str, {})
        all_seen = all_seen_by_date.get(dt_str, set())
        excluded_map = parser_excluded_by_date.get(dt_str, {})
        for sym in unrec_syms:
            unrecovered_by_symbol[sym] += 1
            if sym in excluded_map:
                unrecovered_reason_counts["PARSER_EXCLUDED_EQ"] += 1
            elif sym in other_srs:
                srs = other_srs[sym]
                unrecovered_reason_counts["OTHER_SERIES_POLICY_EXCLUSION"] += 1
                non_eq_series_breakdown[srs] += 1
            elif sym == "LTIM" and ("LTM" in all_seen or dt_str > sym_last_seen.get("LTIM", "")):
                unrecovered_reason_counts["RENAMED_OR_POST_MIGRATION_LTIM_TO_LTM"] += 1
            elif sym not in sym_first_seen:
                unrecovered_reason_counts["UNRESOLVED_NEVER_OBSERVED_IN_504_ARCHIVES"] += 1
            elif listing_map.get(sym) is None and dt_str < sym_first_seen[sym]:
                unrecovered_reason_counts["BEFORE_FIRST_OBSERVED_ARCHIVE_BAR_NULL_LISTING_DATE"] += 1
            elif delisting_map.get(sym) is None and dt_str > sym_last_seen[sym]:
                unrecovered_reason_counts["UNRESOLVED_POST_LAST_OBSERVED_NULL_DELISTING"] += 1
            else:
                unrecovered_reason_counts["UNRESOLVED_ABSENT_WITHIN_OBSERVED_SPAN"] += 1

    total_unrecovered = sum(unrecovered_reason_counts.values())

    report = {
        "product_eligible_eq_universe": len(eligible_syms),
        "total_authoritative_sessions": len(sessions),
        "total_bounded_missing_symbol_sessions": total_bounded_missing_symbol_sessions,
        "sourced_sessions": sourced_sessions,
        "failed_sessions": failed_sessions,
        "expected_recoverable_upserts_from_sourced_sessions": expected_recoverable_upserts,
        "total_unrecovered_symbol_sessions": total_unrecovered,
        "unrecovered_reason_counts": dict(unrecovered_reason_counts),
        "non_eq_series_breakdown": dict(non_eq_series_breakdown),
        "top_20_unrecovered_symbols": unrecovered_by_symbol.most_common(20),
        "source_id_counts": dict(source_counts),
        "failure_reason_counts": dict(failure_reasons),
        "per_session_summary": per_session_summary,
    }
    Path(out_path).write_text(json.dumps(report, indent=2), encoding="utf-8")
    return {k: v for k, v in report.items() if k != "per_session_summary"}


if __name__ == "__main__":
    summary = run_dry_run()
    print(json.dumps(summary, indent=2))
