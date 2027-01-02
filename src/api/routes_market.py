"""
Market Intelligence Lab — Market & Stocks API Router (Milestones B6.4 & B6.4.1).

Exposes routes for individual stock tearsheets, dynamic status polling, and historical bars:
- GET /stocks/{symbol}/status & GET /api/v1/stocks/{symbol}/status
- GET /stocks/{symbol}/tearsheet & GET /api/v1/stocks/{symbol}/tearsheet
- GET /stocks/{symbol}/history & GET /api/v1/stocks/{symbol}/history
"""

import os
import re
import gc
import json
import math
import sqlite3
import logging
import datetime
import threading
import time
from pathlib import Path
from typing import Dict, Any, List, Optional
from pydantic import BaseModel, Field
from fastapi import APIRouter, HTTPException, Depends, BackgroundTasks, Query, Body, Response
from fastapi.responses import JSONResponse, StreamingResponse

from src.storage.database import DatabaseManager
from src.client.symbol_resolver import SymbolResolver
from src.pipeline.dynamic_ingestion import DynamicIngestionManager, _INGESTION_STATE
from src.api.utils import get_db_connection, sanitize_for_json, safe_float, safe_int, DATABASE_PATH
from src.api.security import verify_admin_or_sync_auth, verify_ui_session_or_api_key
from src.data.price_policy import sql_verified_live_analytics_filter

logger = logging.getLogger(__name__)

router = APIRouter(tags=["stocks"])
market_router = router

_CLOUD_INGEST_STATUS: Dict[str, Any] = {
    "status": "idle",        # "idle" | "running" | "completed" | "error"
    "stage": "READY",
    "progress": 0,
    "total": 0,
    "current_batch": 0,
    "total_batches": 0,
    "last_symbol": None,
    "started_at": None,
    "elapsed_sec": 0.0,
    "message": "System ready"
}


_backfill_lock = threading.Lock()
_backfill_inflight: set[str] = set()


from contextvars import ContextVar

_backfill_db_path_ctx: ContextVar[Optional[str]] = ContextVar("backfill_db_path", default=None)


def _resolve_conn_db_path(conn: Optional[sqlite3.Connection]) -> Optional[str]:
    """
    Extracts the SQLite file path from an active connection so background writes stay isolated.
    Returns "" (empty string) for in-memory/pathless connections so callers never fall back to DATABASE_PATH.
    """
    if conn is None:
        return None
    try:
        for row in conn.execute("PRAGMA database_list").fetchall():
            name = row[1] if len(row) > 1 else ""
            path = row[2] if len(row) > 2 else ""
            if name == "main":
                return str(path) if path else ""
    except Exception:
        return ""
    return ""


def _run_sparse_history_backfill(sym: str, db_path: Optional[str] = None) -> Optional[List[Dict[str, Any]]]:
    """Executes sparse history backfill and always clears inflight tracking."""
    norm_sym = sym.upper().strip()
    ctx_token = _backfill_db_path_ctx.set(db_path)
    try:
        return sync_yfinance_history_for_symbol(norm_sym)
    finally:
        _backfill_db_path_ctx.reset(ctx_token)
        with _backfill_lock:
            _backfill_inflight.discard(norm_sym)


def _schedule_sparse_history_backfill(
    background_tasks: BackgroundTasks,
    symbol: str,
    conn: Optional[sqlite3.Connection] = None,
    db_path: Optional[str] = None,
) -> bool:
    """Schedules background yfinance history backfill at most once concurrently per symbol."""
    sym = symbol.upper().strip()
    target_db_path = db_path if db_path is not None else _resolve_conn_db_path(conn)
    if target_db_path is not None and (target_db_path == "" or target_db_path == ":memory:"):
        # In-memory / pathless injected DB connection: disable background backfill rather
        # than silently falling back to the canonical repository DATABASE_PATH.
        return False
    with _backfill_lock:
        if sym in _backfill_inflight:
            return False
        _backfill_inflight.add(sym)
    try:
        background_tasks.add_task(_run_sparse_history_backfill, sym, target_db_path)
    except Exception:
        with _backfill_lock:
            _backfill_inflight.discard(sym)
        raise
    return True


def sync_yfinance_history_for_symbol(sym: str, db_path: Optional[str] = None) -> Optional[List[Dict[str, Any]]]:
    """
    On-demand helper to fetch 5y daily bars via yfinance (live provisional backfill).
    Uses DatabaseManager(db_path or DATABASE_PATH).write_transaction() to serialize writes safely.
    Immediately updates ohlcv_daily and quant_factors_daily (ret_1d, ret_5d, ret_20d, sma_20, sma_50, sma_200).
    Returns the list of candlestick dicts in memory even if SQLite write locks or fails.
    """
    sym = sym.upper().strip()
    effective_db_path = db_path if db_path is not None else _backfill_db_path_ctx.get()
    if effective_db_path is not None and (effective_db_path == "" or effective_db_path == ":memory:"):
        return None
    target_db_path = effective_db_path or DATABASE_PATH
    try:
        import yfinance as yf
        from src.data.price_policy import upsert_ohlcv_records
        ticker = yf.Ticker(f"{sym}.NS")
        df = ticker.history(period="5y", auto_adjust=False, timeout=8)
        if df.empty or len(df) < 5:
            return None

        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        insert_rows = []
        candles = []
        for idx, row in df.iterrows():
            t_date = idx.strftime("%Y-%m-%d")
            c_open = float(row['Open'])
            c_high = float(row['High'])
            c_low = float(row['Low'])
            c_close = float(row['Close'])
            c_vol = int(row['Volume'])
            insert_rows.append({
                "symbol": sym,
                "trading_date": t_date,
                "series": "EQ",
                "open": c_open,
                "high": c_high,
                "low": c_low,
                "close": c_close,
                "ltp": c_close,
                "prev_close": None,
                "volume": c_vol,
                "turnover": float(c_vol * c_close),
                "delivery_qty": None,
                "trades_count": None,
                "source": "YFINANCE_DYNAMIC_BACKFILL",
                "retrieval_timestamp": now_iso,
                "auto_adjust": False,
            })
            candles.append({
                "time": t_date,
                "open": round(c_open, 2),
                "high": round(c_high, 2),
                "low": round(c_low, 2),
                "close": round(c_close, 2),
                "volume": c_vol,
                "provenance_class": "VENDOR_OBSERVED",
                "price_basis": "RAW_EXCHANGE",
                "data_status": "provisional_vendor",
                "is_synthetic": False
            })

        # Calculate factors from df — never extrapolate ret_20d from ret_5d * 4.0 or default to 0.0
        closes = df['Close'].tolist()
        ret_1d = (closes[-1] / closes[-2] - 1.0) if len(closes) >= 2 else None
        ret_5d = (closes[-1] / closes[-6] - 1.0) if len(closes) >= 6 else None
        ret_20d = (closes[-1] / closes[-21] - 1.0) if len(closes) >= 21 else None
        sma_20 = float(df['Close'].tail(20).mean()) if len(closes) >= 20 else None
        sma_50 = float(df['Close'].tail(50).mean()) if len(closes) >= 50 else None
        sma_200 = float(df['Close'].tail(200).mean()) if len(closes) >= 200 else None
        latest_date = df.index[-1].strftime("%Y-%m-%d")

        try:
            db_mgr = DatabaseManager(target_db_path)
            with db_mgr.write_transaction() as write_conn:
                upsert_ohlcv_records(write_conn, insert_rows, default_source="YFINANCE_DYNAMIC_BACKFILL", auto_adjust=False)

                write_conn.execute("""
                    INSERT INTO quant_factors_daily (
                        symbol, trading_date, ret_1d, ret_5d, ret_20d, sma_20, sma_50, sma_200, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(symbol, trading_date) DO UPDATE SET
                        ret_1d=excluded.ret_1d,
                        ret_5d=excluded.ret_5d,
                        ret_20d=excluded.ret_20d,
                        sma_20=excluded.sma_20,
                        sma_50=excluded.sma_50,
                        sma_200=excluded.sma_200,
                        updated_at=excluded.updated_at
                """, (sym, latest_date, ret_1d, ret_5d, ret_20d, sma_20, sma_50, sma_200, now_iso))
                logger.info(f"Persisted on-demand 1y backfill for {sym} ({len(insert_rows)} candles).")
            try:
                from src.data.domain_pipeline import recompute_symbol_factors_from_db, record_domain_watermark
                from src.storage.durable_state import mark_domain_dirty
                fac_res = recompute_symbol_factors_from_db(db_mgr, sym, now_iso=now_iso)
                with db_mgr.get_readonly_connection() as rconn:
                    o_row = rconn.execute(
                        f"""
                        SELECT COUNT(*),
                               SUM(CASE WHEN COALESCE(provenance_class,'')='EXCHANGE_OFFICIAL' THEN 1 ELSE 0 END),
                               SUM(CASE WHEN COALESCE(provenance_class,'') IN ('VENDOR_OBSERVED','VENDOR_ADJUSTED') THEN 1 ELSE 0 END),
                               MIN(trading_date), MAX(trading_date)
                        FROM ohlcv_daily WHERE symbol = ? AND {sql_verified_live_analytics_filter()}
                        """,
                        (sym,),
                    ).fetchone()
                tot_o = int(o_row[0] or 0) if o_row else len(insert_rows)
                off_o = int(o_row[1] or 0) if o_row else 0
                vend_o = int(o_row[2] or 0) if o_row else len(insert_rows)
                record_domain_watermark(
                    db_mgr, sym, "ohlcv",
                    source="YFINANCE_DYNAMIC_BACKFILL",
                    provenance_class="MIXED_OFFICIAL_VENDOR" if off_o > 0 and vend_o > 0 else ("EXCHANGE_OFFICIAL" if off_o > 0 else "VENDOR_OBSERVED"),
                    status="CURRENT" if tot_o >= 240 else "PARTIAL",
                    rows_count=tot_o, official_rows=off_o, vendor_rows=vend_o,
                    min_date=o_row[3] if o_row else candles[0]["time"],
                    max_date=o_row[4] if o_row else latest_date,
                    attempt_at=now_iso, success_at=now_iso, now_iso=now_iso,
                )
                if fac_res.get("total_rows", 0) > 0:
                    record_domain_watermark(
                        db_mgr, sym, "factors",
                        source="vectorized_factor_calculator",
                        provenance_class="DERIVED_FROM_OHLCV",
                        status=fac_res["status"],
                        rows_count=fac_res["total_rows"], official_rows=fac_res["total_rows"], vendor_rows=0,
                        min_date=fac_res["min_date"], max_date=fac_res["max_date"],
                        attempt_at=now_iso, success_at=now_iso, now_iso=now_iso,
                    )
                mark_domain_dirty(["ohlcv", "factors"])
            except Exception as wm_err:
                logger.debug(f"Domain watermark update skipped after sparse backfill for {sym}: {wm_err}")
            try:
                from src.api.main import invalidate_screener_cache
                invalidate_screener_cache()
            except Exception as inv_err:
                logger.debug(f"Screener cache invalidation skipped after backfill for {sym}: {inv_err}")
        except Exception as write_err:
            logger.warning(f"Failed to persist on-demand backfill to SQLite for {sym}: {write_err}")

        try:
            from src.storage.database import record_external_api_metric
            record_external_api_metric("yfinance", "Ticker.history", success=True, units=1, quota_source="free_unmetered")
        except Exception:
            pass

        return candles
    except Exception as e:
        try:
            from src.storage.database import record_external_api_metric
            record_external_api_metric("yfinance", "Ticker.history", success=False, units=1, error_msg=str(e)[:100], quota_source="free_unmetered")
        except Exception:
            pass
        logger.warning(f"On-demand yfinance fetch failed for {sym}: {e}")
        return None
    finally:
        with _backfill_lock:
            _backfill_inflight.discard(sym)


def run_dynamic_ingestion(symbol: str) -> None:
    """Background worker for on-demand dynamic ingestion."""
    try:
        manager = DynamicIngestionManager()
        success = manager.ensure_symbol_data(symbol)
        if not success:
            logger.error(f"Background dynamic ingestion failed for {symbol}.")
    except Exception as e:
        logger.error(f"Background dynamic ingestion worker crashed for {symbol}: {e}", exc_info=True)
        DynamicIngestionManager.update_ingestion_status(
            symbol,
            status="FAILED",
            progress_pct=0,
            step="FAILED",
            detail=f"Worker error: {str(e)}"
        )
    finally:
        gc.collect()


@router.get("/rebalance/latest")
@router.get("/api/v1/rebalance/latest")
def get_latest_rebalance_proposal(
    conn: sqlite3.Connection = Depends(get_db_connection)
):
    """
    Returns the latest multi-horizon portfolio rebalance proposal, trade deltas, and active horizon weights.
    """
    cur = conn.cursor()
    cur.execute("""
        SELECT proposal_id, session_date, model_composite_id, status, turnover_pct, projected_cost_bps,
               holdings_before_json, holdings_after_json, trade_deltas_json, created_at
        FROM rebalance_proposals
        ORDER BY session_date DESC, created_at DESC
        LIMIT 1
    """)
    row = cur.fetchone()
    if not row:
        return sanitize_for_json({
            "status": "NO_PROPOSAL",
            "message": "No rebalance proposal generated yet.",
            "proposal_id": None,
            "session_date": None,
            "trade_deltas": [],
            "effective_weights": {}
        })

    cur.execute("SELECT * FROM model_horizon_deployments ORDER BY horizon_days ASC")
    deployments = {r["horizon_days"]: dict(r) for r in cur.fetchall()}

    holdings_before = json.loads(row["holdings_before_json"]) if row["holdings_before_json"] else {}
    holdings_after = json.loads(row["holdings_after_json"]) if row["holdings_after_json"] else {}
    raw_trade_deltas = json.loads(row["trade_deltas_json"]) if row["trade_deltas_json"] else []

    # Map target_weight (decimal e.g. 0.0667) to target_allocation_pct (6.67) for frontend alignment
    trade_deltas = []
    for delta in raw_trade_deltas:
        d_dict = dict(delta)
        t_wt = safe_float(delta.get("target_weight"), 4) or 0.0
        c_wt = safe_float(delta.get("current_weight"), 4) or 0.0
        d_val = safe_float(delta.get("delta"), 4) or 0.0
        d_dict["target_allocation_pct"] = round(t_wt * 100.0, 2)
        d_dict["current_allocation_pct"] = round(c_wt * 100.0, 2)
        d_dict["delta_pct"] = round(d_val * 100.0, 2)
        trade_deltas.append(d_dict)

    active_horizons = [
        h for h, d in deployments.items() 
        if d.get("active_model_id") and float(d.get("validation_ic") or 0.0) >= 0.0150
    ]

    effective_weights = {
        "20D": 0.625 if 20 in active_horizons else 0.0,
        "60D": 0.375 if 60 in active_horizons else 0.0,
        "5D": 0.0
    }

    return sanitize_for_json({
        "proposal_id": row["proposal_id"],
        "session_date": row["session_date"],
        "model_composite_id": row["model_composite_id"],
        "status": row["status"],
        "turnover_pct": safe_float(row["turnover_pct"], 2),
        "projected_cost_bps": safe_float(row["projected_cost_bps"], 2),
        "holdings_before": holdings_before,
        "holdings_after": holdings_after,
        "holdings_after_pct": {k: round(v * 100.0, 2) for k, v in holdings_after.items()},
        "trade_deltas": trade_deltas,
        "active_horizons": active_horizons,
        "effective_weights": effective_weights,
        "created_at": row["created_at"]
    })


def _build_stock_ingestion_status(sym: str, conn: sqlite3.Connection) -> Dict[str, Any]:
    """Single source of truth for REST `/status` and SSE `/stream` readiness semantics."""
    cur = conn.cursor()
    cur.execute(
        f"SELECT COUNT(*) FROM ohlcv_daily WHERE symbol = ? AND {sql_verified_live_analytics_filter()}",
        (sym,),
    )
    verified_ohlcv_count = int(cur.fetchone()[0] or 0)
    cur.execute("SELECT COUNT(*) FROM ohlcv_daily WHERE symbol = ?", (sym,))
    raw_ohlcv_count = int(cur.fetchone()[0] or 0)
    quarantined_only = verified_ohlcv_count == 0 and raw_ohlcv_count > 0

    # 1. Check if currently in active ingestion jobs
    active_jobs = getattr(DynamicIngestionManager, "_active_jobs", _INGESTION_STATE)
    if sym in active_jobs:
        job = dict(active_jobs[sym])
        status = job.get("status")
        if status == "READY":
            if verified_ohlcv_count > 0:
                job.update({
                    "verified_history_ready": True,
                    "verified_ohlcv_count": verified_ohlcv_count,
                    "raw_ohlcv_count": raw_ohlcv_count,
                    "quarantined_only": False,
                    "ingestion_completed": True,
                })
                return job
            return {
                **job,
                "status": "NO_VERIFIED_HISTORY",
                "step": "NO_VERIFIED_HISTORY",
                "progress_pct": 100,
                "verified_history_ready": False,
                "verified_ohlcv_count": 0,
                "raw_ohlcv_count": raw_ohlcv_count,
                "quarantined_only": quarantined_only,
                "ingestion_completed": True,
                "detail": (
                    f"Ingestion completed, but no verified exchange history is available "
                    f"({raw_ohlcv_count} quarantined/unverified rows)."
                    if quarantined_only
                    else "Ingestion completed, but no verified exchange history was returned."
                ),
            }
        if status in ("INGESTING", "FAILED", "NO_VERIFIED_HISTORY"):
            job.update({
                "verified_history_ready": verified_ohlcv_count > 0,
                "verified_ohlcv_count": verified_ohlcv_count,
                "raw_ohlcv_count": raw_ohlcv_count,
                "quarantined_only": quarantined_only,
                "ingestion_completed": status in ("FAILED", "NO_VERIFIED_HISTORY"),
            })
            return job

    # 2. Check if the symbol already exists in securities_master / watchlists with verified OHLCV
    cur.execute("SELECT 1 FROM securities_master WHERE symbol = ?", (sym,))
    in_sec = cur.fetchone() is not None
    if not in_sec:
        cur.execute("SELECT 1 FROM user_watchlists WHERE symbol = ?", (sym,))
        in_sec = cur.fetchone() is not None

    cur.execute("SELECT COUNT(*) FROM quant_factors_daily WHERE symbol = ?", (sym,))
    factor_count = int(cur.fetchone()[0] or 0)

    if in_sec and verified_ohlcv_count > 0:
        return {
            "status": "READY",
            "symbol": sym,
            "progress_pct": 100,
            "step": "READY",
            "verified_history_ready": True,
            "verified_ohlcv_count": verified_ohlcv_count,
            "raw_ohlcv_count": raw_ohlcv_count,
            "quarantined_only": False,
            "ingestion_completed": True,
            "detail": f"Data fully populated ({verified_ohlcv_count} verified bars, {factor_count} factors)."
        }

    if in_sec and quarantined_only:
        return {
            "status": "NO_VERIFIED_HISTORY",
            "symbol": sym,
            "progress_pct": 100,
            "step": "NO_VERIFIED_HISTORY",
            "verified_history_ready": False,
            "verified_ohlcv_count": 0,
            "raw_ohlcv_count": raw_ohlcv_count,
            "quarantined_only": True,
            "ingestion_completed": True,
            "detail": f"Verified history unavailable ({raw_ohlcv_count} quarantined/unverified rows only)."
        }

    # 3. If symbol is unknown and not in active ingestion, return NOT_STARTED
    return {
        "status": "NOT_STARTED",
        "symbol": sym,
        "progress_pct": 0,
        "step": "NOT_STARTED",
        "verified_history_ready": False,
        "verified_ohlcv_count": verified_ohlcv_count,
        "raw_ohlcv_count": raw_ohlcv_count,
        "quarantined_only": False,
        "ingestion_completed": False,
        "detail": f"Symbol '{sym}' is not queued for ingestion."
    }


@router.get("/stocks/{symbol}/status")
@router.get("/api/v1/stocks/{symbol}/status")
@router.get("/symbol/{symbol}")
@router.get("/api/v1/symbol/{symbol}")
def get_stock_status(
    symbol: str,
    conn: sqlite3.Connection = Depends(get_db_connection)
):
    """
    Returns real-time data readiness status for frontend polling during dynamic ingestion.
    Never returns 404 for unknown or unseeded stocks.
    """
    return sanitize_for_json(_build_stock_ingestion_status(symbol.upper().strip(), conn))


@router.get("/stocks/{symbol}/stream")
@router.get("/api/v1/stocks/{symbol}/stream")
async def stream_stock_ingestion_status(
    symbol: str,
    conn: sqlite3.Connection = Depends(get_db_connection)
):
    """
    Streams Server-Sent Events (SSE) for on-demand ticker ingestion progress.
    Uses the same verified-history readiness contract as `/status`.
    """
    import asyncio
    sym = symbol.upper().strip()

    async def event_generator():
        max_duration_sec = 60
        elapsed = 0
        last_key = None

        while elapsed < max_duration_sec:
            payload = sanitize_for_json(_build_stock_ingestion_status(sym, conn))
            st = payload.get("status")
            cur_key = (st, payload.get("step"), payload.get("progress_pct"))

            if cur_key != last_key or elapsed % 5 == 0:
                last_key = cur_key
                yield f"event: status\ndata: {json.dumps(payload)}\n\n"

            if st in ("READY", "FAILED", "NO_VERIFIED_HISTORY"):
                break
            if st == "NOT_STARTED" and elapsed >= 3:
                break

            await asyncio.sleep(1.0)
            elapsed += 1

        yield "event: close\ndata: {}\n\n"

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no"
        }
    )


def _sanitize_price_continuity(candles: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """
    Ensures chronological candles do not exhibit sudden artificial split/fixture cliffs (>35%)
    between historical merged archives and recent hot SQLite bars. If an unadjusted cliff is detected,
    back-adjusts earlier candles to match the post-action price level.
    """
    if len(candles) < 2:
        return candles

    std_ratios = [0.5, 0.2, 0.1, 0.333333, 0.25, 0.166667, 2.0, 5.0, 10.0, 3.0, 4.0, 6.0]

    for i in range(len(candles) - 1, 0, -1):
        curr = candles[i]
        prev = candles[i - 1]
        c_close = curr.get("close") or 0.0
        p_close = prev.get("close") or 0.0
        c_open = curr.get("open") or c_close

        if p_close <= 0 or c_close <= 0:
            continue

        jump = abs(c_close / p_close - 1.0)
        if jump > 0.35:
            raw_ratio = c_open / p_close if c_open > 0 else c_close / p_close
            ratio = raw_ratio
            for sr in std_ratios:
                if abs(raw_ratio - sr) / sr < 0.05:
                    ratio = sr
                    break

            for j in range(i):
                if candles[j].get("open") is not None:
                    candles[j]["open"] = round(candles[j]["open"] * ratio, 2)
                if candles[j].get("high") is not None:
                    candles[j]["high"] = round(candles[j]["high"] * ratio, 2)
                if candles[j].get("low") is not None:
                    candles[j]["low"] = round(candles[j]["low"] * ratio, 2)
                if candles[j].get("close") is not None:
                    candles[j]["close"] = round(candles[j]["close"] * ratio, 2)
                if candles[j].get("volume") is not None and candles[j]["volume"] > 0:
                    candles[j]["volume"] = int(round(candles[j]["volume"] / ratio))

    return candles


@router.get("/stocks/{symbol}/tearsheet")
@router.get("/api/v1/stocks/{symbol}/tearsheet")
def get_stock_tearsheet(
    symbol: str,
    background_tasks: BackgroundTasks,
    conn: sqlite3.Connection = Depends(get_db_connection)
):
    """
    Returns a unified JSON payload containing the stock's latest OHLCV,
    20/50/200 SMAs, fundamental ratios (ROE, D/E, TTM P/E), 5 most recent
    corporate disclosures, and historical candlestick bars for charting.
    If the symbol is unseeded on the NSE cash segment, returns HTTP 202 Accepted
    and triggers background dynamic ingestion.
    """
    sym = symbol.upper().strip()
    if not re.match(r"^[A-Z0-9&_\-]{1,20}$", sym):
        raise HTTPException(status_code=400, detail=f"Invalid symbol format: '{sym}'.")

    cur = conn.cursor()

    # 1. Fetch metadata
    cur.execute(
        "SELECT symbol, company_name, isin, industry, sector, COALESCE(is_nifty50, 0) as is_nifty50 FROM securities_master WHERE symbol = ?",
        (sym,)
    )
    sec_row = cur.fetchone()
    is_nifty50 = bool(sec_row["is_nifty50"]) if sec_row else False

    cur.execute(
        "SELECT company_name, sector, target_price, stop_loss, notes FROM user_watchlists WHERE symbol = ?",
        (sym,)
    )
    wl_row = cur.fetchone()

    # Fast 404 gate: If symbol is completely unknown to securities_master and user_watchlists, verify resolvable before doing any I/O
    if not (sec_row or wl_row):
        resolver = SymbolResolver()
        try:
            resolver.resolve_symbol(sym)
        except ValueError:
            raise HTTPException(
                status_code=404,
                detail=f"Symbol '{sym}' not found or not actively traded on NSE cash segment (series 'EQ')."
            )

    # Check OHLCV presence and bar count (reading only necessary columns)
    cur.execute(
        f"SELECT trading_date, open, high, low, close, volume, turnover, delivery_qty, source, price_basis, provenance_class, data_status FROM ohlcv_daily WHERE symbol = ? AND {sql_verified_live_analytics_filter()} ORDER BY trading_date DESC LIMIT 1",
        (sym,)
    )
    ohlcv_row = cur.fetchone()

    cur.execute(
        f"SELECT COUNT(*) FROM ohlcv_daily WHERE symbol = ? AND {sql_verified_live_analytics_filter()}",
        (sym,)
    )
    ohlcv_count = cur.fetchone()[0]

    # Check Factor presence (reading only necessary columns)
    cur.execute(
        """
        SELECT symbol, trading_date, ret_1d, ret_5d, ret_20d, sma_20, sma_50, sma_200,
               volatility_annualized, beta_60d_nifty, volume_ratio_20d, volume_zscore_50d,
               roe_pct, debt_to_equity, ttm_pe, opm_pct, distance_52w_high, distance_52w_low
        FROM quant_factors_daily WHERE symbol = ? ORDER BY trading_date DESC LIMIT 1
        """,
        (sym,)
    )
    factors_row = cur.fetchone()

    # If history is sparse (0 < bars < 60), schedule deduplicated non-blocking background yfinance backfill
    if 0 < ohlcv_count < 60:
        _schedule_sparse_history_backfill(background_tasks, sym, conn=conn)

    # Fallback to factors_daily if quant_factors_daily is missing
    if not factors_row:
        try:
            cur.execute(
                """
                SELECT symbol, trading_date, ret_1d, ret_5d, ret_20d, sma_20, sma_50, sma_200,
                       volatility_annualized, NULL as beta_60d_nifty, NULL as volume_ratio_20d, NULL as volume_zscore_50d,
                       NULL as roe_pct, NULL as debt_to_equity, NULL as ttm_pe, NULL as opm_pct
                FROM factors_daily WHERE symbol = ? ORDER BY trading_date DESC LIMIT 1
                """,
                (sym,)
            )
            factors_row = cur.fetchone()
        except sqlite3.OperationalError:
            factors_row = None

    # Only trigger background ingestion if symbol has absolutely zero OHLCV records
    if not (sec_row or wl_row) or not ohlcv_row or ohlcv_count == 0:
        resolver = SymbolResolver()
        try:
            resolver.resolve_symbol(sym)
        except ValueError:
            raise HTTPException(
                status_code=404,
                detail=f"Symbol '{sym}' not found or not actively traded on NSE cash segment (series 'EQ')."
            )

        status_info = DynamicIngestionManager.get_ingestion_status(sym)
        if status_info.get("status") != "INGESTING":
            DynamicIngestionManager.update_ingestion_status(
                sym,
                status="INGESTING",
                progress_pct=25,
                step="QUEUED",
                detail="Symbol discovered. Ingesting 24-month historical series, fundamentals, and factors..."
            )
            background_tasks.add_task(run_dynamic_ingestion, sym)

        current_status = DynamicIngestionManager.get_ingestion_status(sym)
        return JSONResponse(
            status_code=202,
            content=sanitize_for_json({
                "status": "INGESTING",
                "symbol": sym,
                "message": "Symbol discovered. Ingesting 24-month historical series, fundamentals, and factors...",
                "progress_pct": current_status.get("progress_pct", 25),
                "step": current_status.get("step", "QUEUED")
            })
        )

    company_name = (wl_row["company_name"] if wl_row else sec_row["company_name"]) or sym
    sector = (wl_row["sector"] if wl_row else sec_row["sector"]) or "General"
    industry = (sec_row["industry"] if sec_row else sector) or "General"
    isin = (sec_row["isin"] if sec_row else "N/A") or "N/A"
    is_watchlist = wl_row is not None
    target_price = safe_float(wl_row["target_price"]) if wl_row else None
    stop_loss = safe_float(wl_row["stop_loss"]) if wl_row else None
    notes = wl_row["notes"] if wl_row else None

    latest_close = safe_float(ohlcv_row["close"], 2)

    sma20 = safe_float(factors_row["sma_20"], 2) if factors_row else None
    sma50 = safe_float(factors_row["sma_50"], 2) if factors_row else None
    sma200 = safe_float(factors_row["sma_200"], 2) if factors_row else None
    ret1d = safe_float(factors_row["ret_1d"], 4) if factors_row else 0.0

    dist_sma200 = None
    if latest_close is not None and sma200 is not None and sma200 > 0:
        dist_sma200 = round(((latest_close / sma200) - 1.0) * 100.0, 2)

    # Fetch 5 Most Recent Corporate Disclosures
    cur.execute(
        """
        SELECT disclosure_id, broadcast_timestamp, effective_session_date,
               category, subject, details_summary, source_url, verification_status,
               audit_status, dividend_declared, operating_margin_pct
        FROM corporate_disclosures
        WHERE symbol = ?
        ORDER BY broadcast_timestamp DESC LIMIT 5
        """,
        (sym,)
    )
    disc_rows = cur.fetchall()
    disclosures = []
    for d in disc_rows:
        disclosures.append({
            "disclosure_id": d["disclosure_id"],
            "broadcast_timestamp": d["broadcast_timestamp"],
            "effective_session_date": d["effective_session_date"],
            "category": d["category"] or "GENERAL",
            "subject": d["subject"] or "Corporate Disclosure",
            "details_summary": d["details_summary"],
            "source_url": d["source_url"],
            "verification_status": d["verification_status"] or "PENDING_VERIFICATION",
            "audit_status": d["audit_status"],
            "dividend_declared": safe_float(d["dividend_declared"], 2),
            "operating_margin_pct": safe_float(d["operating_margin_pct"], 2)
        })

    # Fetch Quarterly Financial Statements if available (revenue, EBITDA, net profit, EPS)
    from src.quant.universe_audit import get_symbol_quarterly_status, normalize_quarterly_statement_row

    quarterly_statements = []
    try:
        cur.execute(
            """
            SELECT period_end_date, filing_date, source_url, is_audited, revenue, ebitda, net_profit, eps, total_debt, total_equity, cash_flow_from_ops
            FROM financial_statements_quarterly
            WHERE symbol = ?
            ORDER BY period_end_date DESC
            LIMIT 8
            """,
            (sym,)
        )
        q_rows = cur.fetchall()
        quarterly_statements = [normalize_quarterly_statement_row(qr, sector=sector) for qr in q_rows]
    except Exception as e:
        logger.debug(f"Quarterly statements fetch non-fatal: {e}")

    quarterly_status = get_symbol_quarterly_status(conn, sym, statements=quarterly_statements)

    # Fetch Historical Daily Candlesticks (for lightweight-charts)
    cur.execute(
        f"""
        SELECT trading_date as time, open, high, low, close, volume,
               COALESCE(provenance_class, 'EXCHANGE_OFFICIAL') as provenance_class,
               COALESCE(is_synthetic, 0) as is_synthetic
        FROM ohlcv_daily
        WHERE symbol = ? AND {sql_verified_live_analytics_filter()}
        ORDER BY trading_date ASC
        """,
        (sym,)
    )
    chart_rows = cur.fetchall()
    history = [
            {
                "time": r["time"],
                "open": safe_float(r["open"], 2),
                "high": safe_float(r["high"], 2),
                "low": safe_float(r["low"], 2),
                "close": safe_float(r["close"], 2),
                "volume": safe_int(r["volume"]) or 0,
                "provenance_class": r["provenance_class"],
                "is_synthetic": bool(r["is_synthetic"])
            }
            for r in chart_rows
        ]

    sqlite_official_bars = sum(
        1 for r in chart_rows if (r["provenance_class"] or "EXCHANGE_OFFICIAL") == "EXCHANGE_OFFICIAL"
    )
    sqlite_vendor_bars = sum(
        1 for r in chart_rows if r["provenance_class"] in ("VENDOR_OBSERVED", "VENDOR_ADJUSTED")
    )
    milz_verified_bars = 0

    # Merge cold historical candlesticks from .milz archive only when verified against EXCHANGE_OFFICIAL SQLite rows
    milz_archive_path = Path("data/archive/bhavcopy_10y.milz")
    archive_available = milz_archive_path.exists()
    if archive_available:
        try:
            from src.data.price_policy import load_verified_milz_panel
            milz_df = load_verified_milz_panel(milz_archive_path, DATABASE_PATH, symbol=sym)
            if not milz_df.empty:
                milz_verified_bars = int(len(milz_df))
                merged_map: Dict[str, Dict[str, Any]] = {}
                for _, mrow in milz_df.iterrows():
                    t_str = str(mrow["trading_date"])[:10]
                    merged_map[t_str] = {
                        "time": t_str,
                        "open": safe_float(mrow["open"], 2),
                        "high": safe_float(mrow["high"], 2),
                        "low": safe_float(mrow["low"], 2),
                        "close": safe_float(mrow["close"], 2),
                        "volume": safe_int(mrow["volume"]) or 0,
                        "provenance_class": "EXCHANGE_OFFICIAL",
                        "is_synthetic": False
                    }
                # SQLite candles overwrite / supplement milz
                for item in history:
                    t_str = str(item["time"])[:10]
                    merged_map[t_str] = item

                history = [merged_map[k] for k in sorted(merged_map.keys())]
        except Exception as e:
            logger.debug(f"Milz archive candle merge non-fatal: {e}")

    history = _sanitize_price_continuity(history)

    # ── Robust Independent Coalescing for Fundamental Ratios (ROE, D/E, TTM P/E, OPM) ──
    roe_pct = safe_float(factors_row["roe_pct"], 2) if factors_row and factors_row["roe_pct"] is not None else None
    debt_to_equity = safe_float(factors_row["debt_to_equity"], 4) if factors_row and factors_row["debt_to_equity"] is not None else None
    ttm_pe = safe_float(factors_row["ttm_pe"], 2) if factors_row and factors_row["ttm_pe"] is not None else None
    opm_pct = safe_float(factors_row["opm_pct"], 2) if factors_row and factors_row["opm_pct"] is not None else None

    # Coalesce any missing metric in at most 2 consolidated queries (quant_factors_daily, then fundamental_factors_daily)
    need_pe = ttm_pe is None or ttm_pe <= 0
    need_roe = roe_pct is None
    need_de = debt_to_equity is None
    need_opm = opm_pct is None
    if need_pe or need_roe or need_de or need_opm:
        cur.execute(
            """
            SELECT
                (SELECT ttm_pe FROM quant_factors_daily WHERE symbol = ? AND ttm_pe IS NOT NULL AND ttm_pe > 0 ORDER BY trading_date DESC LIMIT 1) AS qf_pe,
                (SELECT roe_pct FROM quant_factors_daily WHERE symbol = ? AND roe_pct IS NOT NULL ORDER BY trading_date DESC LIMIT 1) AS qf_roe,
                (SELECT debt_to_equity FROM quant_factors_daily WHERE symbol = ? AND debt_to_equity IS NOT NULL ORDER BY trading_date DESC LIMIT 1) AS qf_de,
                (SELECT opm_pct FROM quant_factors_daily WHERE symbol = ? AND opm_pct IS NOT NULL ORDER BY trading_date DESC LIMIT 1) AS qf_opm
            """,
            (sym, sym, sym, sym),
        )
        qf_row = cur.fetchone()
        if qf_row:
            if need_pe and qf_row[0] is not None:
                ttm_pe = safe_float(qf_row[0], 2)
                need_pe = False
            if need_roe and qf_row[1] is not None:
                roe_pct = safe_float(qf_row[1], 2)
                need_roe = False
            if need_de and qf_row[2] is not None:
                debt_to_equity = safe_float(qf_row[2], 4)
                need_de = False
            if need_opm and qf_row[3] is not None:
                opm_pct = safe_float(qf_row[3], 2)
                need_opm = False

    if need_pe or need_roe or need_de or need_opm:
        try:
            cur.execute(
                """
                SELECT
                    (SELECT pe_ratio FROM fundamental_factors_daily WHERE symbol = ? AND pe_ratio IS NOT NULL AND pe_ratio > 0 ORDER BY trading_date DESC LIMIT 1) AS ff_pe,
                    (SELECT roe_pct FROM fundamental_factors_daily WHERE symbol = ? AND roe_pct IS NOT NULL ORDER BY trading_date DESC LIMIT 1) AS ff_roe,
                    (SELECT debt_to_equity FROM fundamental_factors_daily WHERE symbol = ? AND debt_to_equity IS NOT NULL ORDER BY trading_date DESC LIMIT 1) AS ff_de,
                    (SELECT operating_margin_ttm FROM fundamental_factors_daily WHERE symbol = ? AND operating_margin_ttm IS NOT NULL ORDER BY trading_date DESC LIMIT 1) AS ff_opm
                """,
                (sym, sym, sym, sym),
            )
            ff_row = cur.fetchone()
            if ff_row:
                if need_pe and ff_row[0] is not None:
                    ttm_pe = safe_float(ff_row[0], 2)
                if need_roe and ff_row[1] is not None:
                    roe_pct = safe_float(ff_row[1], 2)
                if need_de and ff_row[2] is not None:
                    debt_to_equity = safe_float(ff_row[2], 4)
                if need_opm and ff_row[3] is not None:
                    opm_pct = safe_float(ff_row[3], 2)
        except sqlite3.OperationalError:
            pass

    # Coalesce fundamental ratios from audited financial_statements_annual if still None
    fund_basis = "OBSERVED_FACTORS" if any(v is not None for v in (roe_pct, debt_to_equity, ttm_pe, opm_pct)) else "UNAVAILABLE"
    fund_period_end = factors_row["trading_date"] if (factors_row and fund_basis == "OBSERVED_FACTORS") else None
    fund_filing_date = None
    if debt_to_equity is None or opm_pct is None or roe_pct is None:
        try:
            as_of_dt = ohlcv_row["trading_date"]
            fa_cols = {r[1] for r in cur.execute("PRAGMA table_info(financial_statements_annual)").fetchall()}
            fa_imp_sql = "AND COALESCE(is_sector_imputed, 0) = 0" if "is_sector_imputed" in fa_cols else ""
            if "filing_date" in fa_cols:
                cur.execute(
                    f"""
                    SELECT total_debt, total_equity, ebitda, revenue, net_profit, period_end_date, filing_date
                    FROM financial_statements_annual
                    WHERE symbol = ?
                      AND total_equity IS NOT NULL AND total_equity > 0
                      {fa_imp_sql}
                      AND filing_date IS NOT NULL
                      AND filing_date <= ?
                    ORDER BY filing_date DESC, period_end_date DESC LIMIT 1
                    """,
                    (sym, as_of_dt)
                )
            else:
                cur.execute("SELECT 1 WHERE 0")
            fa_row = cur.fetchone()
            if fa_row:
                used_annual = False
                if debt_to_equity is None and fa_row["total_debt"] is not None and fa_row["total_equity"]:
                    debt_to_equity = round(float(fa_row["total_debt"]) / float(fa_row["total_equity"]), 4)
                    used_annual = True
                if opm_pct is None and fa_row["ebitda"] is not None and fa_row["revenue"] and float(fa_row["revenue"]) > 0:
                    opm_pct = round(float(fa_row["ebitda"]) / float(fa_row["revenue"]) * 100.0, 2)
                    used_annual = True
                if roe_pct is None and fa_row["net_profit"] is not None and fa_row["total_equity"] and float(fa_row["total_equity"]) > 0:
                    roe_pct = round(float(fa_row["net_profit"]) / float(fa_row["total_equity"]) * 100.0, 2)
                    used_annual = True
                if used_annual:
                    fund_basis = "COMPUTED_FROM_ANNUAL" if fund_basis == "UNAVAILABLE" else "MIXED_FACTORS_AND_ANNUAL"
                    fund_period_end = fa_row["period_end_date"]
                    fund_filing_date = fa_row["filing_date"]
        except Exception:
            pass

    # ── Robust Coalescing for Technical Volatility & Beta ──
    volatility_annualized = safe_float(factors_row["volatility_annualized"], 4) if factors_row and factors_row["volatility_annualized"] is not None else None
    beta_60d_nifty = safe_float(factors_row["beta_60d_nifty"], 2) if factors_row and factors_row["beta_60d_nifty"] is not None else None

    if volatility_annualized is None:
        cur.execute(
            """
            SELECT volatility_annualized
            FROM quant_factors_daily
            WHERE symbol = ? AND volatility_annualized IS NOT NULL
            ORDER BY trading_date DESC LIMIT 1
            """,
            (sym,)
        )
        vol_row = cur.fetchone()
        if vol_row and vol_row["volatility_annualized"] is not None:
            volatility_annualized = safe_float(vol_row["volatility_annualized"], 4)

    if beta_60d_nifty is None:
        cur.execute(
            """
            SELECT beta_60d_nifty
            FROM quant_factors_daily
            WHERE symbol = ? AND beta_60d_nifty IS NOT NULL
            ORDER BY trading_date DESC LIMIT 1
            """,
            (sym,)
        )
        beta_row = cur.fetchone()
        if beta_row and beta_row["beta_60d_nifty"] is not None:
            beta_60d_nifty = safe_float(beta_row["beta_60d_nifty"], 2)

    # If volatility_annualized is still None, compute 20D annualized volatility from the last 21 ohlcv_daily closes
    if volatility_annualized is None:
        cur.execute(
            f"""
            SELECT close FROM ohlcv_daily
            WHERE symbol = ? AND {sql_verified_live_analytics_filter()}
            ORDER BY trading_date DESC LIMIT 22
            """,
            (sym,)
        )
        close_rows = [r[0] for r in cur.fetchall() if r[0] is not None]
        if len(close_rows) >= 5:
            close_rows = list(reversed(close_rows))
            pct_changes = [(close_rows[i] / close_rows[i-1]) - 1.0 for i in range(1, len(close_rows))]
            if len(pct_changes) >= 4:
                mean_ret = sum(pct_changes) / len(pct_changes)
                variance = sum((x - mean_ret) ** 2 for x in pct_changes) / (len(pct_changes) - 1)
                daily_vol = math.sqrt(max(0.0, variance))
                volatility_annualized = round(daily_vol * math.sqrt(252), 4)

    # Fallback to merge exchange filings from equity_news_feed if corporate_disclosures is empty
    if len(disclosures) == 0:
        try:
            cur.execute(
                """
                SELECT id, title, published_at, article_url, source
                FROM equity_news_feed
                WHERE symbol = ? AND (source LIKE '%BSE%' OR source LIKE '%NSE%' OR title LIKE '%filing%' OR title LIKE '%disclosure%')
                ORDER BY published_at DESC LIMIT 5
                """,
                (sym,)
            )
            filing_rows = cur.fetchall()
            for fr in filing_rows:
                disclosures.append({
                    "disclosure_id": f"filing-{fr['id']}",
                    "broadcast_timestamp": fr["published_at"],
                    "effective_session_date": fr["published_at"][:10] if fr["published_at"] else "",
                    "category": "EXCHANGE_FILING",
                    "subject": fr["title"] or "Exchange Corporate Filing",
                    "details_summary": fr["title"],
                    "source_url": fr["article_url"],
                    "verification_status": "EXCHANGE_OFFICIAL",
                    "audit_status": "VERIFIED",
                    "dividend_declared": None,
                    "operating_margin_pct": None,
                })
        except Exception as e:
            logger.debug(f"Filing fallback non-fatal error for {sym}: {e}")

    # Attach Walk-Forward ML Forecast & Intraday Catalyst if available
    ml_forecast = None
    try:
        from src.quant.ml_trainer import WalkForwardMLTrainer
        trainer = WalkForwardMLTrainer(DatabaseManager(DATABASE_PATH))
        ml_forecast = trainer.predict_for_symbol(sym)
    except Exception as e:
        logger.debug(f"Tearsheet ML prediction non-fatal error for {sym}: {e}")
        ml_forecast = None

    catalyst = None
    try:
        cur.execute(
            """
            SELECT id, symbol, company_name, sector, move_pct, rvol, classification,
                   pillar1_price, pillar2_macro, pillar3_corp, pillar4_news,
                   causal_headline, causal_bullets, triggered_at
            FROM market_catalysts
            WHERE symbol = ?
            ORDER BY triggered_at DESC LIMIT 1
            """,
            (sym,)
        )
        cat_row = cur.fetchone()
        if cat_row:
            catalyst = dict(cat_row)
    except Exception as e:
        logger.debug(f"Tearsheet catalyst fetch non-fatal error for {sym}: {e}")
        catalyst = None

    ohlcv_vol = safe_int(ohlcv_row["volume"]) or 0
    ohlcv_turnover = safe_float(ohlcv_row["turnover"]) if "turnover" in ohlcv_row.keys() else None
    ohlcv_deliv_qty = safe_int(ohlcv_row["delivery_qty"]) if "delivery_qty" in ohlcv_row.keys() else None

    turnover_cr = (
        round(ohlcv_turnover / 10000000.0, 2)
        if (ohlcv_turnover and ohlcv_turnover > 0)
        else (
            round(latest_close * ohlcv_vol / 10000000.0, 2)
            if (latest_close is not None and latest_close > 0 and ohlcv_vol > 0)
            else None
        )
    )
    delivery_pct = round(ohlcv_deliv_qty / ohlcv_vol * 100.0, 2) if (ohlcv_deliv_qty and ohlcv_vol > 0) else None

    # Fall back to latest valid delivery session if current bar has no delivery info
    if delivery_pct is None:
        try:
            cur.execute(
                f"""
                SELECT delivery_qty, volume FROM ohlcv_daily
                WHERE symbol = ? AND delivery_qty > 0 AND volume > 0 AND {sql_verified_live_analytics_filter()}
                ORDER BY trading_date DESC LIMIT 1
                """,
                (sym,)
            )
            ld_row = cur.fetchone()
            if ld_row:
                delivery_pct = round(float(ld_row["delivery_qty"]) / float(ld_row["volume"]) * 100.0, 2)
                ohlcv_deliv_qty = safe_int(ld_row["delivery_qty"])
        except Exception:
            pass

    volume_ratio_20d = safe_float(factors_row["volume_ratio_20d"], 2) if factors_row else None
    volume_zscore_50d = safe_float(factors_row["volume_zscore_50d"], 2) if factors_row else None
    sessions_available: Optional[int] = None

    dist_52w_h = safe_float(factors_row["distance_52w_high"], 4) if factors_row and "distance_52w_high" in factors_row.keys() else None
    dist_52w_l = safe_float(factors_row["distance_52w_low"], 4) if factors_row and "distance_52w_low" in factors_row.keys() else None
    pct_from_52w_h: Optional[float] = None
    if dist_52w_h is not None:
        val = dist_52w_h * 100.0 if abs(dist_52w_h) <= 1.0 else dist_52w_h
        pct_from_52w_h = max(-100.0, min(0.0, round(val, 2)))

    # Compute missing liquidity, 52W, and 200-SMA metrics directly from ohlcv_daily history
    try:
        cur.execute(
            f"""
            SELECT close, high, low, volume
            FROM ohlcv_daily
            WHERE symbol = ? AND {sql_verified_live_analytics_filter()}
            ORDER BY trading_date DESC LIMIT 252
            """,
            (sym,)
        )
        hist_rows = cur.fetchall()
        sessions_available = len(hist_rows)
        if hist_rows:
            if pct_from_52w_h is None and latest_close is not None:
                highs = [float(r["high"]) for r in hist_rows if r["high"] is not None and float(r["high"]) > 0]
                if highs:
                    h52 = max(highs)
                    pct_from_52w_h = max(-100.0, min(0.0, round(((latest_close - h52) / h52) * 100.0, 2)))
                    dist_52w_h = pct_from_52w_h

            vols = [float(r["volume"]) for r in hist_rows if r["volume"] is not None and float(r["volume"]) >= 0]
            if volume_ratio_20d is None and len(vols) >= 20:
                mean_20 = sum(vols[:20]) / 20.0
                if mean_20 > 0:
                    volume_ratio_20d = round(vols[0] / mean_20, 2)
            if volume_zscore_50d is None and len(vols) >= 50:
                v50 = vols[:50]
                mean_50 = sum(v50) / 50.0
                var_50 = sum((v - mean_50) ** 2 for v in v50) / 50.0
                std_50 = var_50 ** 0.5
                if std_50 > 1e-9:
                    volume_zscore_50d = round((vols[0] - mean_50) / std_50, 2)

            closes = [float(r["close"]) for r in hist_rows if r["close"] is not None and float(r["close"]) > 0]
            if sma200 is None and len(closes) >= 200 and latest_close is not None:
                sma200 = round(sum(closes[:200]) / 200.0, 2)
                if sma200 > 0:
                    dist_sma200 = round(((latest_close - sma200) / sma200) * 100.0, 2)
    except Exception:
        pass

    payload = {
        "symbol": sym,
        "company_name": company_name,
        "isin": isin,
        "sector": sector,
        "industry": industry,
        "is_nifty50": is_nifty50,
        "is_watchlist": is_watchlist,
        "target_price": target_price,
        "stop_loss": stop_loss,
        "notes": notes,
        "as_of_date": ohlcv_row["trading_date"],
        "latest_ohlcv": {
            "trading_date": ohlcv_row["trading_date"],
            "open": safe_float(ohlcv_row["open"], 2),
            "high": safe_float(ohlcv_row["high"], 2),
            "low": safe_float(ohlcv_row["low"], 2),
            "close": latest_close,
            "volume": ohlcv_vol,
            "delivery_qty": ohlcv_deliv_qty,
            "delivery_pct": delivery_pct,
            "turnover_cr": turnover_cr,
            "price_source": ohlcv_row["source"] if "source" in ohlcv_row.keys() else None,
            "price_basis": ohlcv_row["price_basis"] if "price_basis" in ohlcv_row.keys() else None,
            "provenance_class": ohlcv_row["provenance_class"] if "provenance_class" in ohlcv_row.keys() else None,
            "data_status": ohlcv_row["data_status"] if "data_status" in ohlcv_row.keys() else None,
            "quote_type": "EOD",
        },
        "technicals": {
            "ret_1d": ret1d,
            "ret_1d_pct": round(ret1d * 100.0, 2) if ret1d is not None else 0.0,
            "ret_5d": safe_float(factors_row["ret_5d"], 4) if factors_row else None,
            "ret_20d": safe_float(factors_row["ret_20d"], 4) if factors_row else None,
            "sma_20": sma20,
            "sma_50": sma50,
            "sma_200": sma200,
            "dist_sma200_pct": dist_sma200,
            "price_above_sma200": (latest_close > sma200) if (latest_close is not None and sma200 is not None) else False,
            "volatility_annualized": volatility_annualized,
            "beta_60d_nifty": beta_60d_nifty,
            "volume_ratio_20d": volume_ratio_20d,
            "volume_zscore_50d": volume_zscore_50d,
            "sessions_available": sessions_available,
            "delivery_pct": delivery_pct,
            "turnover_cr": turnover_cr,
            "distance_52w_high": dist_52w_h,
            "distance_52w_low": dist_52w_l,
            "pct_from_52w_high": pct_from_52w_h
        },
        "fundamentals": {
            "roe_pct": roe_pct,
            "debt_to_equity": debt_to_equity,
            "ttm_pe": ttm_pe,
            "opm_pct": opm_pct,
            "basis": fund_basis,
            "as_of_date": fund_period_end,
            "filing_date": fund_filing_date,
        },
        "fundamentals_provenance": {
            "basis": fund_basis,
            "period_end_date": fund_period_end,
            "filing_date": fund_filing_date,
        },
        "ml_forecast": ml_forecast,
        "catalyst": catalyst,
        "recent_disclosures": disclosures,
        "quarterly_statements": quarterly_statements,
        "quarterly_status": quarterly_status,
        "history_bar_count": len(history),
        "history_backfill_pending": bool(0 < len(history) < 60),
        "history_sources": {
            "first_date": history[0]["time"] if history else None,
            "last_date": history[-1]["time"] if history else None,
            "total_bars": len(history),
            "sqlite_official_bars": sqlite_official_bars,
            "sqlite_vendor_bars": sqlite_vendor_bars,
            "milz_verified_bars": milz_verified_bars,
            "archive_available": archive_available,
        },
        "history": history
    }

    return sanitize_for_json(payload)


@router.get("/stocks/{symbol}/quarterly")
@router.get("/api/v1/stocks/{symbol}/quarterly")
def get_stock_quarterly_statements(
    symbol: str,
    limit: int = 12,
    conn: sqlite3.Connection = Depends(get_db_connection)
):
    """Returns historical quarterly financial statement records (revenue, EBITDA, net profit, EPS) for an equity."""
    from src.quant.universe_audit import normalize_quarterly_statement_row

    sym = symbol.upper().strip()
    cur = conn.cursor()
    sec_row = cur.execute("SELECT sector FROM securities_master WHERE symbol = ?", (sym,)).fetchone()
    sym_sector = sec_row["sector"] if sec_row else None
    cur.execute(
        """
        SELECT period_end_date, filing_date, source_url, is_audited, revenue, ebitda, net_profit, eps, total_debt, total_equity, cash_flow_from_ops
        FROM financial_statements_quarterly
        WHERE symbol = ?
        ORDER BY period_end_date DESC
        LIMIT ?
        """,
        (sym, max(1, limit))
    )
    rows = cur.fetchall()
    return sanitize_for_json([normalize_quarterly_statement_row(r, sector=sym_sector) for r in rows])


@router.get("/stocks/{symbol}/history")
@router.get("/api/v1/stocks/{symbol}/history")
def get_stock_history(
    symbol: str,
    background_tasks: BackgroundTasks,
    limit: int = 10000,
    conn: sqlite3.Connection = Depends(get_db_connection)
):
    """
    Returns verified time series OHLCV records for lightweight-charts candlestick rendering.
    Sparse histories (< 60 verified bars) schedule background backfill without blocking the response;
    valid zero-bar NSE symbols return 202 Accepted (INGESTING) for client retry.
    """
    sym = symbol.upper().strip()
    if not re.match(r"^[A-Z0-9&_\-]{1,20}$", sym):
        raise HTTPException(status_code=400, detail=f"Invalid symbol format: '{sym}'.")

    cur = conn.cursor()
    effective_limit = max(1, limit)
    cur.execute(
        f"""
        SELECT trading_date as time, open, high, low, close, volume,
               COALESCE(provenance_class, 'EXCHANGE_OFFICIAL') as provenance_class,
               COALESCE(is_synthetic, 0) as is_synthetic
        FROM (
            SELECT trading_date, open, high, low, close, volume, provenance_class, is_synthetic
            FROM ohlcv_daily
            WHERE symbol = ? AND {sql_verified_live_analytics_filter()}
            ORDER BY trading_date DESC
            LIMIT ?
        )
        ORDER BY trading_date ASC
        """,
        (sym, effective_limit)
    )
    rows = cur.fetchall()

    if not rows:
        cur.execute("SELECT 1 FROM securities_master WHERE symbol = ? LIMIT 1", (sym,))
        known = cur.fetchone() is not None
        if not known:
            cur.execute("SELECT 1 FROM user_watchlists WHERE symbol = ? LIMIT 1", (sym,))
            known = cur.fetchone() is not None
        if not known:
            try:
                SymbolResolver().resolve_symbol(sym)
            except ValueError:
                raise HTTPException(status_code=404, detail=f"No price history found for symbol '{sym}'.")

        status_info = DynamicIngestionManager.get_ingestion_status(sym)
        if status_info.get("status") != "INGESTING":
            DynamicIngestionManager.update_ingestion_status(
                sym,
                status="INGESTING",
                progress_pct=25,
                step="QUEUED",
                detail="Symbol discovered. Ingesting 24-month historical series, fundamentals, and factors...",
            )
            background_tasks.add_task(run_dynamic_ingestion, sym)
        current_status = DynamicIngestionManager.get_ingestion_status(sym)
        return JSONResponse(
            status_code=202,
            content=sanitize_for_json({
                "status": "INGESTING",
                "symbol": sym,
                "message": "Symbol discovered. Ingesting 24-month historical series, fundamentals, and factors...",
                "progress_pct": current_status.get("progress_pct", 25),
                "step": current_status.get("step", "QUEUED"),
            }),
        )

    if len(rows) < 60:
        should_backfill = effective_limit >= 60 or len(rows) < effective_limit
        if not should_backfill:
            cur.execute(
                f"SELECT COUNT(*) FROM ohlcv_daily WHERE symbol = ? AND {sql_verified_live_analytics_filter()}",
                (sym,),
            )
            should_backfill = cur.fetchone()[0] < 60
        if should_backfill:
            _schedule_sparse_history_backfill(background_tasks, sym, conn=conn)

    history = [
        {
            "time": r["time"],
            "open": safe_float(r["open"], 2),
            "high": safe_float(r["high"], 2),
            "low": safe_float(r["low"], 2),
            "close": safe_float(r["close"], 2),
            "volume": safe_int(r["volume"]) or 0,
            "provenance_class": r["provenance_class"],
            "is_synthetic": bool(r["is_synthetic"])
        }
        for r in rows
    ]

    # Merge cold historical candlesticks from .milz archive only when verified against EXCHANGE_OFFICIAL SQLite rows
    milz_archive_path = Path("data/archive/bhavcopy_10y.milz")
    if milz_archive_path.exists():
        try:
            from src.data.price_policy import load_verified_milz_panel
            milz_df = load_verified_milz_panel(milz_archive_path, DATABASE_PATH, symbol=sym)
            if not milz_df.empty:
                merged_map: Dict[str, Dict[str, Any]] = {}
                for _, mrow in milz_df.iterrows():
                    t_str = str(mrow["trading_date"])[:10]
                    merged_map[t_str] = {
                        "time": t_str,
                        "open": safe_float(mrow["open"], 2),
                        "high": safe_float(mrow["high"], 2),
                        "low": safe_float(mrow["low"], 2),
                        "close": safe_float(mrow["close"], 2),
                        "volume": safe_int(mrow["volume"]) or 0,
                        "provenance_class": "EXCHANGE_OFFICIAL",
                        "is_synthetic": False
                    }
                # SQLite candles overwrite / supplement milz
                for item in history:
                    t_str = str(item["time"])[:10]
                    merged_map[t_str] = item

                history = [merged_map[k] for k in sorted(merged_map.keys())]
        except Exception as e:
            logger.debug(f"Milz archive candle merge in history non-fatal: {e}")

    history = _sanitize_price_continuity(history)
    if limit and len(history) > limit:
        history = history[-limit:]

    return sanitize_for_json(history)


@router.get("/stocks/{symbol}/forecast")
@router.get("/api/v1/stocks/{symbol}/forecast")
def get_stock_forecast(
    symbol: str,
    background_tasks: BackgroundTasks,
    horizon_days: int = Query(20, ge=1, le=60, description="Forecast horizon in trading days"),
    conn: sqlite3.Connection = Depends(get_db_connection)
):
    """
    Returns walk-forward econometric price forecasts with GARCH(1,1) conditional volatility
    and Ornstein-Uhlenbeck mean-reverting drift projections (80% and 95% confidence fan cones).
    """
    sym = symbol.upper().strip()
    if not re.match(r"^[A-Z0-9&_\-]{1,20}$", sym):
        raise HTTPException(status_code=400, detail=f"Invalid symbol format: '{sym}'.")

    cur = conn.cursor()
    cur.execute("SELECT 1 FROM securities_master WHERE symbol = ?", (sym,))
    sec_row = cur.fetchone()

    cur.execute("SELECT 1 FROM user_watchlists WHERE symbol = ?", (sym,))
    wl_row = cur.fetchone()

    cur.execute(f"SELECT COUNT(*) FROM ohlcv_daily WHERE symbol = ? AND {sql_verified_live_analytics_filter()}", (sym,))
    ohlcv_count = cur.fetchone()[0]
    if ohlcv_count == 0:
        cur.execute("SELECT COUNT(*) FROM ohlcv_daily WHERE symbol = ?", (sym,))
        ohlcv_count = cur.fetchone()[0]

    # If unseeded or insufficient bars (< 126), trigger dynamic ingestion
    if not (sec_row or wl_row) or ohlcv_count < 126:
        resolver = SymbolResolver()
        try:
            resolver.resolve_symbol(sym)
        except ValueError:
            raise HTTPException(
                status_code=404,
                detail=f"Symbol '{sym}' not found or not actively traded on NSE cash segment (series 'EQ')."
            )

        status_info = DynamicIngestionManager.get_ingestion_status(sym)
        if status_info.get("status") != "INGESTING":
            DynamicIngestionManager.update_ingestion_status(
                sym,
                status="INGESTING",
                progress_pct=25,
                step="QUEUED",
                detail="Symbol discovered. Ingesting historical series for econometric forecasting..."
            )
            background_tasks.add_task(run_dynamic_ingestion, sym)

        current_status = DynamicIngestionManager.get_ingestion_status(sym)
        return JSONResponse(
            status_code=202,
            content=sanitize_for_json({
                "status": "INGESTING",
                "symbol": sym,
                "message": "Symbol discovered. Ingesting historical series for econometric forecasting...",
                "progress_pct": current_status.get("progress_pct", 25),
                "step": current_status.get("step", "QUEUED")
            })
        )

    try:
        from src.quant.forecasting import EconometricForecaster
        forecaster = EconometricForecaster(DatabaseManager(DATABASE_PATH))
        forecast = forecaster.generate_forecast(sym, horizon_days=horizon_days)

        # GET request is strictly read-only (CQRS). No audit ledger mutations on read.
        return sanitize_for_json(forecast)
    except Exception as e:
        logger.error(f"Econometric forecast error for {sym}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Econometric forecasting failed: {str(e)}")


@router.get("/stocks/{symbol}/news")
@router.get("/api/v1/stocks/{symbol}/news")
@router.get("/news/{symbol}")
@router.get("/api/v1/news/{symbol}")
def get_stock_news(
    symbol: str,
    limit: int = Query(5, ge=1, le=20, description="Max news articles to return"),
    force_refresh: bool = Query(False, description="Bypass cache and fetch live RSS"),
    conn: sqlite3.Connection = Depends(get_db_connection)
):
    """
    Returns real-time news articles with dual summary and directional impact assessment (Milestone B7.5).
    Cached up to 4 hours; automatically queries structured Google News RSS if stale or missing.
    """
    sym = symbol.upper().strip()
    cur = conn.cursor()

    cur.execute("SELECT 1 FROM securities_master WHERE symbol = ?", (sym,))
    sec_row = cur.fetchone()

    cur.execute("SELECT 1 FROM user_watchlists WHERE symbol = ?", (sym,))
    wl_row = cur.fetchone()

    if not (sec_row or wl_row):
        resolver = SymbolResolver()
        try:
            resolver.resolve_symbol(sym)
        except ValueError:
            raise HTTPException(
                status_code=404,
                detail=f"Symbol '{sym}' not found in active universe or user watchlists."
            )

    try:
        from src.client.news_client import NewsClient
        client = NewsClient(DatabaseManager(DATABASE_PATH))

        # Check existing cached article count in SQLite
        cur.execute("SELECT COUNT(*) FROM equity_news_feed WHERE symbol = ?", (sym,))
        cached_count = cur.fetchone()[0]

        # On-demand live fetch if explicitly requested OR if symbol currently has 0 cached articles
        should_fetch_live = force_refresh or (cached_count == 0)
        raw_articles = client.fetch_latest_news(sym, limit=limit, days=14, force_refresh=should_fetch_live)

        articles = []
        for r in raw_articles:
            articles.append({
                "id": r["id"],
                "title": r["title"],
                "source": r.get("source", "Financial Media"),
                "published_at": r["published_at"],
                "article_url": r["article_url"],
                "summary": r.get("summary") or [],
                "impact": r.get("impact") or {
                    "direction": r.get("impact_direction", "NEUTRAL"),
                    "horizon": r.get("impact_horizon", "SHORT_TERM"),
                    "affected_drivers": r.get("impact_drivers", []),
                    "rationale": r.get("impact_rationale", ""),
                    "confidence_score": r.get("confidence_score", 1.0),
                }
            })

        return sanitize_for_json({
            "symbol": sym,
            "count": len(articles),
            "articles": articles
        })
    except Exception as e:
        logger.error(f"News retrieval error for {sym}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to fetch news feed: {str(e)}")


@router.get("/stocks/{symbol}/disclosures")
@router.get("/api/v1/stocks/{symbol}/disclosures")
def get_stock_disclosures(
    symbol: str,
    limit: int = Query(10, ge=1, le=50),
    conn: sqlite3.Connection = Depends(get_db_connection)
):
    """Returns recent corporate disclosures and exchange announcements for a symbol."""
    sym = symbol.upper().strip()
    try:
        cur = conn.cursor()
        cur.execute(
            """
            SELECT disclosure_id, broadcast_timestamp, effective_session_date,
                   category, subject, details_summary, source_url, verification_status,
                   audit_status, dividend_declared, operating_margin_pct
            FROM corporate_disclosures
            WHERE symbol = ?
            ORDER BY broadcast_timestamp DESC LIMIT ?
            """,
            (sym, limit)
        )
        disc_rows = cur.fetchall()
        disclosures = []
        for d in disc_rows:
            disclosures.append({
                "disclosure_id": d["disclosure_id"],
                "broadcast_timestamp": d["broadcast_timestamp"],
                "effective_session_date": d["effective_session_date"],
                "category": d["category"] or "GENERAL",
                "subject": d["subject"] or "Corporate Disclosure",
                "details_summary": d["details_summary"],
                "source_url": d["source_url"],
                "verification_status": d["verification_status"] or "PENDING_VERIFICATION",
                "audit_status": d["audit_status"],
                "dividend_declared": safe_float(d["dividend_declared"], 2),
                "operating_margin_pct": safe_float(d["operating_margin_pct"], 2)
            })

        # Fallback to equity_news_feed corporate filings if corporate_disclosures is empty
        if len(disclosures) == 0:
            cur.execute(
                """
                SELECT id, title, published_at, article_url AS source_url
                FROM equity_news_feed
                WHERE symbol = ? AND (title LIKE '%Announcement%' OR title LIKE '%Board%' OR title LIKE '%Result%' OR title LIKE '%Dividend%')
                ORDER BY published_at DESC LIMIT ?
                """,
                (sym, limit)
            )
            for r in cur.fetchall():
                disclosures.append({
                    "disclosure_id": f"NEWS_{r['id']}",
                    "broadcast_timestamp": r["published_at"],
                    "effective_session_date": (r["published_at"] or "")[:10],
                    "category": "EXCHANGE_ANNOUNCEMENT",
                    "subject": r["title"],
                    "details_summary": r["title"],
                    "source_url": r["source_url"],
                    "verification_status": "VERIFIED_EXCHANGE_FEED",
                    "audit_status": "AUTO_INGESTED",
                    "dividend_declared": None,
                    "operating_margin_pct": None
                })

        return sanitize_for_json(disclosures)
    except Exception as e:
        logger.error(f"Disclosures retrieval error for {sym}: {e}", exc_info=True)
        return []


# ====================================================================
# Milestone B8.0: Multi-Factor Strategy Backtest Endpoints
# ====================================================================

class BacktestRequest(BaseModel):
    strategy_name: str = Field("Quality_Momentum_Top10", description="Strategy identifier")
    start_date: str = Field("2024-01-01", description="Simulation start date (YYYY-MM-DD)")
    end_date: str = Field("2026-10-28", description="Simulation end date (YYYY-MM-DD)")
    initial_capital: float = Field(500000.0, ge=10000.0, description="Initial capital in INR")
    rebalance_frequency: str = Field("MONTHLY", description="'MONTHLY' or 'QUARTERLY'")
    top_n: int = Field(10, ge=5, le=20, description="Number of top securities to hold")
    weighting: str = Field("EQUAL_WEIGHT", description="'EQUAL_WEIGHT' or 'INVERSE_VOLATILITY'")
    slippage_bps: float = Field(5.0, ge=0.0, le=100.0, description="Slippage in basis points")


@router.post("/backtest/legacy")
@router.post("/api/v1/backtest/legacy")
def run_legacy_backtest_endpoint(
    raw_body: Dict[str, Any] = Body(...),
    _auth: str = Depends(verify_ui_session_or_api_key),
):
    """Legacy single-strategy backtest endpoint (unshadowed canonical /backtest/run lives in routes_backtest.py)."""
    request = BacktestRequest(**raw_body)
    try:
        from src.quant.backtest_engine import BacktestEngine
        engine = BacktestEngine(DatabaseManager(DATABASE_PATH))
        result = engine.run_backtest(
            strategy_name=request.strategy_name,
            start_date=request.start_date,
            end_date=request.end_date,
            initial_capital=request.initial_capital,
            rebalance_frequency=request.rebalance_frequency,
            top_n=request.top_n,
            weighting=request.weighting,
            slippage_bps=request.slippage_bps,
            save_to_db=True
        )
        return sanitize_for_json(result)
    except Exception as e:
        logger.error(f"Backtest execution error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Backtest execution failed: {str(e)}")


run_backtest_endpoint = run_legacy_backtest_endpoint


@router.get("/backtest/latest")
@router.get("/api/v1/backtest/latest")
def get_latest_backtest():
    """
    Returns the most recent backtest run and equity curve from the ledger.
    Strictly read-only: does not trigger on-the-fly execution.
    """
    try:
        db = DatabaseManager(DATABASE_PATH)
        latest = db.get_latest_backtest_run()
        if latest:
            return sanitize_for_json(latest)

        return sanitize_for_json({
            "status": "NOT_RUN",
            "run": None,
            "message": "No backtest runs found. Execute backtest pipeline via POST /api/v1/backtest/run."
        })
    except Exception as e:
        logger.error(f"Latest backtest retrieval error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to retrieve latest backtest: {str(e)}")


@router.get("/stocks/{symbol}/memo")
@router.get("/api/v1/stocks/{symbol}/memo")
def get_investment_memo(symbol: str):
    """
    Returns the synthesized institutional Investment Decision Memo for the specified symbol.
    Integrates technical trend structure, point-in-time fundamentals, news sentiment,
    and walk-forward GARCH econometric cones into a definitive one-page tearsheet memo.
    """
    try:
        from src.explanation.decision_engine import InvestmentDecisionEngine
        engine = InvestmentDecisionEngine(DatabaseManager(DATABASE_PATH))
        memo = engine.generate_memo(symbol)
        return sanitize_for_json(memo)
    except ValueError as ve:
        raise HTTPException(status_code=404, detail=str(ve))
    except Exception as e:
        logger.error(f"Investment memo generation error for {symbol}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Memo generation failed: {str(e)}")


@router.get("/system/accuracy")
@router.get("/api/v1/system/accuracy")
def get_system_accuracy():
    """
    Returns compounding ML self-evaluation accuracy metrics across historical econometric
    confidence cone containment (80% & 95%) and post-catalyst return realizations.
    """
    try:
        from src.quant.feedback_evaluator import FeedbackEvaluator
        evaluator = FeedbackEvaluator(DatabaseManager(DATABASE_PATH))
        metrics = evaluator.get_accuracy_metrics()
        return sanitize_for_json(metrics)
    except Exception as e:
        logger.error(f"System accuracy metrics retrieval error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to retrieve accuracy metrics: {str(e)}")


def build_data_readiness_report(db_path: str) -> Dict[str, Any]:
    """
    A-02 / A-03 read-only warehouse readiness & provenance diagnostic.
    Separates EXCHANGE_OFFICIAL research-eligible bars from VENDOR_ADJUSTED / VENDOR_OBSERVED
    and includes universe-wide filing completeness & anomaly counts.
    """
    from src.data.price_policy import sql_verified_research_filter
    from src.quant.universe_audit import build_universe_data_audit

    tr_filter = sql_verified_research_filter(eligibility_col="is_eligible_for_training")
    with DatabaseManager(db_path).get_readonly_connection() as conn:
        row_official = conn.execute(
            f"""
            SELECT COUNT(*), COUNT(DISTINCT symbol), MIN(trading_date), MAX(trading_date)
            FROM ohlcv_daily
            WHERE {tr_filter}
            """
        ).fetchone()
        row_vendor = conn.execute(
            """
            SELECT COUNT(*), MAX(trading_date)
            FROM ohlcv_daily
            WHERE series = 'EQ' AND provenance_class = 'VENDOR_ADJUSTED'
            """
        ).fetchone()
        row_vendor_obs = conn.execute(
            """
            SELECT COUNT(*), COUNT(DISTINCT symbol), MAX(trading_date)
            FROM ohlcv_daily
            WHERE series = 'EQ' AND provenance_class = 'VENDOR_OBSERVED' AND COALESCE(is_synthetic, 0) = 0
            """
        ).fetchone()
        row_factors = conn.execute(
            """
            SELECT COUNT(*), COUNT(DISTINCT symbol), MAX(trading_date)
            FROM quant_factors_daily
            """
        ).fetchone()
        row_tri = conn.execute(
            """
            SELECT COUNT(*), MAX(trading_date)
            FROM index_daily
            WHERE index_name = 'NIFTY 50' AND index_type = 'TRI'
            """
        ).fetchone()
        missing_factor_count = int(
            conn.execute(
                f"""
                SELECT COUNT(*)
                FROM ohlcv_daily
                WHERE {tr_filter}
                  AND NOT EXISTS (
                      SELECT 1 FROM quant_factors_daily q
                      WHERE q.symbol = ohlcv_daily.symbol AND q.trading_date = ohlcv_daily.trading_date
                  )
                """
            ).fetchone()[0]
        )

    audit_summary = build_universe_data_audit(db_path, limit=0, include_symbol_scan=False).get("summary", {})
    eligible_ohlcv_rows = int(row_official[0] or 0)
    official_symbols = int(row_official[1] or 0)
    min_official_date = row_official[2]
    latest_official_date = row_official[3]
    vendor_rows = int(row_vendor[0] or 0)
    latest_vendor_date = row_vendor[1]
    vendor_observed_rows = int(row_vendor_obs[0] or 0)
    vendor_observed_symbols = int(row_vendor_obs[1] or 0)
    latest_vendor_observed_date = row_vendor_obs[2]
    factor_rows = int(row_factors[0] or 0)
    factor_symbols = int(row_factors[1] or 0)
    latest_factor_date = row_factors[2]
    tri_rows = int(row_tri[0] or 0)
    latest_tri_date = row_tri[1]

    if eligible_ohlcv_rows == 0:
        readiness_status = "UNAVAILABLE"
    elif missing_factor_count == 0 and latest_official_date and latest_factor_date and latest_factor_date >= latest_official_date:
        readiness_status = "READY"
    else:
        readiness_status = "PARTIAL"

    return {
        "readiness_status": readiness_status,
        "official_eligible_ohlcv_rows": eligible_ohlcv_rows,
        "official_symbols": official_symbols,
        "min_official_date": min_official_date,
        "latest_official_date": latest_official_date,
        "vendor_adjusted_rows": vendor_rows,
        "latest_vendor_date": latest_vendor_date,
        "vendor_observed_rows": vendor_observed_rows,
        "vendor_observed_symbols": vendor_observed_symbols,
        "latest_vendor_observed_date": latest_vendor_observed_date,
        "factor_rows": factor_rows,
        "factor_symbols": factor_symbols,
        "latest_factor_date": latest_factor_date,
        "missing_factor_count": missing_factor_count,
        "tri_rows": tri_rows,
        "latest_tri_date": latest_tri_date,
        "active_universe_count": audit_summary.get("active_universe_count", 0),
        "common_verified_session_date": audit_summary.get("common_verified_session_date"),
        "common_verified_session_symbols": audit_summary.get("common_verified_session_symbols", 0),
        "ohlcv_covered_symbols": audit_summary.get("ohlcv_covered_symbols", 0),
        "quarterly_covered_symbols": audit_summary.get("quarterly_covered_symbols", 0),
        "quarterly_missing_symbols": audit_summary.get("quarterly_missing_symbols", 0),
        "quarterly_rows_total": audit_summary.get("quarterly_rows_total", 0),
        "quarterly_status_breakdown": audit_summary.get("quarterly_status_breakdown", {}),
        "quarterly_anomalies": audit_summary.get("quarterly_anomalies", {}),
    }


@router.get("/system/data-readiness")
@router.get("/api/v1/system/data-readiness")
def get_system_data_readiness():
    """Returns read-only official OHLCV, TRI, vendor, and factor coverage diagnostics."""
    try:
        return sanitize_for_json(build_data_readiness_report(DATABASE_PATH))
    except Exception as e:
        logger.error(f"Data readiness diagnostic error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to compute data readiness: {str(e)}")


@router.get("/system/universe-audit")
@router.get("/api/v1/system/universe-audit")
def get_system_universe_audit(
    symbol: Optional[str] = Query(None, description="Optional symbol filter"),
    issue_only: bool = Query(False, description="Return only symbols with OHLCV/factor/quarterly gaps"),
    limit: int = Query(100, ge=0, le=2000),
    offset: int = Query(0, ge=0),
):
    """Returns read-only company-by-company data quality inventory across the active universe."""
    from src.quant.universe_audit import build_universe_data_audit

    try:
        return sanitize_for_json(
            build_universe_data_audit(
                DATABASE_PATH,
                symbol=symbol,
                issue_only=issue_only,
                limit=limit,
                offset=offset,
            )
        )
    except Exception as e:
        logger.error(f"Universe data audit error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to compute universe data audit: {str(e)}")


@router.get("/system/data-coverage")
@router.get("/api/v1/system/data-coverage")
def get_system_data_coverage(
    symbol: Optional[str] = Query(None, description="Optional ticker symbol filter (e.g. DSSL, HAL)"),
    domain: Optional[str] = Query(None, description="Optional domain filter: ohlcv | quarterly | factors | reference"),
    status: Optional[str] = Query(None, description="Optional status filter: CURRENT | STALE | PARTIAL | UNAVAILABLE | PENDING | FAILED"),
    limit: int = Query(100, ge=0, le=2000),
    offset: int = Query(0, ge=0),
):
    """
    Unified API-backed domain data coverage, provenance, retry queue, and redeploy-durability inspector.
    """
    from src.quant.universe_audit import build_domain_coverage_report

    try:
        return sanitize_for_json(
            build_domain_coverage_report(
                DATABASE_PATH,
                symbol=symbol,
                domain=domain,
                status_filter=status,
                limit=limit,
                offset=offset,
            )
        )
    except Exception as e:
        logger.error(f"Domain data coverage error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to compute domain data coverage: {str(e)}")


class BackfillEnqueueBody(BaseModel):
    symbols: Optional[List[str]] = None
    domains: Optional[List[str]] = None
    priority: int = 50
    limit: int = 200
    force: bool = False


class BackfillRunBody(BaseModel):
    max_items: int = 10
    domains: Optional[List[str]] = None
    rate_limit_delay: float = 0.25
    persist_durable: bool = True


@router.post("/system/backfill/enqueue")
@router.post("/api/v1/system/backfill/enqueue")
def enqueue_domain_backfill(
    payload: Optional[BackfillEnqueueBody] = None,
    _auth: str = Depends(verify_admin_or_sync_auth),
):
    """Enqueues missing/stale (symbol, domain) units into durable data_backfill_queue."""
    from src.data.domain_pipeline import SUPPORTED_DOMAINS, enqueue_backfill_tasks

    body = payload or BackfillEnqueueBody()
    doms = [d.strip().lower() for d in (body.domains or ["quarterly", "ohlcv", "factors"]) if d.strip().lower() in SUPPORTED_DOMAINS]
    if not doms:
        raise HTTPException(status_code=400, detail="No valid domains specified.")

    db = DatabaseManager(DATABASE_PATH)
    target_syms = [s.strip().upper() for s in (body.symbols or []) if s and s.strip()]
    if not target_syms:
        with db.get_readonly_connection() as conn:
            if "quarterly" in doms:
                rows = conn.execute(
                    """
                    SELECT s.symbol FROM securities_master s
                    LEFT JOIN (
                        SELECT symbol, COUNT(*) AS cnt FROM financial_statements_quarterly GROUP BY symbol
                    ) q ON q.symbol = s.symbol
                    WHERE s.is_active = 1 AND COALESCE(q.cnt, 0) = 0
                    ORDER BY s.is_nifty50 DESC, s.symbol ASC
                    LIMIT ?
                    """,
                    (max(1, min(int(body.limit), 2000)),),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT symbol FROM securities_master
                    WHERE is_active = 1
                    ORDER BY is_nifty50 DESC, symbol ASC
                    LIMIT ?
                    """,
                    (max(1, min(int(body.limit), 2000)),),
                ).fetchall()
            target_syms = [str(r[0]) for r in rows]

    res = enqueue_backfill_tasks(
        db,
        target_syms,
        doms,
        priority=body.priority,
        force=body.force,
    )
    return sanitize_for_json(res)


@router.post("/system/backfill/run")
@router.post("/api/v1/system/backfill/run")
def run_domain_backfill_batch(
    payload: Optional[BackfillRunBody] = None,
    _auth: str = Depends(verify_admin_or_sync_auth),
):
    """Executes a bounded, rate-limited batch from data_backfill_queue with durable Azure sync."""
    from src.data.domain_pipeline import DomainDataPipeline, SUPPORTED_DOMAINS

    body = payload or BackfillRunBody()
    bounded_items = max(1, min(int(body.max_items), 50))
    doms = [d.strip().lower() for d in (body.domains or list(SUPPORTED_DOMAINS)) if d.strip().lower() in SUPPORTED_DOMAINS]
    db = DatabaseManager(DATABASE_PATH)
    pipeline = DomainDataPipeline(db)
    res = pipeline.process_queue(
        max_items=bounded_items,
        domains=doms,
        rate_limit_delay=max(0.0, min(float(body.rate_limit_delay), 5.0)),
        persist_durable=bool(body.persist_durable),
    )
    try:
        from src.api.main import invalidate_screener_cache
        invalidate_screener_cache()
    except Exception:
        pass
    return sanitize_for_json(res)


def build_deployment_consistency_report(db_path: str = DATABASE_PATH) -> Dict[str, Any]:
    """
    Post-deploy / cold-start consistency inspector verifying screener universe coverage,
    mixed-date partial-sync resilience, flagship chart depth (<60 vs >=200 bars), and
    execution policy status.
    """
    from src.quant.screener import FactorScreener
    from src.quant.policy_optimizer import load_optimal_execution_policy_with_status
    from src.quant.regime_hmm import load_regime_hmm_state

    db = DatabaseManager(db_path)
    screener = FactorScreener(db)
    common_df = screener.screen(mode="common_session", limit=5000)
    latest_df = screener.screen(mode="latest_available", limit=5000)

    common_cnt = int(len(common_df))
    latest_cnt = int(len(latest_df))
    common_session_date = (
        str(common_df["trading_date"].iloc[0])
        if not common_df.empty and "trading_date" in common_df.columns
        else None
    )
    coverage_ratio = round(common_cnt / max(latest_cnt, 1), 4) if latest_cnt > 0 else 0.0

    flagship = ("HAL", "RELIANCE", "TCS", "INFY", "HDFCBANK")
    chart_depth: Dict[str, int] = {}
    with db.get_readonly_connection() as conn:
        for sym in flagship:
            row = conn.execute(
                f"SELECT COUNT(*) FROM ohlcv_daily WHERE symbol = ? AND {sql_verified_live_analytics_filter()}",
                (sym,),
            ).fetchone()
            chart_depth[sym] = int(row[0]) if row else 0
        latest_ohlcv = conn.execute(
            f"SELECT MAX(trading_date), COUNT(*), COUNT(DISTINCT symbol) FROM ohlcv_daily WHERE {sql_verified_live_analytics_filter()}"
        ).fetchone()

    active_reg = load_regime_hmm_state().get("latest_regime", "HIGH_VOL_CHOP")
    _, pol_status = load_optimal_execution_policy_with_status(regime=active_reg, ticket_size=5000.0)

    issues: List[str] = []
    if latest_cnt > 0 and coverage_ratio < 0.5:
        issues.append(f"SCREENER_COVERAGE_COLLAPSE:{common_cnt}/{latest_cnt}")
    sparse_flagship = [s for s, cnt in chart_depth.items() if 0 < cnt < 60]
    if sparse_flagship:
        issues.append(f"SPARSE_FLAGSHIP_CHARTS:{','.join(sparse_flagship)}")
    if pol_status not in ("OK",):
        issues.append(f"EXECUTION_POLICY_STATUS:{pol_status}")

    return {
        "status": "OK" if not issues else "WARN",
        "issues": issues,
        "screener": {
            "common_session_date": common_session_date,
            "common_session_verified_count": common_cnt,
            "latest_available_count": latest_cnt,
            "coverage_ratio": coverage_ratio,
        },
        "ohlcv_live": {
            "max_trading_date": latest_ohlcv[0] if latest_ohlcv else None,
            "total_rows": int(latest_ohlcv[1]) if latest_ohlcv else 0,
            "distinct_symbols": int(latest_ohlcv[2]) if latest_ohlcv else 0,
        },
        "flagship_chart_bars": chart_depth,
        "execution_policy": {"regime": active_reg, "status": pol_status},
    }


@router.get("/system/deployment-consistency")
@router.get("/api/v1/system/deployment-consistency")
def get_system_deployment_consistency():
    """Post-deploy consistency check for screener coverage, chart depth, and policy state."""
    try:
        return sanitize_for_json(build_deployment_consistency_report(DATABASE_PATH))
    except Exception as e:
        logger.error(f"Deployment consistency check error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to compute deployment consistency: {str(e)}")



class IngestRequestBody(BaseModel):
    symbols: Optional[List[str]] = None


def _get_rss_mb() -> float:
    """Reads current process resident set size in megabytes from /proc/self/statm."""
    try:
        with open("/proc/self/statm", "r") as f:
            fields = f.read().split()
            rss_pages = int(fields[1])
            page_size = os.sysconf("SC_PAGE_SIZE")
            return (rss_pages * page_size) / (1024 * 1024)
    except Exception:
        return 0.0


_CLOUD_INGEST_TRIGGER_LOCK = threading.Lock()


def run_cloud_safe_ingestion(target_symbols: Optional[List[str]] = None) -> None:
    """
    Background worker for asynchronous market ingestion.
    Render OOM-Protected:
    1. If GITHUB_TOKEN / GH_PAT is present, dispatches cloud_eod_sync.yml (EOD ingestion only).
    2. Otherwise in CLOUD_LIGHTWEIGHT_MODE, caps to Watchlist + Portfolio + Top 25 Nifty (<=35 symbols).
    3. Halts gracefully if RSS crosses 320 MB or job timeout expires.
    """
    global _CLOUD_INGEST_STATUS
    import sys
    import time
    import math
    import gc
    import requests
    import pandas as pd
    from src.storage.hydration import is_cloud_lightweight_mode
    from src.pipeline.universe_ingestion import UniverseIngestionManager
    from src.tasks.catalyst_engine import catalyst_engine
    
    t0 = time.time()
    t0_mono = time.monotonic()
    started_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    logger.info("[CLOUD-INGEST] Starting background cloud-safe market ingestion...")
    sys.stdout.flush()

    # 1. Check for GitHub Actions Dispatch if configured on Render
    gh_token = os.getenv("GITHUB_TOKEN") or os.getenv("GH_PAT")
    gh_repo = os.getenv("GITHUB_REPOSITORY", "sid1887/Market_Intelligence_Lab")
    eod_workflow = os.getenv("MIL_EOD_WORKFLOW_FILE", "cloud_eod_sync.yml")
    dispatch_attempted = False
    dispatch_error: Optional[str] = None
    if gh_token and not target_symbols:
        dispatch_attempted = True
        logger.info(f"[CLOUD-INGEST] GITHUB_TOKEN detected. Dispatching {eod_workflow} on {gh_repo}...")
        dispatch_url = f"https://api.github.com/repos/{gh_repo}/actions/workflows/{eod_workflow}/dispatches"
        try:
            gh_resp = requests.post(
                dispatch_url,
                headers={
                    "Authorization": f"Bearer {gh_token}",
                    "Accept": "application/vnd.github.v3+json",
                },
                json={"ref": "main"},
                timeout=10
            )
            if gh_resp.status_code in (200, 204):
                now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
                _CLOUD_INGEST_STATUS.clear()
                _CLOUD_INGEST_STATUS.update({
                    "status": "dispatched",
                    "stage": "DISPATCH_ACCEPTED",
                    "workflow": eod_workflow,
                    "workflow_purpose": "EOD_MARKET_INGESTION",
                    "workflow_status": "DISPATCH_ACCEPTED",
                    "dispatch_attempted": True,
                    "dispatch_accepted": True,
                    "data_ready": False,
                    "exchange_official_ready": False,
                    "ml_promoted": False,
                    "progress": 1,
                    "total": 1,
                    "started_at": started_iso,
                    "last_progress_at": now_iso,
                    "elapsed_sec": round(time.time() - t0, 1),
                    "message": (
                        f"EOD workflow {eod_workflow} dispatch accepted by GitHub Actions; "
                        "runner execution proceeds asynchronously (data synchronization and ML evaluation are not yet verified)."
                    ),
                })
                logger.info(f"[CLOUD-INGEST] Dispatch accepted for {eod_workflow} via GitHub Actions.")
                return
            else:
                dispatch_error = f"HTTP {gh_resp.status_code}: {gh_resp.text[:160]}"
                logger.warning(f"[CLOUD-INGEST] GitHub dispatch returned {dispatch_error}. Falling back to in-process lightweight ingest.")
        except Exception as dispatch_err:
            dispatch_error = str(dispatch_err)[:160]
            logger.warning(f"[CLOUD-INGEST] GitHub Actions dispatch failed: {dispatch_err}. Falling back to in-process lightweight ingest.")

    manager = UniverseIngestionManager(DATABASE_PATH)
    is_lightweight = is_cloud_lightweight_mode()

    total_symbols = 0
    total_batches = 0
    all_provider_errors: List[str] = []
    all_unavailable: List[str] = []
    attempted_count_total = 0
    fetched_count_total = 0
    persisted_count_total = 0
    bars_inserted_total = 0
    quarantined_bars_total = 0
    batches_completed = 0
    done_count_total = 0
    last_processed_symbol: Optional[str] = None
    batch_started_at: Optional[str] = None
    batch_finished_at: Optional[str] = None
    last_progress_at: Optional[str] = started_iso
    rss_halted = False
    job_timed_out = False
    factor_refresh_error: Optional[str] = None

    try:
        if target_symbols and len(target_symbols) > 0:
            priority_symbols = [s.strip().upper() for s in target_symbols if s.strip()]
        else:
            with manager.db.get_connection() as conn:
                wl_rows = [r[0] for r in conn.execute("SELECT DISTINCT symbol FROM user_watchlists").fetchall()]
                pf_rows = [r[0] for r in conn.execute("SELECT DISTINCT symbol FROM portfolio_positions WHERE quantity > 0").fetchall()]
                
                if is_lightweight:
                    # In CLOUD_LIGHTWEIGHT_MODE without GitHub dispatch: strictly cap to Watchlist + Portfolio + Top 25 Liquid Nifty (<= 35 total)
                    nifty_rows = [r[0] for r in conn.execute("""
                        SELECT symbol FROM securities_master 
                        WHERE is_active = 1 AND is_nifty50 = 1
                        ORDER BY symbol ASC
                        LIMIT 25
                    """).fetchall()]
                    priority_symbols = list(dict.fromkeys(wl_rows + pf_rows + nifty_rows))[:35]
                else:
                    all_rows = [r[0] for r in conn.execute("""
                        SELECT symbol FROM securities_master 
                        WHERE is_active = 1 
                        ORDER BY is_nifty50 DESC, symbol ASC
                    """).fetchall()]
                    priority_symbols = list(dict.fromkeys(wl_rows + pf_rows + all_rows))

            if not priority_symbols:
                priority_symbols = ["RELIANCE", "TCS", "HDFCBANK", "INFY", "SUZLON", "TRIDENT", "FEDERALBNK", "UNIONBANK"]

        total_symbols = len(priority_symbols)
        batch_size = 10 if is_lightweight else 150
        total_batches = math.ceil(total_symbols / batch_size)

        batch_timeout_sec = float(os.getenv("MIL_INGEST_BATCH_TIMEOUT_SECONDS", "45.0"))
        job_timeout_sec = float(os.getenv("MIL_INGEST_JOB_TIMEOUT_SECONDS", "180.0"))
        _CLOUD_INGEST_STATUS.clear()
        _CLOUD_INGEST_STATUS.update({
            "status": "running",
            "stage": "BATCH_SYNC",
            "progress": 0,
            "total": total_symbols,
            "requested_count": total_symbols,
            "attempted_count": 0,
            "fetched_count": 0,
            "persisted_count": 0,
            "quarantined_bars": 0,
            "current_batch": 0,
            "total_batches": total_batches,
            "last_symbol": None,
            "started_at": started_iso,
            "_started_monotonic": t0_mono,
            "batch_started_at": None,
            "batch_finished_at": None,
            "last_progress_at": started_iso,
            "elapsed_sec": 0.0,
            "dispatch_attempted": dispatch_attempted,
            "dispatch_accepted": False if dispatch_attempted else None,
            "dispatch_error": dispatch_error,
            "message": f"Ingesting {total_symbols} priority equities across {total_batches} batches..."
        })
        logger.info(f"[CLOUD-INGEST] Processing {total_symbols} symbols in {total_batches} batches of {batch_size} (lightweight={is_lightweight}, batch_timeout={batch_timeout_sec}s, job_timeout={job_timeout_sec}s)...")
        sys.stdout.flush()

        from src.data.universe_expander import ingest_symbols_parallel
        from src.data.price_policy import sql_verified_live_analytics_filter

        def _remaining_job_seconds() -> float:
            return max(0.0, job_timeout_sec - (time.monotonic() - t0_mono))

        def _deadline_exceeded() -> bool:
            return (time.monotonic() - t0_mono) >= job_timeout_sec

        for b_idx in range(total_batches):
            if _deadline_exceeded():
                logger.warning(f"[CLOUD-INGEST] Overall job deadline ({job_timeout_sec}s) reached before batch {b_idx + 1}. Halting.")
                job_timed_out = True
                break

            # Check RSS guard before each batch (skipped during unit testing unless explicitly enabled)
            current_rss = _get_rss_mb()
            if current_rss > 320.0 and not os.environ.get("PYTEST_CURRENT_TEST"):
                logger.warning(f"[CLOUD-INGEST] RSS memory limit reached ({current_rss:.1f} MB > 320 MB limit). Halting batch ingestion gracefully to protect container.")
                rss_halted = True
                break

            start_i = b_idx * batch_size
            chunk = priority_symbols[start_i:start_i + batch_size]
            done_count = min(start_i + len(chunk), total_symbols)
            batch_started_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
            attempted_count_total += len(chunk)
            _CLOUD_INGEST_STATUS.update({
                "current_batch": b_idx + 1,
                "attempted_count": attempted_count_total,
                "batch_started_at": batch_started_at,
                "batch_finished_at": None,
                "last_progress_at": batch_started_at,
                "elapsed_sec": round(time.monotonic() - t0_mono, 1),
                "message": f"Batch {b_idx + 1}/{total_batches} • Fetching {chunk[0]}..{chunk[-1]}...",
            })

            logger.info(f"[CLOUD-INGEST] Batch {b_idx + 1}/{total_batches} ({len(chunk)} symbols: {chunk[0]}..{chunk[-1]}) — progress {done_count}/{total_symbols} — RSS: {current_rss:.1f} MB")
            sys.stdout.flush()

            try:
                effective_batch_timeout = min(batch_timeout_sec, max(0.05, _remaining_job_seconds()))
                batch_res = ingest_symbols_parallel(
                    manager.db,
                    chunk,
                    max_workers=2,
                    chunk_size=len(chunk),
                    period="5d",
                    batch_timeout_seconds=effective_batch_timeout,
                )
                if isinstance(batch_res, dict):
                    all_provider_errors.extend(batch_res.get("provider_errors") or [])
                    all_unavailable.extend(batch_res.get("unavailable_symbols") or [])
                    fetched_n = int(batch_res.get("fetched_symbols") if batch_res.get("fetched_symbols") is not None else (batch_res.get("symbols_processed") or 0))
                    persisted_n = int(batch_res.get("persisted_symbols") if batch_res.get("persisted_symbols") is not None else fetched_n)
                    accepted_n = int(batch_res.get("accepted_bars") if batch_res.get("accepted_bars") is not None else (batch_res.get("bars_inserted") or 0))
                    quarantined_n = int(batch_res.get("quarantined_bars") or 0)
                    fetched_count_total += fetched_n
                    persisted_count_total += persisted_n
                    bars_inserted_total += accepted_n
                    quarantined_bars_total += quarantined_n
            except Exception as e:
                logger.warning(f"[CLOUD-INGEST] Batch {b_idx + 1} partial failure: {e}")
                all_provider_errors.append(str(e)[:160])
                sys.stdout.flush()

            batch_finished_at = datetime.datetime.now(datetime.timezone.utc).isoformat()
            last_progress_at = batch_finished_at
            batches_completed = b_idx + 1
            done_count_total = done_count
            last_processed_symbol = chunk[-1]
            _CLOUD_INGEST_STATUS.update({
                "progress": done_count,
                "current_batch": batches_completed,
                "last_symbol": last_processed_symbol,
                "elapsed_sec": round(time.monotonic() - t0_mono, 1),
                "batch_started_at": batch_started_at,
                "batch_finished_at": batch_finished_at,
                "last_progress_at": last_progress_at,
                "requested_count": total_symbols,
                "attempted_count": attempted_count_total,
                "fetched_count": fetched_count_total,
                "persisted_count": persisted_count_total,
                "unavailable_count": len(set(all_unavailable)),
                "failed_count": len(all_provider_errors),
                "bars_inserted": bars_inserted_total,
                "accepted_bars": bars_inserted_total,
                "quarantined_bars": quarantined_bars_total,
                "provider_errors": all_provider_errors[:25],
                "unavailable_symbols": sorted(set(all_unavailable))[:100],
                "message": f"Batch {batches_completed}/{total_batches} • Synced {done_count}/{total_symbols} equities ({last_processed_symbol})..."
            })
            gc.collect()
            if _deadline_exceeded():
                logger.warning(f"[CLOUD-INGEST] Overall job deadline ({job_timeout_sec}s) reached after batch {batches_completed}/{total_batches}. Halting.")
                job_timed_out = True
                break

        if not job_timed_out and not rss_halted and _deadline_exceeded():
            job_timed_out = True

        # Fast SQL/Pandas calculation over last 250 verified bars (never interrupt an active SQLite write transaction)
        if job_timed_out or rss_halted:
            logger.warning("[CLOUD-INGEST] Skipping factor refresh because job halted early (timeout/RSS).")
            sys.stdout.flush()
        else:
            _CLOUD_INGEST_STATUS["stage"] = "FACTOR_REFRESH"
            _CLOUD_INGEST_STATUS["message"] = "Calculating technical factors and 20D returns..."
            logger.info("[CLOUD-INGEST] Vectorized refresh of 20D returns & SMAs in quant_factors_daily...")
            sys.stdout.flush()

            try:
                verified_filter = sql_verified_live_analytics_filter()
                with manager.db.get_connection() as conn:
                    df = pd.read_sql_query(f"""
                        SELECT symbol, trading_date,
                               COALESCE(NULLIF(adj_close, 0), close) AS effective_close,
                               COALESCE(provenance_class, '') AS provenance_class
                        FROM ohlcv_daily
                        WHERE {verified_filter}
                          AND COALESCE(NULLIF(adj_close, 0), close) > 0
                          AND trading_date >= (
                              SELECT date(MAX(trading_date), '-400 days')
                              FROM ohlcv_daily
                              WHERE {verified_filter}
                          )
                        ORDER BY symbol, trading_date ASC
                    """, conn)

                factor_updates = []
                now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
                for sym, group in df.groupby("symbol"):
                    group = group.dropna(subset=["effective_close"])
                    group = group[group["effective_close"] > 0]
                    if len(group) < 2:
                        continue
                    group = group.tail(250)
                    closes = group["effective_close"].astype(float).values
                    dates = group["trading_date"].values
                    provs = group["provenance_class"].tolist()
                    trailing_official_count = 0
                    for prov in reversed(provs):
                        if prov == "EXCHANGE_OFFICIAL":
                            trailing_official_count += 1
                        else:
                            break
                    lookback_is_official = int(trailing_official_count >= 200)
                    ret_1d = float(closes[-1] / closes[-2] - 1.0)
                    ret_5d = float(closes[-1] / closes[-6] - 1.0) if len(closes) >= 6 else None
                    ret_20d = float(closes[-1] / closes[-21] - 1.0) if len(closes) >= 21 else None
                    sma_20 = float(closes[-20:].mean()) if len(closes) >= 20 else None
                    sma_50 = float(closes[-50:].mean()) if len(closes) >= 50 else None
                    sma_200 = float(closes[-200:].mean()) if len(closes) >= 200 else None
                    factor_updates.append((
                        sym, str(dates[-1]), trailing_official_count, lookback_is_official,
                        ret_1d, ret_5d, ret_20d, sma_20, sma_50, sma_200, now_iso,
                    ))

                if _deadline_exceeded():
                    logger.warning(f"[CLOUD-INGEST] Job deadline ({job_timeout_sec}s) reached before factor persistence; skipping write transaction.")
                    job_timed_out = True
                elif factor_updates:
                    with manager.db.write_transaction() as conn:
                        conn.executemany("""
                            INSERT INTO quant_factors_daily (
                                symbol, trading_date, sessions_available, burn_in_complete,
                                ret_1d, ret_5d, ret_20d, sma_20, sma_50, sma_200, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(symbol, trading_date) DO UPDATE SET
                                sessions_available=excluded.sessions_available,
                                burn_in_complete=excluded.burn_in_complete,
                                ret_1d=excluded.ret_1d,
                                ret_5d=excluded.ret_5d,
                                ret_20d=excluded.ret_20d,
                                sma_20=excluded.sma_20,
                                sma_50=excluded.sma_50,
                                sma_200=excluded.sma_200,
                                updated_at=excluded.updated_at
                            WHERE NOT EXISTS (
                                SELECT 1 FROM ohlcv_daily o
                                WHERE o.symbol = excluded.symbol
                                  AND o.trading_date = excluded.trading_date
                                  AND COALESCE(o.provenance_class, '') = 'EXCHANGE_OFFICIAL'
                                  AND quant_factors_daily.ret_20d IS NOT NULL
                                  AND quant_factors_daily.vol_20d_annualized IS NOT NULL
                            )
                        """, factor_updates)
                    logger.info(f"[CLOUD-INGEST] Fast vectorized factors refreshed for {len(factor_updates)} symbols.")
                    sys.stdout.flush()
                    if _deadline_exceeded():
                        logger.warning(f"[CLOUD-INGEST] Job deadline ({job_timeout_sec}s) exceeded after factor write transaction committed.")
                        job_timed_out = True
            except Exception as fe:
                factor_refresh_error = str(fe)[:200]
                logger.warning(f"[CLOUD-INGEST] Fast factor calculation error: {fe}")
                sys.stdout.flush()

        # Invalidate in-memory screener cache (O(1) safe cleanup even if job timed out)
        try:
            from src.api.main import invalidate_screener_cache
            invalidate_screener_cache()
        except Exception:
            pass

        durable_persisted = False
        durable_flush_info: Optional[Dict[str, Any]] = None
        if bars_inserted_total > 0 or not factor_refresh_error:
            try:
                from src.data.domain_pipeline import record_domain_watermark
                from src.storage.durable_state import flush_domain_deltas_sync, mark_domain_dirty

                wm_ts = datetime.datetime.now(datetime.timezone.utc).isoformat()
                for sym_u in sorted(set(all_unavailable))[:50]:
                    record_domain_watermark(
                        manager.db,
                        sym_u,
                        "ohlcv",
                        source="yfinance_expander",
                        provenance_class="NONE",
                        status="UNAVAILABLE",
                        rows_count=0,
                        attempt_at=wm_ts,
                        last_error="UNAVAILABLE_FROM_PROVIDER",
                        error_code="UPSTREAM_EMPTY",
                        now_iso=wm_ts,
                    )
                if bars_inserted_total > 0:
                    mark_domain_dirty(["ohlcv", "factors"])
                    durable_flush_info = flush_domain_deltas_sync(["ohlcv", "factors"])
                    durable_persisted = bool(isinstance(durable_flush_info, dict) and durable_flush_info.get("synced"))
            except Exception as dur_err:
                logger.debug(f"[CLOUD-INGEST] Durable domain delta flush note: {dur_err}")

        if not job_timed_out and not rss_halted and _deadline_exceeded():
            job_timed_out = True

        # Scan for real-time catalysts and dispatch burst-capped push (max 2 individual + 1 digest)
        if job_timed_out or rss_halted:
            logger.warning("[CLOUD-INGEST] Skipping post-ingest catalyst scan because job halted early (timeout/RSS).")
        else:
            try:
                catalyst_engine.run_intraday_scan(max_push_alerts=2)
            except Exception as e:
                logger.warning(f"Catalyst scan post-ingest error: {e}")
            if _deadline_exceeded():
                logger.warning(f"[CLOUD-INGEST] Job deadline ({job_timeout_sec}s) exceeded during post-ingest catalyst scan.")
                job_timed_out = True
            
        elapsed = round(time.monotonic() - t0_mono, 1)
        unique_unavailable = sorted(set(all_unavailable))
        failed_count = len(all_provider_errors) + (1 if factor_refresh_error else 0)
        if rss_halted:
            final_status = "incomplete"
            final_stage = "RSS_HALTED"
            final_msg = f"Market ingestion halted early by RSS guard ({batches_completed}/{total_batches} batches) in {elapsed}s."
        elif job_timed_out:
            final_status = "incomplete"
            final_stage = "JOB_TIMEOUT"
            final_msg = f"Market ingestion halted by job deadline ({batches_completed}/{total_batches} batches) in {elapsed}s."
        elif bars_inserted_total == 0 and (all_provider_errors or unique_unavailable or quarantined_bars_total > 0 or factor_refresh_error):
            final_status = "failed"
            final_stage = "FAILED"
            final_msg = (
                f"Market ingestion failed: 0 accepted bars ({failed_count} error(s), "
                f"{len(unique_unavailable)} unavailable, {quarantined_bars_total} quarantined) in {elapsed}s."
            )
        elif all_provider_errors or unique_unavailable or quarantined_bars_total > 0 or factor_refresh_error or persisted_count_total < total_symbols:
            final_status = "partial"
            final_stage = "COMPLETED_WITH_ERRORS"
            final_msg = (
                f"Market ingestion completed with partial/vendor issues in {elapsed}s "
                f"(persisted={persisted_count_total}/{total_symbols}, fetched={fetched_count_total}, "
                f"quarantined={quarantined_bars_total}, unavailable={len(unique_unavailable)}, errors={failed_count})."
            )
        else:
            final_status = "completed"
            final_stage = "COMPLETED"
            final_msg = f"Provisional vendor sync completed in {elapsed}s (exchange-official EOD pending)."

        data_ready = bool(
            total_symbols > 0
            and persisted_count_total >= total_symbols
            and bars_inserted_total > 0
            and not rss_halted
            and not job_timed_out
            and failed_count == 0
            and len(unique_unavailable) == 0
            and quarantined_bars_total == 0
        )

        finished_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        _CLOUD_INGEST_STATUS.clear()
        _CLOUD_INGEST_STATUS.update({
            "status": final_status,
            "stage": final_stage,
            "progress": done_count_total,
            "total": total_symbols,
            "requested_count": total_symbols,
            "attempted_count": attempted_count_total,
            "fetched_count": fetched_count_total,
            "persisted_count": persisted_count_total,
            "unavailable_count": len(unique_unavailable),
            "failed_count": failed_count,
            "bars_inserted": bars_inserted_total,
            "accepted_bars": bars_inserted_total,
            "quarantined_bars": quarantined_bars_total,
            "rss_halted": rss_halted,
            "job_timed_out": job_timed_out,
            "data_ready": data_ready,
            "vendor_sync_ready": data_ready,
            "exchange_official_ready": False,
            "readiness_scope": "PROVISIONAL_VENDOR_SYNC" if data_ready else "NOT_READY",
            "durable_persisted": durable_persisted,
            "durable_flush": durable_flush_info,
            "ml_promoted": False,
            "dispatch_attempted": dispatch_attempted,
            "dispatch_accepted": False if dispatch_attempted else None,
            "dispatch_error": dispatch_error,
            "factor_refresh_error": factor_refresh_error,
            "provider_errors": all_provider_errors[:25],
            "unavailable_symbols": unique_unavailable[:100],
            "current_batch": batches_completed,
            "total_batches": total_batches,
            "last_symbol": last_processed_symbol,
            "started_at": started_iso,
            "batch_started_at": batch_started_at,
            "batch_finished_at": batch_finished_at,
            "last_progress_at": finished_iso,
            "elapsed_sec": elapsed,
            "message": final_msg,
        })
        logger.info(
            f"[CLOUD-INGEST] Finished status={final_status} in {elapsed}s "
            f"(fetched={fetched_count_total}/{total_symbols}, unavailable={len(unique_unavailable)}, errors={failed_count})."
        )
        sys.stdout.flush()
    except Exception as e:
        logger.error(f"[CLOUD-INGEST] Fatal error in market ingestion: {e}", exc_info=True)
        sys.stdout.flush()
        unique_unavailable = sorted(set(all_unavailable))
        failed_count = len(all_provider_errors) + (1 if factor_refresh_error else 0) + 1
        fatal_status = "incomplete" if batches_completed > 0 else "failed"
        _CLOUD_INGEST_STATUS.clear()
        _CLOUD_INGEST_STATUS.update({
            "status": fatal_status,
            "stage": "FAILED",
            "error_code": "INGESTION_INTERNAL_ERROR",
            "progress": done_count_total,
            "total": total_symbols,
            "requested_count": total_symbols,
            "attempted_count": attempted_count_total,
            "fetched_count": fetched_count_total,
            "persisted_count": persisted_count_total,
            "unavailable_count": len(unique_unavailable),
            "failed_count": failed_count,
            "bars_inserted": bars_inserted_total,
            "rss_halted": rss_halted,
            "data_ready": False,
            "vendor_sync_ready": False,
            "exchange_official_ready": False,
            "readiness_scope": "NOT_READY",
            "ml_promoted": False,
            "factor_refresh_error": factor_refresh_error,
            "provider_errors": all_provider_errors[:25],
            "unavailable_symbols": unique_unavailable[:100],
            "current_batch": batches_completed,
            "total_batches": total_batches,
            "last_symbol": last_processed_symbol,
            "started_at": started_iso,
            "batch_started_at": batch_started_at,
            "batch_finished_at": batch_finished_at,
            "last_progress_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "elapsed_sec": round(time.monotonic() - t0_mono, 1),
            "message": "Market ingestion failed due to an internal error. Check server logs for details.",
        })
    finally:
        gc.collect()


@router.get("/ingest/status")
@router.get("/api/v1/ingest/status")
def get_ingest_status():
    """Returns dynamic market ingestion progress and status with live elapsed_sec while running."""
    import time

    st = dict(_CLOUD_INGEST_STATUS)
    started_mono = st.pop("_started_monotonic", None)
    is_running = (st.get("status") == "running")
    if is_running and isinstance(started_mono, (int, float)):
        st["elapsed_sec"] = round(max(0.0, time.monotonic() - float(started_mono)), 1)
    st["is_running"] = is_running
    st["processed_symbols"] = st.get("progress", 0)
    st["latest_symbol"] = st.get("last_symbol")
    return sanitize_for_json(st)


@router.post("/system/ingest")
@router.post("/api/v1/system/ingest")
@router.post("/ingest")
@router.post("/api/v1/ingest")
def trigger_system_ingest(
    response: Response,
    background_tasks: BackgroundTasks,
    payload: Optional[IngestRequestBody] = None,
    background: bool = Query(True, description="Run ingestion in background asynchronously"),
    _auth: str = Depends(verify_admin_or_sync_auth),
):
    """
    Executes dynamic market ingestion.
    If background=False, runs synchronously and returns 200 OK.
    If background=True, returns 202 Accepted in < 100ms.
    Guards against duplicate concurrent runs.
    """
    global _CLOUD_INGEST_STATUS
    from src.storage.hydration import is_cloud_lightweight_mode

    if not background:
        from src.pipeline.universe_ingestion import UniverseIngestionManager
        mgr = UniverseIngestionManager()
        target_syms = payload.symbols if payload else None
        res = mgr.execute_universe_ingestion()
        response.status_code = 200
        return sanitize_for_json(res)

    with _CLOUD_INGEST_TRIGGER_LOCK:
        if _CLOUD_INGEST_STATUS.get("status") == "running":
            response.status_code = 202
            return sanitize_for_json({
                **_CLOUD_INGEST_STATUS,
                "job_id": "cloud-sync",
                "already_running": True,
                "message": "Market ingestion job is already running."
            })

        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        _CLOUD_INGEST_STATUS.clear()
        _CLOUD_INGEST_STATUS.update({
            "status": "running",
            "stage": "QUEUED",
            "progress": 0,
            "total": 0,
            "started_at": now_iso,
            "_started_monotonic": time.monotonic(),
            "last_progress_at": now_iso,
            "elapsed_sec": 0.0,
            "message": "Market ingestion queued for execution...",
        })

    target_syms = payload.symbols if payload else None
    background_tasks.add_task(run_cloud_safe_ingestion, target_symbols=target_syms)
    response.status_code = 202
    return sanitize_for_json({
        "status": "running",
        "job_id": "cloud-sync",
        "message": "Incremental market sync started in background.",
        "mode": "TARGET_SYMBOLS" if target_syms else ("CLOUD_LIGHTWEIGHT_MODE" if is_cloud_lightweight_mode() else "FULL_UNIVERSE")
    })


@router.get("/stocks/{symbol}/bundle")
@router.get("/api/v1/stocks/{symbol}/bundle")
def get_stock_bundle(
    symbol: str,
    background_tasks: BackgroundTasks,
    horizon_days: int = Query(20, ge=1, le=60, description="Forecast horizon"),
    conn: sqlite3.Connection = Depends(get_db_connection)
):
    """
    Returns tearsheet, forecast, memo, and news in a single unified JSON payload.
    Reuses connection and executes on-demand yfinance backfill once if ohlcv_count < 60.
    """
    sym = symbol.upper().strip()
    if not re.match(r"^[A-Z0-9&_\-]{1,20}$", sym):
        raise HTTPException(status_code=400, detail=f"Invalid symbol format: '{sym}'.")

    t_bundle_start = time.perf_counter()

    # 1. Tearsheet (handles OHLCV lookup + background backfill scheduling if 0 < count < 60)
    t_ts_start = time.perf_counter()
    tearsheet = get_stock_tearsheet(sym, background_tasks, conn)
    if isinstance(tearsheet, JSONResponse):
        tearsheet_data = json.loads(tearsheet.body.decode("utf-8"))
    else:
        tearsheet_data = tearsheet
    tearsheet_ms = round((time.perf_counter() - t_ts_start) * 1000.0, 2)

    resolved_db = _resolve_conn_db_path(conn)
    db_mgr = DatabaseManager(resolved_db if resolved_db else DATABASE_PATH)

    # 2. Forecast
    t_fc_start = time.perf_counter()
    forecast_data = None
    try:
        from src.quant.forecasting import EconometricForecaster
        forecaster = EconometricForecaster(db_mgr)
        forecast_data = forecaster.generate_forecast(sym, horizon_days=horizon_days)
    except Exception as e:
        logger.warning(f"Bundle forecast generation non-fatal error for {sym}: {e}")
        forecast_data = {"error": str(e), "cones": None}
    forecast_ms = round((time.perf_counter() - t_fc_start) * 1000.0, 2)

    # 3. Investment Memo (reuse 20D forecast when available to avoid duplicate GARCH/OU work)
    t_memo_start = time.perf_counter()
    memo_data = None
    try:
        from src.explanation.decision_engine import InvestmentDecisionEngine
        engine = InvestmentDecisionEngine(db_mgr)
        reusable_fc = (
            forecast_data
            if horizon_days == 20 and isinstance(forecast_data, dict) and forecast_data.get("projections")
            else None
        )
        memo_data = engine.generate_memo(sym, precomputed_forecast=reusable_fc)
    except Exception as e:
        logger.warning(f"Bundle memo generation non-fatal error for {sym}: {e}")
        memo_data = {"error": str(e), "memo": "Investment memo generation pending sufficient history."}
    memo_ms = round((time.perf_counter() - t_memo_start) * 1000.0, 2)

    # 4. News
    t_news_start = time.perf_counter()
    news_data = []
    try:
        news_data = get_stock_news(sym, limit=5, force_refresh=False, conn=conn)
    except Exception as e:
        logger.warning(f"Bundle news retrieval non-fatal error for {sym}: {e}")
        news_data = []
    news_ms = round((time.perf_counter() - t_news_start) * 1000.0, 2)

    total_ms = round((time.perf_counter() - t_bundle_start) * 1000.0, 2)
    timings_ms = {
        "tearsheet_ms": tearsheet_ms,
        "forecast_ms": forecast_ms,
        "memo_ms": memo_ms,
        "news_ms": news_ms,
        "total_ms": total_ms,
    }
    ml_forecast = tearsheet_data.get("ml_forecast") if isinstance(tearsheet_data, dict) else None
    catalyst = tearsheet_data.get("catalyst") if isinstance(tearsheet_data, dict) else None

    bundle_payload = sanitize_for_json({
        "symbol": sym,
        "tearsheet": tearsheet_data,
        "forecast": forecast_data,
        "memo": memo_data,
        "news": news_data,
        "ml_forecast": ml_forecast,
        "catalyst": catalyst,
        "timings_ms": timings_ms,
    })
    server_timing = (
        f"tearsheet;dur={tearsheet_ms}, forecast;dur={forecast_ms}, "
        f"memo;dur={memo_ms}, news;dur={news_ms}, total;dur={total_ms}"
    )
    return JSONResponse(content=bundle_payload, headers={"Server-Timing": server_timing})


__all__ = [
    "router",
    "market_router",
    "get_stock_status",
    "get_stock_tearsheet",
    "get_stock_history",
    "get_stock_forecast",
    "get_stock_news",
    "get_stock_bundle",
    "run_backtest_endpoint",
    "get_latest_backtest",
    "get_investment_memo",
    "get_system_accuracy",
    "run_dynamic_ingestion",
    "trigger_system_ingest",
    "get_ingest_status",
]
