#!/usr/bin/env python3
"""
scripts/cloud_worker.py
Decoupled High-Capacity Cloud Compute Worker (GitHub Actions / Kaggle 7GB Runners).

Modes:
  --mode news : 8-thread parallel Google News RSS fetch + 4-pillar causal anomaly detection (~85 priority equities)
  --mode ml   : Universe refresh + walk-forward ML tournament (5D, 20D, 60D) + 300-stock forecast precomputation
  --mode all  : Executes both news and ML tournament pipelines

Flags:
  --dry-run   : Executes pipelines locally without making remote POST sync requests
  --backend-url: URL of Render backend (defaults to RENDER_BACKEND_URL or http://127.0.0.1:8000)
  --token     : Secret token for X-Internal-Token header (defaults to INTERNAL_SYNC_TOKEN)
"""

import os
import sys
import time
import json
import argparse
import logging
import datetime
from pathlib import Path
from typing import List, Dict, Any, Optional, Set
from concurrent.futures import ThreadPoolExecutor, as_completed

# Set project root to path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

import requests
import pandas as pd

from src.storage.database import DatabaseManager
from src.storage.hydration import hydrate_initial_cloud_database
from src.client.news_client import NewsClient
from src.tasks.catalyst_engine import CausalCatalystEngine
from src.quant.ml_trainer import WalkForwardMLTrainer
from src.data.universe_expander import ingest_symbols_parallel

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
    datefmt="%H:%M:%S",
    handlers=[logging.StreamHandler(sys.stdout)],
    force=True,
)
logger = logging.getLogger("MIL.CloudWorker")


def get_default_backend_url() -> str:
    url = os.getenv("RENDER_API_URL") or os.getenv("RENDER_BACKEND_URL") or "http://127.0.0.1:8000"
    return url.rstrip("/")


def get_default_sync_token() -> str:
    return os.getenv("MIL_INTERNAL_SYNC_SECRET") or os.getenv("INTERNAL_SYNC_TOKEN", "")


def ensure_backend_awake(backend_url: str, max_retries: int = 3, timeout: int = 95) -> bool:
    """
    Pings backend health endpoint with retries and backoff to ensure Render container is awake.
    Handles Render free-tier cold starts (up to 60-90s).
    """
    if not backend_url or "127.0.0.1" in backend_url or "localhost" in backend_url:
        return True
    health_url = f"{backend_url.rstrip('/')}/api/v1/health"
    logger.info(f"Pinging backend health at {health_url} (cold-start wake verification)...")
    for attempt in range(1, max_retries + 1):
        try:
            resp = requests.get(health_url, timeout=timeout)
            if resp.status_code == 200:
                logger.info(f"Backend is awake and healthy (attempt {attempt}).")
                return True
            logger.warning(f"Health check attempt {attempt} returned HTTP {resp.status_code}. Retrying in 10s...")
        except Exception as e:
            logger.warning(f"Health check attempt {attempt} failed ({e}). Retrying in 10s...")
        if attempt < max_retries:
            time.sleep(10.0)
    logger.warning("Backend did not respond to health checks within retry window; proceeding.")
    return False


def _request_with_wake(
    method: str,
    url: str,
    backend_url: Optional[str] = None,
    max_retries: int = 3,
    **kwargs
) -> requests.Response:
    """
    Guarantees backend is awake before executing HTTP request, and retries with backoff if network/timeout fails.
    """
    base = backend_url or url.split("/api/v1")[0]
    ensure_backend_awake(base)
    timeout = kwargs.pop("timeout", 90)
    last_exc = None
    for attempt in range(1, max_retries + 1):
        try:
            resp = requests.request(method, url, timeout=timeout, **kwargs)
            if resp.status_code in (200, 201):
                return resp
            logger.warning(f"{method} {url} returned HTTP {resp.status_code} on attempt {attempt}: {resp.text[:200]}")
            if resp.status_code >= 500 and attempt < max_retries:
                time.sleep(10.0)
                continue
            return resp
        except Exception as e:
            last_exc = e
            logger.warning(f"{method} {url} attempt {attempt} raised: {e}")
            if attempt < max_retries:
                time.sleep(10.0)
    if last_exc:
        raise last_exc
    raise RuntimeError(f"Request {method} {url} failed after {max_retries} attempts.")


def is_nse_market_hours() -> bool:
    """Checks whether current time is within NSE trading hours (Mon-Fri 09:15-15:30 IST)."""
    # IST is UTC+5:30
    ist_now = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=5, minutes=30)
    if ist_now.weekday() >= 5:  # Saturday or Sunday
        return False
    market_open = ist_now.replace(hour=9, minute=15, second=0, microsecond=0)
    market_close = ist_now.replace(hour=15, minute=30, second=0, microsecond=0)
    return market_open <= ist_now <= market_close


# ─────────────────────────────────────────────────────────────────────────────
# 1. DATABASE HYDRATION & STATE SYNC
# ─────────────────────────────────────────────────────────────────────────────

def bootstrap_worker_db(
    backend_url: str,
    token: str,
    db_path: str = "data/market_lab.db",
    dry_run: bool = False
) -> Dict[str, Any]:
    """
    Initializes local SQLite DB, hydrates from cloud seed if needed,
    and pulls live watchlist/portfolio/OHLCV state from the backend.
    """
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    db = DatabaseManager(db_path)

    # Check if DB has baseline OHLCV records
    with db.get_connection() as conn:
        has_ohlcv = conn.execute("SELECT count(*) FROM sqlite_master WHERE type='table' AND name='ohlcv_daily'").fetchone()[0] > 0
        ohlcv_count = 0
        if has_ohlcv:
            ohlcv_count = conn.execute("SELECT count(*) FROM ohlcv_daily").fetchone()[0]

    if ohlcv_count == 0:
        seed_path = "data/cloud_seed_snapshot.json.gz"
        if os.path.exists(seed_path):
            logger.info(f"Hydrating empty worker database from {seed_path}...")
            hydrate_initial_cloud_database(db_path)
        else:
            logger.warning(f"No seed snapshot found at {seed_path}; proceeding with empty tables.")

    state: Dict[str, Any] = {
        "watchlist": [],
        "portfolio_symbols": [],
        "priority_symbols": [],
        "latest_ohlcv_date": None,
        "target_news_symbols": [],
        "target_ml_symbols": []
    }

    # Pull live state from Render Internal Bridge if credentials provided
    if backend_url and token:
        export_url = f"{backend_url}/api/v1/internal/export-state"
        logger.info(f"Pulling live state from backend: {export_url}...")
        try:
            resp = _request_with_wake(
                "GET",
                export_url,
                backend_url=backend_url,
                headers={
                    "X-Internal-Token": token,
                    "X-Internal-Sync-Secret": token,
                },
                timeout=95
            )
            if resp.status_code == 200:
                payload = resp.json()
                state["watchlist"] = payload.get("watchlist", [])
                state["portfolio_symbols"] = payload.get("portfolio_symbols", [])
                state["priority_symbols"] = payload.get("priority_symbols", [])
                state["latest_ohlcv_date"] = payload.get("latest_ohlcv_date")
                state["push_subscriptions"] = payload.get("push_subscriptions", [])
                recent_ohlcv = payload.get("recent_ohlcv", [])
                latest_funds = payload.get("latest_fundamentals", [])

                logger.info(
                    f"State successfully exported from backend: "
                    f"{len(state['watchlist'])} watchlist, "
                    f"{len(state['portfolio_symbols'])} portfolio, "
                    f"{len(state['priority_symbols'])} priority, "
                    f"{len(state.get('push_subscriptions', []))} push subscriptions, "
                    f"{len(recent_ohlcv)} recent OHLCV bars, "
                    f"{len(latest_funds)} fundamental records."
                )

                # Merge exported state into local DB
                with db.get_connection() as conn:
                    # 1. User watchlists
                    if state["watchlist"]:
                        wl_tuples = [
                            (
                                w["symbol"],
                                w.get("company_name", w["symbol"]),
                                w.get("sector", "General"),
                                datetime.datetime.now(datetime.timezone.utc).isoformat(),
                                w.get("target_price"),
                                w.get("stop_loss"),
                            )
                            for w in state["watchlist"]
                        ]
                        conn.executemany("""
                            INSERT OR REPLACE INTO user_watchlists (
                                symbol, company_name, sector, added_date, target_price, stop_loss
                            ) VALUES (?, ?, ?, ?, ?, ?)
                        """, wl_tuples)

                    # 2. Recent OHLCV bars (routed through canonical price_policy)
                    if recent_ohlcv:
                        from src.data.price_policy import upsert_ohlcv_records
                        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
                        bar_dicts = [
                            {
                                "symbol": b["symbol"],
                                "trading_date": b["trading_date"],
                                "series": b.get("series", "EQ"),
                                "open": b["open"],
                                "high": b["high"],
                                "low": b["low"],
                                "close": b["close"],
                                "volume": b.get("volume", 0),
                                "source": b.get("source") or "EXPORT_STATE",
                                "retrieval_timestamp": now_iso,
                                "auto_adjust": False,
                            }
                            for b in recent_ohlcv
                        ]
                        upsert_ohlcv_records(conn, bar_dicts, default_source="EXPORT_STATE", auto_adjust=False)

                    # 3. Latest fundamental metrics from Render (prevent overwriting fundamentals with NULL)
                    if latest_funds:
                        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
                        for f in latest_funds:
                            conn.execute("""
                                UPDATE quant_factors_daily
                                SET roe_pct = COALESCE(?, roe_pct),
                                    opm_pct = COALESCE(?, opm_pct),
                                    debt_to_equity = COALESCE(?, debt_to_equity),
                                    ttm_pe = COALESCE(?, ttm_pe),
                                    updated_at = ?
                                WHERE symbol = ? AND trading_date = (SELECT MAX(trading_date) FROM quant_factors_daily WHERE symbol = ?)
                            """, (
                                f.get("roe_pct"),
                                f.get("opm_pct"),
                                f.get("debt_to_equity"),
                                f.get("ttm_pe"),
                                now_iso,
                                f["symbol"],
                                f["symbol"],
                            ))
                            if f.get("eps_growth_yoy") is not None:
                                conn.execute("""
                                    UPDATE fundamental_factors_daily
                                    SET eps_growth_yoy = COALESCE(?, eps_growth_yoy)
                                    WHERE symbol = ? AND trading_date = (SELECT MAX(trading_date) FROM fundamental_factors_daily WHERE symbol = ?)
                                """, (
                                    f.get("eps_growth_yoy"),
                                    f["symbol"],
                                    f["symbol"],
                                ))

                    conn.commit()
            else:
                logger.warning(f"Backend export-state returned HTTP {resp.status_code}: {resp.text[:200]}")
        except Exception as e:
            logger.warning(f"Failed to pull state from {export_url}: {e}")

    # Fallback / augment from local DB if empty
    with db.get_connection() as conn:
        if not state["watchlist"]:
            wl_rows = conn.execute("SELECT symbol, company_name, sector, target_price, stop_loss FROM user_watchlists").fetchall()
            state["watchlist"] = [
                {"symbol": r[0], "company_name": r[1], "sector": r[2], "target_price": r[3], "stop_loss": r[4]}
                for r in wl_rows
            ]

        if not state["portfolio_symbols"]:
            pf_rows = conn.execute("SELECT DISTINCT symbol FROM portfolio_positions WHERE quantity > 0").fetchall()
            state["portfolio_symbols"] = [r[0] for r in pf_rows if r[0]]

        if not state["priority_symbols"]:
            top_rows = conn.execute("""
                SELECT symbol FROM securities_master 
                WHERE is_active = 1 
                ORDER BY is_nifty50 DESC, symbol ASC 
                LIMIT 250
            """).fetchall()
            state["priority_symbols"] = [r[0] for r in top_rows if r[0]]

        # Fetch all active equities from securities_master for full-universe coverage
        all_active_rows = conn.execute("""
            SELECT symbol FROM securities_master 
            WHERE is_active = 1 
            ORDER BY is_nifty50 DESC, symbol ASC
        """).fetchall()
        all_active_symbols = [r[0] for r in all_active_rows if r[0]]

    # Compute target lists
    wl_syms = [w["symbol"] for w in state["watchlist"]]
    pf_syms = state["portfolio_symbols"]
    prio_syms = state["priority_symbols"]

    # Target news symbols: watchlist + portfolio + top 75 liquid equities (~85 total)
    state["target_news_symbols"] = list(dict.fromkeys(wl_syms + pf_syms + prio_syms[:75]))

    # Target ML symbols: full active universe (1,000+ equities) prioritized by watchlist + portfolio + active universe
    state["target_ml_symbols"] = list(dict.fromkeys(wl_syms + pf_syms + all_active_symbols))
    if not state["target_ml_symbols"]:
        state["target_ml_symbols"] = list(dict.fromkeys(wl_syms + pf_syms + prio_syms))

    logger.info(
        f"Worker Bootstrap Complete: {len(state['target_news_symbols'])} target news symbols, "
        f"{len(state['target_ml_symbols'])} target ML symbols."
    )
    return state


# ─────────────────────────────────────────────────────────────────────────────
# 2. 8-THREAD PARALLEL NEWS & CAUSAL RADAR
# ─────────────────────────────────────────────────────────────────────────────

def _fetch_single_symbol_news(
    symbol: str,
    idx: int,
    db: DatabaseManager
) -> List[Dict[str, Any]]:
    """Fetches news for a single symbol with rate-limit stagger."""
    time.sleep((idx % 8) * 0.2)  # Stagger concurrent requests
    try:
        client = NewsClient(db)
        articles = client.fetch_latest_news(symbol, limit=10, days=7, force_refresh=True)
        return articles
    except Exception as ex:
        logger.warning(f"Error fetching news for {symbol}: {ex}")
        return []


def run_parallel_news_pipeline(
    state: Dict[str, Any],
    backend_url: str,
    token: str,
    db_path: str = "data/market_lab.db",
    dry_run: bool = False
) -> Dict[str, Any]:
    """
    Executes multi-source market-wide news & exchange filings aggregation
    (BSE Filings, NSE Filings, Direct Wire RSS, and Targeted Watchlist RSS)
    and runs the 4-pillar causal anomaly detection radar.
    """
    logger.info("=== STARTING MULTI-SOURCE NEWS & CAUSAL RADAR PIPELINE ===")
    t0 = time.time()
    db = DatabaseManager(db_path)

    # Priority watchlist + portfolio symbols for targeted deep coverage
    wl_syms = [w["symbol"] for w in state.get("watchlist", [])]
    pf_syms = state.get("portfolio_symbols", [])
    priority_symbols = list(dict.fromkeys(wl_syms + pf_syms))
    if not priority_symbols:
        priority_symbols = ["RELIANCE", "TCS", "HDFCBANK", "INFY", "TATAMOTORS", "ITC", "BEL", "SBIN", "RVNL", "NHPC"]

    # 0. Fast 5d batch yfinance quote check on top 150 active equities to ensure fresh intraday price bars & RVOL
    quote_targets = list(dict.fromkeys(priority_symbols + state.get("priority_symbols", [])[:150]))[:150]
    if quote_targets:
        logger.info(f"Running fast 5d quote refresh for {len(quote_targets)} equities...")
        try:
            ingest_symbols_parallel(db, quote_targets, max_workers=6, chunk_size=25, period="5d")
        except Exception as e:
            logger.warning(f"Fast quote refresh error: {e}")

    logger.info(f"Triggering market-wide news & filings sweep (priority targets: {len(priority_symbols)})...")
    news_client = NewsClient(db)
    agg_result = news_client.fetch_market_wide_news_and_filings(priority_symbols=priority_symbols)

    counts = agg_result.get("counts", {})
    all_articles = agg_result.get("articles", [])

    logger.info(
        f"[NEWS-SYNC] BSE Filings: {counts.get('bse_filings', 0)} | "
        f"NSE Filings: {counts.get('nse_filings', 0)} | "
        f"Direct Wire (MC/ET/Mint): {counts.get('direct_wire', 0)} | "
        f"Watchlist RSS: {counts.get('watchlist_rss', 0)}"
    )

    # Run Causal Anomaly Detection across targets (worker never broadcasts push locally)
    logger.info("Running 4-Pillar Causal Catalyst Anomaly Radar...")
    catalyst_engine = CausalCatalystEngine(auto_push=False)
    detected_catalysts: List[Dict[str, Any]] = []

    target_symbols = state.get("target_news_symbols", priority_symbols)
    for sym in target_symbols:
        try:
            # Explicitly disable local push; push is dispatched remotely by Render on sync
            cat = catalyst_engine.investigate_symbol(sym, dispatch_push=False)
            if cat:
                detected_catalysts.append(cat)
        except Exception as e:
            logger.debug(f"Catalyst check error for {sym}: {e}")

    # During NSE Market Hours, run lightweight intraday price & volume anomaly scan
    if is_nse_market_hours():
        logger.info("[NEWS-RADAR] NSE Market Hours active (09:15-15:30 IST) -> Running intraday anomaly scan...")
        try:
            intraday_catalysts = catalyst_engine.run_intraday_scan(dispatch_push=False, max_push_alerts=2)
            for ic in intraday_catalysts:
                if not any(dc.get("symbol") == ic.get("symbol") for dc in detected_catalysts):
                    detected_catalysts.append(ic)
            logger.info(f"[NEWS-RADAR] Intraday scan detected {len(intraday_catalysts)} catalysts.")
        except Exception as ie:
            logger.warning(f"[NEWS-RADAR] Error running intraday catalyst scan: {ie}")

    logger.info(f"Causal Radar identified {len(detected_catalysts)} active catalysts.")

    # Extract any fresh OHLCV bars from 5d quote refresh
    fresh_news_bars = []
    try:
        with db.get_connection() as conn:
            max_d_row = conn.execute("SELECT MAX(trading_date) FROM ohlcv_daily").fetchone()
            if max_d_row and max_d_row[0]:
                max_d = max_d_row[0]
                cutoff_dt = datetime.datetime.strptime(max_d, "%Y-%m-%d") - datetime.timedelta(days=7)
                cutoff_str = cutoff_dt.strftime("%Y-%m-%d")
                rows = conn.execute("""
                    SELECT symbol, trading_date, series, open, high, low, close, prev_close, volume
                    FROM ohlcv_daily
                    WHERE trading_date >= ? AND (series = 'EQ' OR series IS NULL)
                    ORDER BY symbol, trading_date
                """, (cutoff_str,)).fetchall()
                fresh_news_bars = [dict(r) for r in rows]
                logger.info(f"[NEWS-RADAR] Extracted {len(fresh_news_bars)} fresh OHLCV bars (>= {cutoff_str}) to sync to backend.")
    except Exception as bar_err:
        logger.warning(f"[NEWS-RADAR] Error extracting fresh OHLCV bars: {bar_err}")

    # Prepare sync payload (explicitly instruct Render backend to dispatch push for catalysts & breaking filings)
    has_catalysts = len(detected_catalysts) > 0
    has_articles = len(all_articles) > 0
    payload = {
        "news_articles": all_articles,
        "catalysts": detected_catalysts,
        "dispatch_push": True if (has_catalysts or has_articles) else False,
        "push_subscriptions": state.get("push_subscriptions", []),
        "ohlcv_bars": fresh_news_bars[:2500] if fresh_news_bars else None,
    }

    elapsed = round(time.time() - t0, 1)
    result = {
        "status": "completed",
        "elapsed_sec": elapsed,
        "symbols_processed": len(target_symbols),
        "articles_count": len(all_articles),
        "catalysts_count": len(detected_catalysts),
        "synced": False,
        "source_breakdown": counts
    }

    if dry_run:
        logger.info(f"[DRY-RUN] News pipeline finished in {elapsed}s. Skipping POST sync.")
        return result

    # POST to Render Internal Sync Bridge
    if backend_url and token:
        sync_url = f"{backend_url}/api/v1/internal/sync"
        logger.info(f"Syncing news & catalysts to backend: {sync_url}...")
        try:
            resp = _request_with_wake(
                "POST",
                sync_url,
                backend_url=backend_url,
                json=payload,
                headers={
                    "X-Internal-Token": token,
                    "X-Internal-Sync-Secret": token,
                    "Content-Type": "application/json",
                },
                timeout=95
            )
            if resp.status_code == 200:
                logger.info(f"Successfully synced news to backend: {resp.json()}")
                result["synced"] = True
                result["backend_response"] = resp.json()
            else:
                logger.error(f"Backend sync failed with HTTP {resp.status_code}: {resp.text[:300]}")
        except Exception as e:
            logger.error(f"Failed to post sync to {sync_url}: {e}")
    else:
        logger.warning("No backend_url or token provided; skipping sync.")

    return result


# ─────────────────────────────────────────────────────────────────────────────
# 3. WALK-FORWARD ML TOURNAMENT & 300-STOCK FORECAST PRECOMPUTATION
# ─────────────────────────────────────────────────────────────────────────────

def run_ml_tournament_pipeline(
    state: Dict[str, Any],
    backend_url: str,
    token: str,
    db_path: str = "data/market_lab.db",
    dry_run: bool = False
) -> Dict[str, Any]:
    """
    Refreshes latest daily bars, trains purged walk-forward ML models across
    5D, 20D, and 60D horizons, and precomputes multi-horizon alpha forecasts
    for up to 300 active equities.
    """
    logger.info("=== STARTING ML TOURNAMENT & FORECAST PRECOMPUTATION PIPELINE ===")
    t0 = time.time()
    db = DatabaseManager(db_path)
    target_symbols = state.get("target_ml_symbols", [])
    if not target_symbols:
        target_symbols = ["RELIANCE", "TCS", "HDFCBANK", "INFY", "TATAMOTORS", "ITC", "BEL", "SBIN", "RVNL", "NHPC"]

    # 0. Checkpoint-Driven 10-Year Bhavcopy Harvest & Full-Spectrum Enrichment
    logger.info("Executing incremental 10-year Bhavcopy harvest & .milz archive update...")
    try:
        from src.data.bhavcopy_harvester import Bhavcopy10YHarvester
        harvester = Bhavcopy10YHarvester(db)
        harvest_res = harvester.harvest_next_batch(max_sessions=60)
        logger.info(f"[ML-TOURNAMENT] Bhavcopy harvest batch completed: {harvest_res}")
        harvester.compute_intraday_microstructure_features(days=60)
    except Exception as harv_err:
        logger.warning(f"[ML-TOURNAMENT] Bhavcopy harvest non-fatal notice: {harv_err}")

    try:
        from src.data.full_spectrum_harvester import FullSpectrumHarvester
        fs_harvester = FullSpectrumHarvester(db)
        fs_res = fs_harvester.run_full_harvest(
            backfill_tickers=True,
            resolve_sectors=True,
            ingest_files=True,
            fetch_indices=False,
            enrich_fundamentals=True,
            pack_milz=False,
            export_snap=False,
            max_ticker_batch=20
        )
        logger.info(f"[ML-TOURNAMENT] Full-spectrum harvest incremental batch: {fs_res}")
    except Exception as fs_err:
        logger.warning(f"[ML-TOURNAMENT] Full-spectrum harvest non-fatal notice: {fs_err}")

    # 1. Refresh latest daily bars for priority equities
    logger.info(f"Updating latest price bars for {len(target_symbols)} equities via parallel ingestion...")
    try:
        ingest_symbols_parallel(db, target_symbols, max_workers=8, chunk_size=30, period="5d")
    except Exception as e:
        logger.warning(f"Error during parallel price ingestion: {e}")

    # 2. Vectorized factor updates
    logger.info("Calculating technical factors and 20D returns...")
    factor_updates = []
    try:
        with db.get_connection() as conn:
            df = pd.read_sql_query(f"""
                SELECT symbol, trading_date, close
                FROM ohlcv_daily
                WHERE symbol IN ({','.join(['?']*len(target_symbols))}) AND (series = 'EQ' OR series IS NULL)
                ORDER BY symbol, trading_date ASC
            """, conn, params=target_symbols)

        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        for sym, group in df.groupby("symbol"):
            if len(group) < 2:
                continue
            group = group.tail(250)
            closes = group["close"].values
            dates = group["trading_date"].values
            ret_1d = (closes[-1] / closes[-2] - 1.0) if len(closes) >= 2 else 0.0
            ret_5d = (closes[-1] / closes[-6] - 1.0) if len(closes) >= 6 else None
            ret_20d = (closes[-1] / closes[-21] - 1.0) if len(closes) >= 21 else (ret_5d * 4.0 if ret_5d is not None else 0.0)
            sma_20 = float(closes[-20:].mean()) if len(closes) >= 20 else None
            sma_50 = float(closes[-50:].mean()) if len(closes) >= 50 else None
            sma_200 = float(closes[-200:].mean()) if len(closes) >= 200 else None

            factor_updates.append({
                "symbol": sym,
                "trading_date": str(dates[-1]),
                "ret_1d": ret_1d,
                "ret_5d": ret_5d,
                "ret_20d": ret_20d,
                "sma_20": sma_20,
                "sma_50": sma_50,
                "sma_200": sma_200,
            })

        if factor_updates:
            with db.get_connection() as conn:
                conn.executemany("""
                    INSERT INTO quant_factors_daily (
                        symbol, trading_date, ret_1d, ret_5d, ret_20d, sma_20, sma_50, sma_200, updated_at
                    ) VALUES (:symbol, :trading_date, :ret_1d, :ret_5d, :ret_20d, :sma_20, :sma_50, :sma_200, :updated_at)
                    ON CONFLICT(symbol, trading_date) DO UPDATE SET
                        ret_1d=excluded.ret_1d,
                        ret_5d=excluded.ret_5d,
                        ret_20d=excluded.ret_20d,
                        sma_20=excluded.sma_20,
                        sma_50=excluded.sma_50,
                        sma_200=excluded.sma_200,
                        updated_at=excluded.updated_at
                """, [{**f, "updated_at": now_iso} for f in factor_updates])
                conn.commit()
            logger.info(f"Vectorized factors refreshed for {len(factor_updates)} equities.")
    except Exception as fe:
        logger.warning(f"Factor calculation error: {fe}")

    # 3. Execute walk-forward ML tournament
    logger.info("Training Walk-Forward ML Tournament (5D, 20D, 60D horizons)...")
    trainer = WalkForwardMLTrainer(db=db)
    tournament_results = trainer.run_training_tournament(horizons=[5, 20, 60])

    tournament_summary: Dict[str, Any] = {}
    summary_path = Path("data/models/tournament_summary.json")
    if summary_path.exists():
        try:
            with open(summary_path, "r", encoding="utf-8") as f:
                tournament_summary = json.load(f)
            logger.info(f"Tournament Summary loaded: Champion = {tournament_summary.get('overall_summary', {}).get('champion_model')}")
        except Exception as e:
            logger.warning(f"Error reading tournament summary: {e}")

    # 4. Precompute multi-horizon forecasts for target equities
    logger.info(f"Precomputing ML forecasts for {len(target_symbols)} equities...")
    ml_forecasts: Dict[str, Dict[str, Any]] = {}
    for sym in target_symbols:
        try:
            fc = trainer.predict_for_symbol(sym)
            if fc and "error" not in fc:
                ml_forecasts[sym] = fc
        except Exception as ex:
            logger.debug(f"Prediction skipped for {sym}: {ex}")

    logger.info(f"Successfully precomputed forecasts for {len(ml_forecasts)} equities.")

    elapsed = round(time.time() - t0, 1)
    result = {
        "status": "completed",
        "elapsed_sec": elapsed,
        "tournament_runs": len(tournament_results),
        "forecasts_count": len(ml_forecasts),
        "factors_updated": len(factor_updates),
        "synced": False
    }

    if dry_run:
        logger.info(f"[DRY-RUN] ML pipeline finished in {elapsed}s. Skipping POST sync.")
        return result

    # Extract fresh daily OHLCV bars ingested/updated during this run (last 5 sessions)
    fresh_ohlcv_bars = []
    try:
        with db.get_connection() as conn:
            max_d_row = conn.execute("SELECT MAX(trading_date) FROM ohlcv_daily").fetchone()
            if max_d_row and max_d_row[0]:
                max_d = max_d_row[0]
                cutoff_dt = datetime.datetime.strptime(max_d, "%Y-%m-%d") - datetime.timedelta(days=7)
                cutoff_str = cutoff_dt.strftime("%Y-%m-%d")
                rows = conn.execute("""
                    SELECT symbol, trading_date, series, open, high, low, close, prev_close, volume
                    FROM ohlcv_daily
                    WHERE trading_date >= ? AND (series = 'EQ' OR series IS NULL)
                    ORDER BY symbol, trading_date
                """, (cutoff_str,)).fetchall()
                fresh_ohlcv_bars = [dict(r) for r in rows]
                logger.info(f"[ML-TOURNAMENT] Extracted {len(fresh_ohlcv_bars)} fresh OHLCV bars (>= {cutoff_str}) to sync to backend.")
    except Exception as bar_err:
        logger.warning(f"[ML-TOURNAMENT] Error querying fresh OHLCV bars: {bar_err}")

    # 5. POST to Render Internal Sync Bridge (strictly capped to AT MOST 2 POST requests per run)
    if backend_url and token:
        sync_url = f"{backend_url}/api/v1/internal/sync"
        CHUNK_SIZE = 5000
        bar_chunks = [fresh_ohlcv_bars[i:i + CHUNK_SIZE] for i in range(0, max(1, len(fresh_ohlcv_bars)), CHUNK_SIZE)][:2] if fresh_ohlcv_bars else [[]]

        for chunk_idx, bar_chunk in enumerate(bar_chunks):
            is_first = (chunk_idx == 0)
            payload = {
                "tournament_summary": tournament_summary if is_first else None,
                "ml_forecasts": ml_forecasts if is_first else None,
                "factor_updates": factor_updates if is_first else None,
                "push_subscriptions": state.get("push_subscriptions", []) if is_first else [],
                "ohlcv_bars": bar_chunk if bar_chunk else None,
            }
            logger.info(f"Syncing tournament & bars (chunk {chunk_idx + 1}/{len(bar_chunks)}, {len(bar_chunk)} bars) to backend: {sync_url}...")
            try:
                resp = _request_with_wake(
                    "POST",
                    sync_url,
                    backend_url=backend_url,
                    json=payload,
                    headers={
                        "X-Internal-Token": token,
                        "X-Internal-Sync-Secret": token,
                        "Content-Type": "application/json",
                    },
                    timeout=95
                )
                if resp.status_code == 200:
                    logger.info(f"Successfully synced ML chunk {chunk_idx + 1} to backend: {resp.json().get('counts', {})}")
                    result["synced"] = True
                    result["backend_response"] = resp.json()
                else:
                    logger.error(f"Backend ML sync failed with HTTP {resp.status_code}: {resp.text[:300]}")
            except Exception as e:
                logger.error(f"Failed to post ML sync chunk {chunk_idx + 1} to {sync_url}: {e}")
    else:
        logger.warning("No backend_url or token provided; skipping sync.")

    # 6. Persist Refreshed data/cloud_seed_snapshot.json.gz (when not dry-run, hot 400-session window)
    try:
        from src.storage.cloud_snapshot import export_cloud_snapshot
        snap_path = export_cloud_snapshot(db, output_path="data/cloud_seed_snapshot.json.gz", max_ohlcv_days=400)
        logger.info(f"[SNAPSHOT] Refreshed cloud seed snapshot exported to {snap_path}")
    except Exception as snap_err:
        logger.warning(f"[SNAPSHOT] Error exporting refreshed cloud snapshot: {snap_err}")

    return result


def build_eod_delta_payload(
    db: DatabaseManager,
    lookback_days: int = 10,
    max_bars: int = 15000,
) -> Dict[str, Any]:
    """
    Extracts delta OHLCV bars and latest quant/technical factor updates from SQLite
    for pushing to Render POST /api/v1/internal/sync.
    """
    ohlcv_bars: List[Dict[str, Any]] = []
    factor_updates: List[Dict[str, Any]] = []
    latest_date: Optional[str] = None

    with db.get_connection() as conn:
        max_row = conn.execute("SELECT MAX(trading_date) FROM ohlcv_daily WHERE is_synthetic = 0").fetchone()
        if max_row and max_row[0]:
            latest_date = str(max_row[0])
            cutoff_dt = datetime.datetime.strptime(latest_date, "%Y-%m-%d") - datetime.timedelta(days=lookback_days)
            cutoff_str = cutoff_dt.strftime("%Y-%m-%d")
            bar_rows = conn.execute(
                """
                SELECT symbol, trading_date, series, open, high, low, close, prev_close, volume
                FROM ohlcv_daily
                WHERE trading_date >= ? AND COALESCE(is_synthetic, 0) = 0 AND (series = 'EQ' OR series IS NULL)
                ORDER BY trading_date DESC, symbol ASC
                LIMIT ?
                """,
                (cutoff_str, max_bars),
            ).fetchall()
            ohlcv_bars = [dict(r) for r in bar_rows]

        qf_max_row = conn.execute("SELECT MAX(trading_date) FROM quant_factors_daily WHERE COALESCE(is_orphaned, 0) = 0").fetchone()
        if qf_max_row and qf_max_row[0]:
            qf_date = str(qf_max_row[0])
            has_fd = bool(conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='factors_daily'").fetchone())
            if has_fd:
                f_rows = conn.execute(
                    """
                    SELECT q.symbol, q.trading_date,
                           COALESCE(q.ret_1d, fd.ret_1d) AS ret_1d,
                           COALESCE(q.ret_5d, fd.ret_5d) AS ret_5d,
                           COALESCE(q.ret_20d, fd.ret_20d) AS ret_20d,
                           COALESCE(q.sma_20, fd.sma_20) AS sma_20,
                           COALESCE(q.sma_50, fd.sma_50) AS sma_50,
                           COALESCE(q.sma_200, fd.sma_200) AS sma_200,
                           COALESCE(q.volatility_annualized, fd.volatility_annualized) AS volatility_annualized,
                           q.roe_pct, q.opm_pct, q.debt_to_equity, q.ttm_pe,
                           q.volume_ratio_20d, q.volume_zscore_50d,
                           q.distance_52w_high, q.distance_52w_low
                    FROM quant_factors_daily q
                    LEFT JOIN factors_daily fd ON q.symbol = fd.symbol AND q.trading_date = fd.trading_date
                    WHERE q.trading_date = ? AND COALESCE(q.is_orphaned, 0) = 0
                    """,
                    (qf_date,),
                ).fetchall()
            else:
                f_rows = conn.execute(
                    """
                    SELECT q.symbol, q.trading_date,
                           q.ret_1d, q.ret_5d, q.ret_20d,
                           q.sma_20, q.sma_50, q.sma_200,
                           q.volatility_annualized,
                           q.roe_pct, q.opm_pct, q.debt_to_equity, q.ttm_pe,
                           q.volume_ratio_20d, q.volume_zscore_50d,
                           q.distance_52w_high, q.distance_52w_low
                    FROM quant_factors_daily q
                    WHERE q.trading_date = ? AND COALESCE(q.is_orphaned, 0) = 0
                    """,
                    (qf_date,),
                ).fetchall()
            factor_updates = [dict(r) for r in f_rows]

    return {
        "latest_date": latest_date,
        "ohlcv_bars": ohlcv_bars,
        "factor_updates": factor_updates,
    }


def _extract_snapshot_table_stats(snap_obj: Dict[str, Any], table_name: str) -> tuple[int, Optional[str]]:
    """Extracts (row_count, max_trading_date) from either columnar {'__cols__', '__rows__'} or legacy list-of-dicts tables."""
    raw = snap_obj.get(table_name)
    if raw is None:
        return 0, None

    if isinstance(raw, dict):
        cols = raw.get("__cols__")
        rows = raw.get("__rows__")
        if not isinstance(cols, list) or not isinstance(rows, list):
            raise RuntimeError(
                f"Malformed columnar snapshot table {table_name!r}: expected '__cols__' and '__rows__' lists."
            )
        if not rows:
            return 0, None
        dt_idx = cols.index("trading_date") if "trading_date" in cols else None
        dates: List[str] = []
        for row in rows:
            if not isinstance(row, (list, tuple)):
                raise RuntimeError(f"Malformed columnar row in snapshot table {table_name!r}.")
            if dt_idx is not None and dt_idx < len(row) and row[dt_idx]:
                dates.append(str(row[dt_idx]).strip())
        return len(rows), (max(dates) if dates else None)

    if isinstance(raw, list):
        if not raw:
            return 0, None
        dates = []
        for row in raw:
            if not isinstance(row, dict):
                raise RuntimeError(f"Malformed legacy row in snapshot table {table_name!r}: expected dict.")
            dt_val = row.get("trading_date")
            if dt_val:
                dates.append(str(dt_val).strip())
        return len(raw), (max(dates) if dates else None)

    raise RuntimeError(f"Malformed snapshot table {table_name!r}: unexpected type {type(raw).__name__}.")


def verify_exported_snapshot_metadata(snap_file: Path, meta_file: Path) -> Dict[str, Any]:
    """Verifies snapshot SHA-256, row counts, max_ohlcv_date, freshness, and sync status matching cloud_eod_sync.yml."""
    import hashlib

    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    actual_sha = hashlib.sha256(snap_file.read_bytes()).hexdigest()
    if actual_sha != meta.get("snapshot_sha256"):
        raise RuntimeError("Snapshot SHA-256 mismatch vs export metadata!")
    if int(meta.get("ohlcv_rows") or 0) <= 0:
        raise RuntimeError("Exported snapshot has 0 OHLCV rows!")
    if not meta.get("max_ohlcv_date"):
        raise RuntimeError("Exported snapshot missing max_ohlcv_date!")
    if (
        meta.get("snapshot_age_days") is None
        or meta["snapshot_age_days"] > meta.get("max_allowed_age_days", 5)
    ):
        raise RuntimeError(f"Exported snapshot too stale: age={meta.get('snapshot_age_days')}d")
    if meta.get("synced") is not True:
        raise RuntimeError("Backend EOD sync did not succeed (synced != True)!")
    return meta


def run_eod_sync_pipeline(
    backend_url: str,
    token: str,
    db_path: str = "data/market_lab.db",
    dry_run: bool = False,
    skip_ingest: bool = False,
    lookback_days: int = 10,
    snapshot_days: int = 260,
    snapshot_output_path: Optional[str] = None,
    snapshot_meta_output_path: Optional[str] = None,
) -> Dict[str, Any]:
    """
    Daily EOD OHLCV + Total-Return Factor Sync Pipeline:
    1. Fetches latest NSE OHLCV bars for active universe symbols.
    2. Recomputes vectorized technical/quant factors on adj_close.
    3. Pushes delta ohlcv_bars + factor_updates to Render POST /api/v1/internal/sync.
    4. Exports compact data/cloud_seed_snapshot.json.gz (latest 260 sessions).
    """
    t0 = time.time()
    db = DatabaseManager(db_path)

    ingest_res: Dict[str, Any] = {"skipped": True}
    if not skip_ingest:
        with db.get_connection() as conn:
            syms = [r[0] for r in conn.execute("SELECT symbol FROM securities_master WHERE is_active = 1").fetchall()]
        if syms:
            logger.info(f"[EOD-SYNC] Fetching latest OHLCV bars for {len(syms)} active equities...")
            ingest_res = ingest_symbols_parallel(db, syms, max_workers=8, chunk_size=30, period="1mo")
            logger.info(f"[EOD-SYNC] Ingestion complete: {ingest_res}")

        try:
            from src.quant.factor_calculator import VectorizedFactorCalculator
            calc = VectorizedFactorCalculator(db)
            f_res = calc.compute_for_all_parallel(recent_bars=snapshot_days)
            logger.info(f"[EOD-SYNC] Factor recompute complete: {f_res}")
        except Exception as f_err:
            logger.warning(f"[EOD-SYNC] Factor recompute warning: {f_err}")

        try:
            from src.quant.universe_maintenance import (
                refresh_selectivity_metadata,
                run_post_eod_integrity_audit,
                materialize_screener_mv,
            )
            sel_res = refresh_selectivity_metadata(db)
            mv_res = materialize_screener_mv(db)
            audit_res = run_post_eod_integrity_audit(db)
            logger.info(f"[EOD-SYNC] Selectivity: {sel_res} | MV: {mv_res} | Integrity audit: {audit_res}")
        except Exception as m_err:
            logger.warning(f"[EOD-SYNC] Maintenance/audit warning: {m_err}")

    delta = build_eod_delta_payload(db, lookback_days=lookback_days)
    ohlcv_bars = delta["ohlcv_bars"]
    factor_updates = delta["factor_updates"]

    synced = False
    chunks_total = 0
    chunks_succeeded = 0
    chunk_errors: List[str] = []
    if not dry_run and backend_url and token:
        sync_url = f"{backend_url}/api/v1/internal/sync"
        chunk_size = 5000
        bar_chunks = [ohlcv_bars[i:i + chunk_size] for i in range(0, max(1, len(ohlcv_bars)), chunk_size)] if ohlcv_bars else [[]]
        chunks_total = len(bar_chunks)
        for idx, bar_chunk in enumerate(bar_chunks):
            payload = {
                "ohlcv_bars": bar_chunk if bar_chunk else None,
                "factor_updates": factor_updates if idx == 0 else None,
            }
            try:
                resp = _request_with_wake(
                    "POST",
                    sync_url,
                    backend_url=backend_url,
                    json=payload,
                    headers={
                        "X-Internal-Token": token,
                        "X-Internal-Sync-Secret": token,
                        "Content-Type": "application/json",
                    },
                    timeout=95,
                )
                if resp.status_code in (200, 202):
                    chunks_succeeded += 1
                    logger.info(f"[EOD-SYNC] Chunk {idx + 1}/{chunks_total} synced: {resp.json().get('counts', {})}")
                else:
                    err_msg = f"chunk {idx + 1}/{chunks_total} HTTP {resp.status_code}: {resp.text[:200]}"
                    chunk_errors.append(err_msg)
                    logger.error(f"[EOD-SYNC] {err_msg}")
            except Exception as exc:
                err_msg = f"chunk {idx + 1}/{chunks_total} error: {exc}"
                chunk_errors.append(err_msg)
                logger.error(f"[EOD-SYNC] {err_msg}")
        synced = (chunks_total > 0 and chunks_succeeded == chunks_total and not chunk_errors)

    snapshot_path = None
    snapshot_meta_path = None
    if not dry_run:
        if backend_url and token and not synced:
            raise RuntimeError(
                f"EOD backend sync failed ({chunks_succeeded}/{chunks_total} chunks succeeded): {chunk_errors[:3]}"
            )

        import gzip
        import hashlib
        from src.storage.cloud_snapshot import export_cloud_snapshot

        snapshot_target = snapshot_output_path or "data/cloud_seed_snapshot.json.gz"
        snapshot_path = export_cloud_snapshot(
            db,
            output_path=snapshot_target,
            max_ohlcv_days=snapshot_days,
        )
        snap_file = Path(snapshot_path)
        if not snap_file.exists():
            raise RuntimeError(f"Snapshot export failed: {snap_file} missing after export_cloud_snapshot.")
        snap_sha = hashlib.sha256(snap_file.read_bytes()).hexdigest()
        with gzip.open(snap_file, "rt", encoding="utf-8") as gz_f:
            snap_obj = json.load(gz_f)
        ohlcv_cnt, max_ohlcv_dt = _extract_snapshot_table_stats(snap_obj, "ohlcv_daily")
        factor_cnt, max_factor_dt = _extract_snapshot_table_stats(snap_obj, "quant_factors_daily")
        if ohlcv_cnt == 0:
            raise RuntimeError("Snapshot export verification failed: exported snapshot has 0 ohlcv_daily rows.")
        if not max_ohlcv_dt:
            raise RuntimeError("Snapshot export verification failed: exported ohlcv_daily has no trading_date values.")
        snap_age_days = (
            datetime.datetime.now(datetime.timezone.utc).date()
            - datetime.datetime.strptime(max_ohlcv_dt, "%Y-%m-%d").date()
        ).days
        meta_payload = {
            "exported_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            "snapshot_path": str(snap_file),
            "snapshot_sha256": snap_sha,
            "ohlcv_rows": ohlcv_cnt,
            "factor_rows": factor_cnt,
            "max_ohlcv_date": max_ohlcv_dt,
            "max_factor_date": max_factor_dt,
            "snapshot_age_days": snap_age_days,
            "max_allowed_age_days": 5,
            "latest_date": delta["latest_date"],
            "synced": synced,
            "durable_runtime_source": False,
            "note": "Audit artifact only; runtime cold-start durability requires authorized Git/object-store persistence.",
        }
        snapshot_meta_path = Path(snapshot_meta_output_path or "data/cloud_seed_snapshot_export_meta.json")
        snapshot_meta_path.parent.mkdir(parents=True, exist_ok=True)
        snapshot_meta_path.write_text(json.dumps(meta_payload, indent=2), encoding="utf-8")
        logger.info(f"[EOD-SYNC] Verified exported cloud seed snapshot: {snapshot_path} (sha256={snap_sha[:12]}..., ohlcv={ohlcv_cnt}, max_ohlcv={max_ohlcv_dt})")

    return {
        "latest_date": delta["latest_date"],
        "ohlcv_bars_count": len(ohlcv_bars),
        "factor_updates_count": len(factor_updates),
        "ingest_result": ingest_res,
        "synced": synced,
        "chunks_total": chunks_total,
        "chunks_succeeded": chunks_succeeded,
        "partial_sync": (chunks_total > 0 and 0 < chunks_succeeded < chunks_total),
        "snapshot_path": str(snapshot_path) if snapshot_path else None,
        "snapshot_meta_path": str(snapshot_meta_path) if snapshot_meta_path else None,
        "elapsed_sec": round(time.time() - t0, 2),
    }


def publish_runtime_snapshot_to_azure(
    snapshot_path: Path,
    meta_path: Path,
    container: str = "mil-durable-state",
    blob_name: Optional[str] = None,
    meta_blob_name: str = "cloud_seed_snapshot_export_meta.json",
    max_size_bytes: int = 4_500_000,
    dry_run: bool = False,
) -> Dict[str, Any]:
    """
    Verifies a runtime seed snapshot + metadata locally (SHA-256, embedded
    __metadata__ checksum/schema/date/count agreement, freshness, and < 4.5 MB
    size ceiling), uploads the content-addressed snapshot blob first, then
    updates metadata last so a failed metadata upload cannot corrupt prior state.
    """
    from src.storage.durable_state import AzureBlobClient
    from src.storage.hydration import validate_snapshot_integrity

    snap_p = Path(snapshot_path)
    meta_p = Path(meta_path)
    meta = verify_exported_snapshot_metadata(snap_p, meta_p)
    snap_bytes = snap_p.read_bytes()
    if len(snap_bytes) > max_size_bytes:
        raise RuntimeError(
            f"Runtime snapshot exceeds size budget: {len(snap_bytes)} bytes > {max_size_bytes} bytes."
        )

    valid_emb, emb_reason, emb_meta = validate_snapshot_integrity(str(snap_p))
    if not valid_emb or not emb_meta:
        raise RuntimeError(f"Runtime snapshot embedded integrity check failed: {emb_reason}")
    emb_sdr = emb_meta.get("source_date_range") or {}
    emb_max_dt = str(emb_sdr.get("max_ohlcv_date") or "")[:10]
    emb_ohlcv_rows = int((emb_meta.get("row_counts") or {}).get("ohlcv_daily") or 0)
    if emb_max_dt != str(meta.get("max_ohlcv_date") or "")[:10]:
        raise RuntimeError(
            f"Runtime snapshot metadata date mismatch: embedded={emb_max_dt} vs meta={meta.get('max_ohlcv_date')}"
        )
    if emb_ohlcv_rows != int(meta.get("ohlcv_rows") or 0):
        raise RuntimeError(
            f"Runtime snapshot metadata ohlcv_rows mismatch: embedded={emb_ohlcv_rows} vs meta={meta.get('ohlcv_rows')}"
        )

    target_blob = blob_name or f"cloud_seed_snapshot_{meta['snapshot_sha256'][:12]}.json.gz"
    schema_version = int(emb_meta.get("schema_version") or 0)
    if dry_run:
        return {
            "dry_run": True,
            "container": container,
            "blob_name": target_blob,
            "meta_blob_name": meta_blob_name,
            "size_bytes": len(snap_bytes),
            "snapshot_sha256": meta["snapshot_sha256"],
            "max_ohlcv_date": meta["max_ohlcv_date"],
            "ohlcv_rows": meta["ohlcv_rows"],
            "schema_version": schema_version,
        }

    az = AzureBlobClient()
    if not az.is_configured:
        raise RuntimeError("AZURE_STORAGE_CONNECTION_STRING is not configured for runtime snapshot publication.")

    if not az.upload_blob(container, target_blob, snap_bytes, content_type="application/gzip"):
        raise RuntimeError(f"Failed to upload runtime snapshot blob {container}/{target_blob}.")

    published_meta = dict(meta)
    published_meta["blob_name"] = target_blob
    published_meta["schema_version"] = schema_version
    published_meta["embedded_checksum"] = emb_meta.get("checksum")
    published_meta["durable_runtime_source"] = True
    published_meta["published_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
    meta_bytes = json.dumps(published_meta, indent=2).encode("utf-8")
    if not az.upload_blob(container, meta_blob_name, meta_bytes, content_type="application/json"):
        raise RuntimeError(f"Failed to upload runtime snapshot metadata {container}/{meta_blob_name}.")

    return {
        "container": container,
        "blob_name": target_blob,
        "meta_blob_name": meta_blob_name,
        "size_bytes": len(snap_bytes),
        "snapshot_sha256": meta["snapshot_sha256"],
        "max_ohlcv_date": meta["max_ohlcv_date"],
        "ohlcv_rows": meta["ohlcv_rows"],
        "schema_version": published_meta["schema_version"],
    }


# ─────────────────────────────────────────────────────────────────────────────
# MAIN CLI ENTRYPOINT
# ─────────────────────────────────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(
        description="Market Intelligence Lab: Decoupled 7GB Cloud Compute Worker"
    )
    parser.add_argument(
        "--mode",
        choices=["news", "news_radar", "eod", "ml", "backfill", "full_harvest", "domain_backfill", "verify_snapshot", "publish_runtime_snapshot", "dry_run_runtime_publish", "all"],
        default="all",
        help="Pipeline mode to execute: 'news'/'news_radar', 'eod', 'ml', 'backfill', 'full_harvest', 'domain_backfill', 'verify_snapshot', 'publish_runtime_snapshot', or 'all' (default: all)"
    )
    parser.add_argument(
        "--domains",
        default="quarterly,ohlcv,factors,reference",
        help="Comma-separated domains for --mode domain_backfill"
    )
    parser.add_argument(
        "--max-items",
        type=int,
        default=50,
        help="Max backfill queue items per domain_backfill run"
    )
    parser.add_argument(
        "--enqueue-missing",
        action="store_true",
        help="Enqueue active symbols missing quarterly/ohlcv coverage before processing queue"
    )
    parser.add_argument(
        "--rate-limit-delay",
        type=float,
        default=0.5,
        help="Polite delay (seconds) between provider calls in domain_backfill mode"
    )
    parser.add_argument(
        "--require-durable-sync",
        action="store_true",
        help="Fail closed before provider calls if Azure Blob durable storage is unconfigured or unreadable, and fail if delta flush does not sync"
    )
    parser.add_argument(
        "--snapshot-path",
        default="data/cloud_seed_snapshot.json.gz",
        help="Path to exported snapshot for verify_snapshot mode"
    )
    parser.add_argument(
        "--snapshot-meta-path",
        default="data/cloud_seed_snapshot_export_meta.json",
        help="Path to exported snapshot metadata JSON for verify_snapshot mode"
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Execute pipelines locally without making remote POST sync requests"
    )
    parser.add_argument(
        "--backend-url",
        default=get_default_backend_url(),
        help="Base URL of Render backend (defaults to RENDER_BACKEND_URL or http://127.0.0.1:8000)"
    )
    parser.add_argument(
        "--token",
        default=get_default_sync_token(),
        help="Secret internal sync token (defaults to INTERNAL_SYNC_TOKEN)"
    )
    parser.add_argument(
        "--db-path",
        default="data/market_lab.db",
        help="Path to worker SQLite database (default: data/market_lab.db)"
    )

    args = parser.parse_args()

    if args.mode == "verify_snapshot":
        meta = verify_exported_snapshot_metadata(Path(args.snapshot_path), Path(args.snapshot_meta_path))
        print(
            f"[EOD-GATE] Fresh snapshot verified: max_ohlcv={meta['max_ohlcv_date']} "
            f"ohlcv={meta['ohlcv_rows']} factors={meta['factor_rows']} synced={meta['synced']} "
            f"sha256={meta['snapshot_sha256'][:12]}..."
        )
        print(
            "[EOD-GATE] NOTICE: Uploaded Actions artifact is an audit artifact only; "
            "Render cold-start runtime durability requires an authorized external store or Git persistence."
        )
        return

    if args.mode in ("publish_runtime_snapshot", "dry_run_runtime_publish"):
        is_dry = args.dry_run or args.mode == "dry_run_runtime_publish"
        pub_res = publish_runtime_snapshot_to_azure(
            Path(args.snapshot_path),
            Path(args.snapshot_meta_path),
            dry_run=is_dry,
        )
        print(f"[RUNTIME-SEED] {'Dry-run validated' if is_dry else 'Published'} durable runtime snapshot: {json.dumps(pub_res)}")
        return

    logger.info("=====================================================")
    logger.info("   Market Intelligence Lab — Cloud Compute Worker   ")
    logger.info("=====================================================")
    logger.info(f"Execution Mode: {args.mode.upper()}")
    logger.info(f"Dry Run: {args.dry_run}")
    logger.info(f"Backend URL: {args.backend_url}")
    logger.info(f"Database Path: {args.db_path}")

    # 1. Bootstrap worker state
    state = bootstrap_worker_db(
        backend_url=args.backend_url,
        token=args.token,
        db_path=args.db_path,
        dry_run=args.dry_run
    )

    results: Dict[str, Any] = {}

    # 2. Execute selected pipeline
    if args.mode in ("backfill", "full_harvest"):
        from src.data.full_spectrum_harvester import FullSpectrumHarvester
        harvester = FullSpectrumHarvester(DatabaseManager(args.db_path))
        results["full_harvest"] = harvester.run_full_harvest()

    if args.mode == "domain_backfill":
        import fcntl
        from src.data.domain_pipeline import DomainDataPipeline, SUPPORTED_DOMAINS, enqueue_backfill_tasks
        lock_path = f"{args.db_path}.domain_backfill.lock"
        os.makedirs(os.path.dirname(os.path.abspath(lock_path)), exist_ok=True)
        with open(lock_path, "w", encoding="utf-8") as lock_fh:
            try:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                logger.warning(f"[DOMAIN-BACKFILL] Another domain_backfill writer holds {lock_path}; exiting cleanly.")
                return

            db_bf = DatabaseManager(args.db_path)
            if args.require_durable_sync and not args.dry_run:
                from src.storage.durable_state import (
                    CONTAINER_NAME,
                    DOMAIN_DELTA_META_BLOB,
                    DurableStateManager,
                )
                dsm_check = DurableStateManager.get_instance(db=db_bf)
                if not dsm_check.client.is_configured:
                    raise SystemExit(
                        "FAIL-CLOSED: --require-durable-sync requires Azure Blob credentials "
                        "(AZURE_STORAGE_CONNECTION_STRING or AZURE_STORAGE_ACCOUNT_NAME + AZURE_STORAGE_AUTH_MODE)."
                    )
                _, _, probe_status = dsm_check.client.download_blob_with_etag(
                    CONTAINER_NAME, DOMAIN_DELTA_META_BLOB
                )
                if probe_status not in (200, 404):
                    raise SystemExit(
                        f"FAIL-CLOSED: Azure Blob preflight probe returned HTTP {probe_status}; "
                        "verify credentials and Storage Blob Data Contributor role on mil-durable-state."
                    )

            doms = [d.strip().lower() for d in args.domains.split(",") if d.strip().lower() in SUPPORTED_DOMAINS]
            batch_cap = max(1, int(args.max_items) * 4)
            enq_summary: Dict[str, Any] = {}
            if args.enqueue_missing:
                with db_bf.get_readonly_connection() as conn:
                    if "ohlcv" in doms:
                        o_syms = [
                            str(r[0])
                            for r in conn.execute(
                                """
                                SELECT s.symbol FROM securities_master s
                                LEFT JOIN (
                                    SELECT symbol, COUNT(*) AS cnt FROM ohlcv_daily
                                    WHERE COALESCE(is_synthetic, 0) = 0 AND series = 'EQ'
                                    GROUP BY symbol
                                ) o ON o.symbol = s.symbol
                                WHERE s.is_active = 1 AND COALESCE(o.cnt, 0) < 240
                                ORDER BY s.is_nifty50 DESC, COALESCE(o.cnt, 0) ASC, s.symbol ASC
                                LIMIT ?
                                """,
                                (batch_cap,),
                            ).fetchall()
                        ]
                        enq_summary["ohlcv"] = enqueue_backfill_tasks(db_bf, o_syms, ["ohlcv"])
                    if "quarterly" in doms:
                        q_syms = [
                            str(r[0])
                            for r in conn.execute(
                                """
                                SELECT s.symbol FROM securities_master s
                                LEFT JOIN (SELECT symbol, COUNT(*) AS cnt FROM financial_statements_quarterly GROUP BY symbol) q
                                  ON q.symbol = s.symbol
                                WHERE s.is_active = 1 AND COALESCE(q.cnt, 0) = 0
                                ORDER BY s.is_nifty50 DESC, s.symbol ASC
                                LIMIT ?
                                """,
                                (batch_cap,),
                            ).fetchall()
                        ]
                        enq_summary["quarterly"] = enqueue_backfill_tasks(db_bf, q_syms, ["quarterly"])
                    if "factors" in doms:
                        f_syms = [
                            str(r[0])
                            for r in conn.execute(
                                """
                                SELECT s.symbol FROM securities_master s
                                LEFT JOIN (
                                    SELECT symbol, COUNT(*) AS cnt FROM quant_factors_daily
                                    WHERE COALESCE(is_orphaned, 0) = 0
                                    GROUP BY symbol
                                ) f ON f.symbol = s.symbol
                                WHERE s.is_active = 1 AND COALESCE(f.cnt, 0) < 20
                                ORDER BY s.is_nifty50 DESC, COALESCE(f.cnt, 0) ASC, s.symbol ASC
                                LIMIT ?
                                """,
                                (batch_cap,),
                            ).fetchall()
                        ]
                        enq_summary["factors"] = enqueue_backfill_tasks(db_bf, f_syms, ["factors"])
                    if "reference" in doms:
                        r_syms = [
                            str(r[0])
                            for r in conn.execute(
                                """
                                SELECT s.symbol FROM securities_master s
                                LEFT JOIN (SELECT symbol, COUNT(*) AS cnt FROM shareholding_patterns GROUP BY symbol) sh
                                  ON sh.symbol = s.symbol
                                WHERE s.is_active = 1 AND COALESCE(sh.cnt, 0) = 0
                                ORDER BY s.is_nifty50 DESC, s.symbol ASC
                                LIMIT ?
                                """,
                                (batch_cap,),
                            ).fetchall()
                        ]
                        enq_summary["reference"] = enqueue_backfill_tasks(db_bf, r_syms, ["reference"])

            pipeline = DomainDataPipeline(db_bf)
            run_res = pipeline.process_queue(
                max_items=args.max_items,
                domains=doms,
                rate_limit_delay=max(0.0, float(args.rate_limit_delay)),
                persist_durable=not args.dry_run,
            )
            with db_bf.get_readonly_connection() as conn:
                q_counts = {
                    str(r[0]): int(r[1])
                    for r in conn.execute("SELECT status, COUNT(*) FROM data_backfill_queue GROUP BY status").fetchall()
                }
                next_retry = conn.execute(
                    "SELECT MIN(next_retry_at) FROM data_backfill_queue WHERE status = 'RETRY_WAIT' AND next_retry_at IS NOT NULL"
                ).fetchone()[0]
            run_res["enqueued"] = enq_summary
            run_res["queue_counts_after"] = q_counts
            run_res["next_retry_at"] = next_retry
            results["domain_backfill"] = run_res
            logger.info(
                f"[DOMAIN-BACKFILL] processed={run_res['processed']} succeeded={run_res['succeeded']} "
                f"partial={run_res['partial']} retry_wait={run_res['retry_wait']} "
                f"unavailable={run_res['unavailable_upstream']} failed={run_res['failed_permanent']} "
                f"queue_after={q_counts} next_retry={next_retry}"
            )
            if args.require_durable_sync and not args.dry_run and run_res.get("touched_domains"):
                df_res = run_res.get("durable_flush") or {}
                if not df_res.get("synced"):
                    raise SystemExit(
                        f"FAIL-CLOSED: Domain backfill touched {run_res['touched_domains']} "
                        f"but Azure durable delta sync failed: {df_res}"
                    )

    if args.mode in ("news", "news_radar", "all"):
        results["news"] = run_parallel_news_pipeline(
            state=state,
            backend_url=args.backend_url,
            token=args.token,
            db_path=args.db_path,
            dry_run=args.dry_run
        )

    if args.mode in ("eod", "all"):
        results["eod"] = run_eod_sync_pipeline(
            backend_url=args.backend_url,
            token=args.token,
            db_path=args.db_path,
            dry_run=args.dry_run,
        )

    if args.mode in ("ml", "all"):
        results["ml"] = run_ml_tournament_pipeline(
            state=state,
            backend_url=args.backend_url,
            token=args.token,
            db_path=args.db_path,
            dry_run=args.dry_run
        )

    logger.info("=====================================================")
    logger.info(f"Cloud Worker Execution Completed: {json.dumps(results, indent=2)}")
    logger.info("=====================================================")


if __name__ == "__main__":
    main()
