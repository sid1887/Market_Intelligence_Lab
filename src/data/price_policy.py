"""
Canonical Market Data Source, Price Basis, Settlement & Eligibility Policy (Phase 1).
Implements ADR-0002, ADR-0003, ADR-0005, and ADR-0012 in a single validation layer.
"""
from __future__ import annotations

import datetime
import json
import math
import sqlite3
from typing import Any, Dict, Iterable, List, Optional

OFFICIAL_EXCHANGE_SOURCES = frozenset({
    "NSE_BHAVCOPY_ARCHIVE",
    "nse_bhavcopy",
    "nse_mcp",
    "cm_udiff",
    "nse_mcp_alias_zomato",
    "cm_udiff_alias_zomato",
})

VENDOR_SOURCES = frozenset({
    "yfinance",
    "yfinance_backfill",
    "YFINANCE_DYNAMIC_BACKFILL",
    "yfinance_reconciled",
    "yfinance_expander",
    "yfinance_daemon",
    "exchange_eod",  # Historical mislabeled yfinance writer; mapped to VENDOR_OBSERVED unless proven official
})


def sql_verified_research_filter(alias: str = "", eligibility_col: str = "is_eligible_for_backtest") -> str:
    """
    Canonical SQL WHERE predicate for backtests, regime/conformal calibration, and ML training.
    Excludes synthetic rows, VENDOR_ADJUSTED rows, unverified vendor rows,
    non-EQ series, contaminated legacy rows, and out-of-bounds pre-listing/post-delisting rows
    (listing_date <= trading_date <= delisting_date, allowing NULL delisting_date).
    """
    p = f"{alias}." if alias else ""
    outer_sym = f"{alias}.symbol" if alias else "ohlcv_daily.symbol"
    outer_dt = f"{alias}.trading_date" if alias else "ohlcv_daily.trading_date"
    return (
        f"{p}series = 'EQ' "
        f"AND COALESCE({p}is_synthetic, 0) = 0 "
        f"AND COALESCE({p}{eligibility_col}, 1) = 1 "
        f"AND COALESCE({p}price_basis, 'RAW_EXCHANGE') = 'RAW_EXCHANGE' "
        f"AND COALESCE({p}provenance_class, '') = 'EXCHANGE_OFFICIAL' "
        f"AND COALESCE({p}data_status, '') IN ('final_settled', 'VERIFIED') "
        f"AND LOWER(COALESCE({p}source, '')) NOT LIKE '%yfinance%' "
        f"AND COALESCE({p}source, '') NOT IN ('exchange_eod', 'INTERNAL_SYNC') "
        f"AND EXISTS ("
        f"SELECT 1 FROM securities_master sm "
        f"WHERE sm.symbol = {outer_sym} "
        f"AND (sm.listing_date IS NULL OR sm.listing_date = '' OR {outer_dt} >= sm.listing_date) "
        f"AND (sm.delisting_date IS NULL OR sm.delisting_date = '' OR {outer_dt} <= sm.delisting_date)"
        f")"
    )


def sql_verified_live_analytics_filter(alias: str = "") -> str:
    """
    Canonical SQL WHERE predicate for live analytics, factors, screener, forecasting,
    and feedback evaluation. Permits only explicit canonical official/vendor sources
    with matching provenance_class, RAW_EXCHANGE basis, valid data_status,
    is_synthetic = 0, and is_eligible_for_live_analytics = 1 (NULL fails closed).
    """
    p = f"{alias}." if alias else ""
    official_sql = ", ".join(f"'{s}'" for s in sorted(OFFICIAL_EXCHANGE_SOURCES))
    vendor_sql = ", ".join(f"'{s}'" for s in sorted(VENDOR_SOURCES - {"exchange_eod"}))
    return (
        f"{p}series = 'EQ' "
        f"AND COALESCE({p}is_synthetic, 0) = 0 "
        f"AND {p}is_eligible_for_live_analytics = 1 "
        f"AND COALESCE({p}price_basis, '') = 'RAW_EXCHANGE' "
        f"AND ("
        f"  (COALESCE({p}source, '') IN ({official_sql}) "
        f"   AND COALESCE({p}provenance_class, '') = 'EXCHANGE_OFFICIAL' "
        f"   AND COALESCE({p}data_status, '') IN ('final_settled', 'VERIFIED')) "
        f"  OR "
        f"  (COALESCE({p}source, '') IN ({vendor_sql}) "
        f"   AND COALESCE({p}provenance_class, '') = 'VENDOR_OBSERVED' "
        f"   AND COALESCE({p}data_status, '') = 'provisional_vendor')"
        f")"
    )


def sql_verified_research_lookback_filter(
    alias: str = "o",
    factor_alias: Optional[str] = "q",
    eligibility_col: str = "is_eligible_for_backtest",
    lookback_sessions: int = 21,
    require_min_official_for_ret20: bool = False,
) -> str:
    """
    Ensures both the factor date row AND its historical lookback window (up to `lookback_sessions`
    live-analytics bars <= trading_date) satisfy `sql_verified_research_filter`.
    Prevents mixed-provenance factors (e.g. 20 VENDOR_OBSERVED bars + 1 EXCHANGE_OFFICIAL latest bar)
    from entering ML training or backtesting.
    """
    p = f"{alias}." if alias else ""
    qp = f"{factor_alias}." if factor_alias else ""
    n = max(1, int(lookback_sessions))
    base_filter = sql_verified_research_filter(alias=alias, eligibility_col=eligibility_col)
    live_lb_filter = sql_verified_live_analytics_filter(alias="o_lb")
    research_lb_filter = sql_verified_research_filter(alias="lb", eligibility_col=eligibility_col)
    research_cnt_filter = sql_verified_research_filter(alias="o_cnt", eligibility_col=eligibility_col)

    no_provisional_in_lb = (
        f"NOT EXISTS ("
        f"SELECT 1 FROM ("
        f"SELECT o_lb.symbol, o_lb.trading_date, o_lb.series, o_lb.is_synthetic, "
        f"o_lb.{eligibility_col}, o_lb.price_basis, o_lb.provenance_class, o_lb.data_status, o_lb.source "
        f"FROM ohlcv_daily o_lb "
        f"WHERE o_lb.symbol = {p}symbol "
        f"AND o_lb.trading_date <= {p}trading_date "
        f"AND {live_lb_filter} "
        f"ORDER BY o_lb.trading_date DESC "
        f"LIMIT {n}"
        f") lb "
        f"WHERE NOT ({research_lb_filter})"
        f")"
    )
    if factor_alias and require_min_official_for_ret20:
        ret20_guard = (
            f"AND ({qp}ret_20d IS NULL OR ("
            f"SELECT COUNT(*) FROM ("
            f"SELECT 1 FROM ohlcv_daily o_cnt "
            f"WHERE o_cnt.symbol = {p}symbol "
            f"AND o_cnt.trading_date <= {p}trading_date "
            f"AND {research_cnt_filter} "
            f"ORDER BY o_cnt.trading_date DESC "
            f"LIMIT {n}"
            f")) >= {n})"
        )
        return f"({base_filter} AND {no_provisional_in_lb} {ret20_guard})"
    return f"({base_filter} AND {no_provisional_in_lb})"


def sql_has_pure_official_lookback(
    alias: str = "o",
    eligibility_col: str = "is_eligible_for_training",
    sessions: int = 200,
) -> str:
    """
    Returns a SQL boolean expression that is TRUE only when at least `sessions`
    research-eligible official bars exist up to `{alias}.trading_date` AND there are
    zero provisional/non-research bars in that trailing `sessions` live-analytics window.
    """
    p = f"{alias}." if alias else ""
    n = max(1, int(sessions))
    live_lb_filter = sql_verified_live_analytics_filter(alias="o_lb2")
    research_lb_filter = sql_verified_research_filter(alias="lb2", eligibility_col=eligibility_col)
    research_cnt_filter = sql_verified_research_filter(alias="o_cnt2", eligibility_col=eligibility_col)
    return (
        f"(("
        f"SELECT COUNT(*) FROM ("
        f"SELECT 1 FROM ohlcv_daily o_cnt2 "
        f"WHERE o_cnt2.symbol = {p}symbol "
        f"AND o_cnt2.trading_date <= {p}trading_date "
        f"AND {research_cnt_filter} "
        f"ORDER BY o_cnt2.trading_date DESC "
        f"LIMIT {n}"
        f")) >= {n} "
        f"AND NOT EXISTS ("
        f"SELECT 1 FROM ("
        f"SELECT o_lb2.symbol, o_lb2.trading_date, o_lb2.series, o_lb2.is_synthetic, "
        f"o_lb2.{eligibility_col}, o_lb2.price_basis, o_lb2.provenance_class, o_lb2.data_status, o_lb2.source "
        f"FROM ohlcv_daily o_lb2 "
        f"WHERE o_lb2.symbol = {p}symbol "
        f"AND o_lb2.trading_date <= {p}trading_date "
        f"AND {live_lb_filter} "
        f"ORDER BY o_lb2.trading_date DESC "
        f"LIMIT {n}"
        f") lb2 "
        f"WHERE NOT ({research_lb_filter})"
        f"))"
    )


def is_valid_ohlcv(
    open_p: Optional[float],
    high_p: Optional[float],
    low_p: Optional[float],
    close_p: Optional[float],
    volume: Optional[float] = None,
) -> bool:
    """Checks finite OHLCV values and basic price/volume invariants."""
    if open_p is None or high_p is None or low_p is None or close_p is None:
        return False
    try:
        o, h, l, c = float(open_p), float(high_p), float(low_p), float(close_p)
    except (TypeError, ValueError):
        return False
    if not (math.isfinite(o) and math.isfinite(h) and math.isfinite(l) and math.isfinite(c)):
        return False
    if o <= 0 or h <= 0 or l <= 0 or c <= 0:
        return False
    if h < max(o, c) or l > min(o, c) or h < l:
        return False
    if volume is not None:
        try:
            v = float(volume)
        except (TypeError, ValueError):
            return False
        if not math.isfinite(v) or v < 0:
            return False
    return True


def classify_ohlcv_record(
    source: str,
    *,
    auto_adjust: bool = False,
    is_synthetic: int = 0,
    data_status: Optional[str] = None,
    provenance_class: Optional[str] = None,
    open_p: Optional[float] = None,
    high_p: Optional[float] = None,
    low_p: Optional[float] = None,
    close_p: Optional[float] = None,
    volume: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Returns canonical provenance, basis, settlement status, synthetic flag,
    and purpose-specific eligibility flags for an OHLCV observation.
    """
    src = (source or "").strip() or "unknown"
    src_lower = src.lower()

    if int(is_synthetic or 0) == 1 or "synthetic" in src_lower or src_lower in {
        "offline_multi_regime_generator",
        "watchlist_backfill_24m",
        "dynamic_ingestion_24m",
    }:
        return {
            "source": src,
            "provenance_class": "SYNTHETIC_TEST",
            "price_basis": "SYNTHETIC",
            "data_status": "QUARANTINED",
            "is_synthetic": 1,
            "is_eligible_for_live_analytics": 0,
            "is_eligible_for_backtest": 0,
            "is_eligible_for_training": 0,
        }

    if (data_status or "").upper() == "QUARANTINED" or (provenance_class or "").upper() == "QUARANTINED":
        return {
            "source": src,
            "provenance_class": "QUARANTINED",
            "price_basis": "VENDOR_ADJUSTED" if auto_adjust else "RAW_EXCHANGE",
            "data_status": "QUARANTINED",
            "is_synthetic": 0,
            "is_eligible_for_live_analytics": 0,
            "is_eligible_for_backtest": 0,
            "is_eligible_for_training": 0,
        }

    if not is_valid_ohlcv(open_p, high_p, low_p, close_p, volume):
        return {
            "source": src,
            "provenance_class": "QUARANTINED",
            "price_basis": "VENDOR_ADJUSTED" if auto_adjust else "RAW_EXCHANGE",
            "data_status": "QUARANTINED",
            "is_synthetic": 0,
            "is_eligible_for_live_analytics": 0,
            "is_eligible_for_backtest": 0,
            "is_eligible_for_training": 0,
        }

    if src in OFFICIAL_EXCHANGE_SOURCES and not auto_adjust:
        return {
            "source": src,
            "provenance_class": "EXCHANGE_OFFICIAL",
            "price_basis": "RAW_EXCHANGE",
            "data_status": "final_settled",
            "is_synthetic": 0,
            "is_eligible_for_live_analytics": 1,
            "is_eligible_for_backtest": 1,
            "is_eligible_for_training": 1,
        }

    if auto_adjust:
        return {
            "source": src,
            "provenance_class": "VENDOR_ADJUSTED",
            "price_basis": "VENDOR_ADJUSTED",
            "data_status": "provisional_vendor",
            "is_synthetic": 0,
            "is_eligible_for_live_analytics": 0,
            "is_eligible_for_backtest": 0,
            "is_eligible_for_training": 0,
        }

    normalized_src = "yfinance_expander" if src == "exchange_eod" else src
    return {
        "source": normalized_src,
        "provenance_class": "VENDOR_OBSERVED",
        "price_basis": "RAW_EXCHANGE",
        "data_status": "provisional_vendor",
        "is_synthetic": 0,
        "is_eligible_for_live_analytics": 1,
        "is_eligible_for_backtest": 0,
        "is_eligible_for_training": 0,
    }


QUARANTINE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS quarantined_ohlcv_observations (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    symbol TEXT NOT NULL,
    trading_date TEXT NOT NULL,
    series TEXT NOT NULL DEFAULT 'EQ',
    source TEXT NOT NULL,
    reason TEXT NOT NULL,
    open REAL,
    high REAL,
    low REAL,
    close REAL,
    volume REAL,
    raw_payload_json TEXT,
    created_at TEXT NOT NULL
);
"""


UPSERT_OHLCV_POLICY_SQL = """
INSERT INTO ohlcv_daily (
    symbol, trading_date, series, open, high, low, close, ltp, prev_close,
    volume, turnover, delivery_qty, trades_count,
    source, retrieval_timestamp, data_status, provenance_class, price_basis,
    is_synthetic, is_eligible_for_live_analytics, is_eligible_for_backtest, is_eligible_for_training
) VALUES (
    :symbol, :trading_date, :series, :open, :high, :low, :close, :ltp, :prev_close,
    :volume, :turnover, :delivery_qty, :trades_count,
    :source, :retrieval_timestamp, :data_status, :provenance_class, :price_basis,
    :is_synthetic, :is_eligible_for_live_analytics, :is_eligible_for_backtest, :is_eligible_for_training
)
ON CONFLICT(symbol, trading_date, series) DO UPDATE SET
    open = excluded.open,
    high = excluded.high,
    low = excluded.low,
    close = excluded.close,
    ltp = COALESCE(excluded.ltp, ohlcv_daily.ltp),
    prev_close = COALESCE(excluded.prev_close, ohlcv_daily.prev_close),
    volume = excluded.volume,
    turnover = COALESCE(excluded.turnover, ohlcv_daily.turnover),
    delivery_qty = COALESCE(excluded.delivery_qty, ohlcv_daily.delivery_qty),
    trades_count = COALESCE(excluded.trades_count, ohlcv_daily.trades_count),
    source = excluded.source,
    retrieval_timestamp = excluded.retrieval_timestamp,
    data_status = excluded.data_status,
    provenance_class = excluded.provenance_class,
    price_basis = excluded.price_basis,
    is_synthetic = excluded.is_synthetic,
    is_eligible_for_live_analytics = excluded.is_eligible_for_live_analytics,
    is_eligible_for_backtest = excluded.is_eligible_for_backtest,
    is_eligible_for_training = excluded.is_eligible_for_training
WHERE
    COALESCE(ohlcv_daily.provenance_class, '') != 'EXCHANGE_OFFICIAL'
    OR (
        excluded.provenance_class = 'EXCHANGE_OFFICIAL'
        AND excluded.data_status != 'QUARANTINED'
        AND excluded.is_synthetic = 0
    );
"""


def upsert_ohlcv_records_with_stats(
    conn: sqlite3.Connection,
    records: Iterable[Dict[str, Any]],
    *,
    default_source: str = "yfinance",
    auto_adjust: bool = False,
) -> Dict[str, int]:
    """
    Validates, classifies, and atomically upserts OHLCV records into ohlcv_daily.
    Quarantined/invalid observations are preserved in quarantined_ohlcv_observations
    and NEVER overwrite or quarantine an existing EXCHANGE_OFFICIAL bar.
    Returns exact counts: attempted, inserted_or_updated, ignored_by_conflict, quarantined.
    """
    now_ts = datetime.datetime.now(datetime.timezone.utc).isoformat()
    payload: List[Dict[str, Any]] = []
    quarantine_rows: List[tuple] = []
    conn.execute(QUARANTINE_TABLE_SQL)

    for rec in records:
        src = rec.get("source") or default_source
        sym = rec["symbol"]
        td = rec["trading_date"]
        series = rec.get("series") or "EQ"
        policy = classify_ohlcv_record(
            src,
            auto_adjust=bool(rec.get("auto_adjust", auto_adjust)),
            is_synthetic=int(rec.get("is_synthetic", 0) or 0),
            data_status=rec.get("data_status"),
            provenance_class=rec.get("provenance_class"),
            open_p=rec.get("open"),
            high_p=rec.get("high"),
            low_p=rec.get("low"),
            close_p=rec.get("close"),
            volume=rec.get("volume"),
        )
        row_dict = {
            "symbol": sym,
            "trading_date": td,
            "series": series,
            "open": rec.get("open"),
            "high": rec.get("high"),
            "low": rec.get("low"),
            "close": rec.get("close"),
            "ltp": rec.get("ltp", rec.get("close")),
            "prev_close": rec.get("prev_close"),
            "volume": rec.get("volume"),
            "turnover": rec.get("turnover"),
            "delivery_qty": rec.get("delivery_qty"),
            "trades_count": rec.get("trades_count"),
            "retrieval_timestamp": rec.get("retrieval_timestamp") or now_ts,
            **policy,
        }

        if policy["data_status"] == "QUARANTINED" or policy["is_synthetic"] == 1:
            existing = conn.execute(
                "SELECT provenance_class FROM ohlcv_daily WHERE symbol = ? AND trading_date = ? AND series = ?",
                (sym, td, series),
            ).fetchone()
            existing_prov = existing[0] if existing else None
            reason = (
                "QUARANTINED_BAR_BLOCKED_OVER_EXCHANGE_OFFICIAL"
                if existing_prov == "EXCHANGE_OFFICIAL"
                else "QUARANTINED_OR_INVALID_OBSERVATION"
            )
            quarantine_rows.append((
                sym, td, series, policy["source"], reason,
                rec.get("open") if isinstance(rec.get("open"), (int, float)) and math.isfinite(rec.get("open")) else None,
                rec.get("high") if isinstance(rec.get("high"), (int, float)) and math.isfinite(rec.get("high")) else None,
                rec.get("low") if isinstance(rec.get("low"), (int, float)) and math.isfinite(rec.get("low")) else None,
                rec.get("close") if isinstance(rec.get("close"), (int, float)) and math.isfinite(rec.get("close")) else None,
                rec.get("volume") if isinstance(rec.get("volume"), (int, float)) and math.isfinite(rec.get("volume")) else None,
                json.dumps(row_dict, default=str), now_ts,
            ))
            # Never insert or overwrite ohlcv_daily with non-finite/invalid OHLCV or over EXCHANGE_OFFICIAL
            if existing_prov == "EXCHANGE_OFFICIAL" or not is_valid_ohlcv(
                rec.get("open"), rec.get("high"), rec.get("low"), rec.get("close"), rec.get("volume")
            ):
                continue

        payload.append(row_dict)

    if quarantine_rows:
        conn.executemany(
            """
            INSERT INTO quarantined_ohlcv_observations (
                symbol, trading_date, series, source, reason,
                open, high, low, close, volume, raw_payload_json, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            quarantine_rows,
        )

    inserted_or_updated = 0
    if payload:
        before_changes = conn.total_changes
        conn.executemany(UPSERT_OHLCV_POLICY_SQL, payload)
        inserted_or_updated = max(0, conn.total_changes - before_changes)

    return {
        "attempted": len(payload),
        "inserted_or_updated": inserted_or_updated,
        "ignored_by_conflict": max(0, len(payload) - inserted_or_updated),
        "quarantined": len(quarantine_rows),
    }


def upsert_ohlcv_records(
    conn: sqlite3.Connection,
    records: Iterable[Dict[str, Any]],
    *,
    default_source: str = "yfinance",
    auto_adjust: bool = False,
) -> int:
    """Returns actual inserted/updated row count (distinguishing rows ignored by conflict)."""
    return upsert_ohlcv_records_with_stats(
        conn, records, default_source=default_source, auto_adjust=auto_adjust
    )["inserted_or_updated"]


def load_verified_milz_panel(
    milz_path: Any,
    db_path: Any,
    *,
    symbol: Optional[str] = None,
) -> "Any":
    """
    Fail-closed verified .milz archive loader for research, calibration, display, and factor scripts.
    Returns only rows whose (symbol, trading_date, open, high, low, close, volume)
    match a verified EXCHANGE_OFFICIAL RAW_EXCHANGE row in ohlcv_daily.
    Returns an empty DataFrame if DB verification fails or yields zero verified rows.
    """
    import os
    import numpy as np
    import pandas as pd
    from pathlib import Path
    from src.storage.compression_engine import MilzArchiveEngine

    if not milz_path or not os.path.exists(str(milz_path)):
        return pd.DataFrame()
    db_p = Path(str(db_path))
    if not db_p.exists():
        return pd.DataFrame()

    tr_filter = sql_verified_research_filter(eligibility_col="is_eligible_for_training")
    sym_norm = symbol.strip().upper() if symbol else None
    try:
        conn = sqlite3.connect(f"file:{db_p.resolve()}?mode=ro", uri=True)
        try:
            if sym_norm:
                rows = conn.execute(
                    f"SELECT symbol, trading_date, open, high, low, close, volume FROM ohlcv_daily WHERE symbol = ? AND {tr_filter}",
                    (sym_norm,),
                ).fetchall()
            else:
                rows = conn.execute(
                    f"SELECT symbol, trading_date, open, high, low, close, volume FROM ohlcv_daily WHERE {tr_filter}"
                ).fetchall()
        finally:
            conn.close()
    except Exception:
        return pd.DataFrame()

    if not rows:
        return pd.DataFrame()

    verified = {
        (str(r[0]), str(r[1])): (float(r[2]), float(r[3]), float(r[4]), float(r[5]), int(r[6]) if r[6] is not None else None)
        for r in rows
    }

    eng = MilzArchiveEngine(milz_path)
    panel = eng.load_symbol_history(sym_norm) if sym_norm else eng.read_all()
    if panel.empty:
        return panel

    panel = panel.copy()
    panel["trading_date"] = panel["trading_date"].astype(str)
    keep_mask = []
    for s, d, ao, ah, al, ac, avol in zip(
        panel["symbol"], panel["trading_date"],
        panel["open"], panel["high"], panel["low"], panel["close"], panel["volume"],
    ):
        ref = verified.get((str(s), str(d)))
        if ref is None:
            keep_mask.append(False)
            continue
        vo, vh, vl, vc, vvol = ref
        if not (math.isfinite(float(ao)) and math.isfinite(float(ah)) and math.isfinite(float(al)) and math.isfinite(float(ac))):
            keep_mask.append(False)
            continue
        if vvol is None or int(avol) != vvol:
            keep_mask.append(False)
            continue
        ok = (
            abs(float(ao) - vo) <= max(0.01, 2.0 * float(np.spacing(np.float32(vo))))
            and abs(float(ah) - vh) <= max(0.01, 2.0 * float(np.spacing(np.float32(vh))))
            and abs(float(al) - vl) <= max(0.01, 2.0 * float(np.spacing(np.float32(vl))))
            and abs(float(ac) - vc) <= max(0.01, 2.0 * float(np.spacing(np.float32(vc))))
        )
        keep_mask.append(ok)
    return panel[keep_mask].reset_index(drop=True)
