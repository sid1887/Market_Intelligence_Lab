"""
src/api/routes_internal.py
Internal Sync & State Export Bridge for Decoupled Compute Workers (GitHub Actions / Kaggle).

Enables external 7GB runners to:
1. Export live portfolio/watchlist/OHLCV state (GET /api/v1/internal/export-state)
2. Batch sync finished news, causal catalysts, ML tournament summaries, and forecasts (POST /api/v1/internal/sync)
All requests are guarded with constant-time token verification via X-Internal-Token header.
"""

import os
import hmac
import json
import time
import logging
import sqlite3
import datetime
from pathlib import Path
from typing import List, Dict, Any, Optional

import pandas as pd
from collections import defaultdict
from fastapi import APIRouter, Header, HTTPException, Depends, Request
from pydantic import BaseModel, Field

from src.storage.database import DatabaseManager
from src.api.utils import DATABASE_PATH, get_db_connection, sanitize_for_json
from src.notifications.web_push import (
    broadcast_push,
    get_all_subscriptions,
    save_subscription,
    is_alert_dispatched,
    record_dispatched_alert,
)
from src.quant.ml_trainer import update_precomputed_forecasts
from src.tasks.catalyst_engine import clean_notification_headline

logger = logging.getLogger("MIL.InternalSync")

router = APIRouter(prefix="/internal", tags=["Internal Sync Bridge"])


_internal_attempt_counts: Dict[str, List[float]] = defaultdict(list)
INTERNAL_RATE_LIMIT_WINDOW: float = 60.0   # seconds
INTERNAL_RATE_LIMIT_MAX: int = 30          # failed auth attempts per window
INTERNAL_MAX_TRACKED_IPS: int = 1024


def _prune_rate_limit_map(now: float) -> None:
    stale_ips = [
        ip for ip, ts_list in _internal_attempt_counts.items()
        if not ts_list or (now - ts_list[-1] >= INTERNAL_RATE_LIMIT_WINDOW)
    ]
    for ip in stale_ips:
        _internal_attempt_counts.pop(ip, None)
    if len(_internal_attempt_counts) > INTERNAL_MAX_TRACKED_IPS:
        for ip in list(_internal_attempt_counts.keys())[: len(_internal_attempt_counts) - INTERNAL_MAX_TRACKED_IPS]:
            _internal_attempt_counts.pop(ip, None)


def verify_internal_token(
    request: Request,
    x_internal_token: Optional[str] = Header(None, alias="X-Internal-Token"),
    x_internal_sync_secret: Optional[str] = Header(None, alias="X-Internal-Sync-Secret"),
) -> bool:
    """
    Constant-time token validation for internal bridge endpoints with IP failure rate-limiting.
    Reads MIL_INTERNAL_SYNC_SECRET or INTERNAL_SYNC_TOKEN from environment.
    Accepts X-Internal-Token or X-Internal-Sync-Secret headers.
    """
    client_ip = request.client.host if (request and request.client) else "unknown"
    now = time.time()
    _prune_rate_limit_map(now)
    attempts = [t for t in _internal_attempt_counts.get(client_ip, []) if now - t < INTERNAL_RATE_LIMIT_WINDOW]
    _internal_attempt_counts[client_ip] = attempts
    if len(attempts) >= INTERNAL_RATE_LIMIT_MAX:
        logger.warning(f"[INTERNAL-SYNC] Rate limited client {client_ip}: too many failed auth attempts.")
        raise HTTPException(
            status_code=429,
            detail="Too many authentication attempts on internal sync endpoints."
        )

    expected_token = (os.getenv("MIL_INTERNAL_SYNC_SECRET") or os.getenv("INTERNAL_SYNC_TOKEN", "")).strip()
    if not expected_token:
        _internal_attempt_counts[client_ip].append(now)
        logger.warning("[INTERNAL-SYNC] Rejected: Neither MIL_INTERNAL_SYNC_SECRET nor INTERNAL_SYNC_TOKEN is configured on this server.")
        raise HTTPException(
            status_code=401,
            detail="Unauthorized: Server internal sync token is not configured."
        )

    provided_token = (x_internal_sync_secret or x_internal_token or "").strip()
    if not provided_token or not hmac.compare_digest(provided_token.encode("utf-8"), expected_token.encode("utf-8")):
        _internal_attempt_counts[client_ip].append(now)
        logger.warning("[INTERNAL-SYNC] Rejected: Invalid or missing X-Internal-Token / X-Internal-Sync-Secret header.")
        raise HTTPException(
            status_code=401,
            detail="Unauthorized: Invalid internal sync token."
        )

    return True


def verify_artifact_sync_token(
    request: Request,
    x_internal_token: Optional[str] = Header(None, alias="X-Internal-Token"),
    x_internal_sync_secret: Optional[str] = Header(None, alias="X-Internal-Sync-Secret"),
    x_artifact_sync_secret: Optional[str] = Header(None, alias="X-Artifact-Sync-Secret"),
) -> bool:
    """
    Dedicated fail-closed token validation for /sync-champion-artifacts.
    Because this endpoint deserializes joblib model binaries (trusted-code execution
    boundary), MIL_ARTIFACT_SYNC_SECRET MUST be explicitly configured; general
    MIL_INTERNAL_SYNC_SECRET / INTERNAL_SYNC_TOKEN are never accepted as fallbacks.
    """
    dedicated = os.getenv("MIL_ARTIFACT_SYNC_SECRET", "").strip()
    if not dedicated:
        raise HTTPException(
            status_code=401,
            detail="Unauthorized: MIL_ARTIFACT_SYNC_SECRET is not configured on this server.",
        )

    client_ip = request.client.host if (request and request.client) else "unknown"
    now = time.time()
    _prune_rate_limit_map(now)
    attempts = [t for t in _internal_attempt_counts.get(client_ip, []) if now - t < INTERNAL_RATE_LIMIT_WINDOW]
    _internal_attempt_counts[client_ip] = attempts
    if len(attempts) >= INTERNAL_RATE_LIMIT_MAX:
        logger.warning(f"[INTERNAL-SYNC] Rate limited client {client_ip}: too many failed auth attempts.")
        raise HTTPException(status_code=429, detail="Too many authentication attempts on artifact sync endpoint.")

    provided = (x_artifact_sync_secret or x_internal_sync_secret or x_internal_token or "").strip()
    if not provided or not hmac.compare_digest(provided.encode("utf-8"), dedicated.encode("utf-8")):
        _internal_attempt_counts[client_ip].append(now)
        logger.warning("[INTERNAL-SYNC] Rejected: Invalid or missing MIL_ARTIFACT_SYNC_SECRET token.")
        raise HTTPException(status_code=401, detail="Unauthorized: Invalid artifact sync token.")

    return True


# ─────────────────────────────────────────────────────────────────────────────
# 1. STATE EXPORT FOR STATELESS WORKERS
# ─────────────────────────────────────────────────────────────────────────────

@router.get("/export-state")
def export_state_endpoint(
    conn: sqlite3.Connection = Depends(get_db_connection),
    _authorized: bool = Depends(verify_internal_token),
) -> Dict[str, Any]:
    """
    Exports state required by external compute workers to initialize and run offline tasks:
    - User watchlists
    - Active portfolio positions
    - Priority equity universe (NIFTY50 + top liquid)
    - Latest settled trading date
    - Recent 750 daily OHLCV bars (approx. 3 years) for target symbol group
    """
    cur = conn.cursor()

    # 1. Watchlist symbols
    cur.execute("""
        SELECT symbol, company_name, sector, target_price, stop_loss
        FROM user_watchlists
        ORDER BY symbol ASC
    """)
    watchlist = [
        {
            "symbol": r[0],
            "company_name": r[1],
            "sector": r[2],
            "target_price": r[3],
            "stop_loss": r[4],
        }
        for r in cur.fetchall()
    ]
    watchlist_symbols = [w["symbol"] for w in watchlist]

    # 2. Portfolio symbols with open positions
    cur.execute("""
        SELECT DISTINCT symbol
        FROM portfolio_positions
        WHERE quantity > 0
        ORDER BY symbol ASC
    """)
    portfolio_symbols = [r[0] for r in cur.fetchall() if r[0]]

    # 3. Priority universe (top 250 active symbols)
    cur.execute("""
        SELECT symbol
        FROM securities_master
        WHERE is_active = 1
        ORDER BY is_nifty50 DESC, symbol ASC
        LIMIT 250
    """)
    priority_symbols = [r[0] for r in cur.fetchall() if r[0]]

    # 4. Latest OHLCV trading date
    cur.execute("SELECT MAX(trading_date) FROM ohlcv_daily")
    latest_ohlcv_date_row = cur.fetchone()
    latest_ohlcv_date = latest_ohlcv_date_row[0] if latest_ohlcv_date_row else None

    # 5. Recent OHLCV bars (last 750 trading sessions, ~3 years) for Watchlist + Portfolio + Top 150
    target_symbols = list(dict.fromkeys(watchlist_symbols + portfolio_symbols + priority_symbols[:150]))
    recent_ohlcv: List[Dict[str, Any]] = []

    if target_symbols:
        placeholders = ",".join(["?"] * len(target_symbols))
        query = f"""
            SELECT symbol, trading_date, open, high, low, close, volume
            FROM ohlcv_daily
            WHERE symbol IN ({placeholders}) AND (series = 'EQ' OR series IS NULL)
            ORDER BY symbol ASC, trading_date ASC
        """
        df = pd.read_sql_query(query, conn, params=target_symbols)
        if not df.empty:
            for sym, group in df.groupby("symbol"):
                recent_sub = group.tail(750)
                for _, row in recent_sub.iterrows():
                    recent_ohlcv.append({
                        "symbol": row["symbol"],
                        "trading_date": str(row["trading_date"]),
                        "open": float(row["open"]),
                        "high": float(row["high"]),
                        "low": float(row["low"]),
                        "close": float(row["close"]),
                        "volume": int(row["volume"]) if pd.notnull(row["volume"]) else 0,
                    })

    # 6. Latest fundamental metrics from quant_factors_daily + fundamental_factors_daily for target symbols
    latest_fundamentals: List[Dict[str, Any]] = []
    if target_symbols:
        merged_funds: Dict[str, Dict[str, Any]] = {}
        q_quant_funds = f"""
            SELECT symbol, roe_pct, opm_pct, debt_to_equity, ttm_pe, trading_date
            FROM quant_factors_daily
            WHERE symbol IN ({placeholders})
              AND COALESCE(is_orphaned, 0) = 0
              AND (roe_pct IS NOT NULL OR opm_pct IS NOT NULL OR debt_to_equity IS NOT NULL OR ttm_pe IS NOT NULL)
            ORDER BY symbol ASC, trading_date DESC
        """
        try:
            df_qfunds = pd.read_sql_query(q_quant_funds, conn, params=target_symbols)
            if not df_qfunds.empty:
                for _, r in df_qfunds.drop_duplicates(subset=["symbol"], keep="first").iterrows():
                    merged_funds[r["symbol"]] = {
                        "symbol": r["symbol"],
                        "roe_pct": float(r["roe_pct"]) if pd.notnull(r["roe_pct"]) else None,
                        "opm_pct": float(r["opm_pct"]) if pd.notnull(r["opm_pct"]) else None,
                        "debt_to_equity": float(r["debt_to_equity"]) if pd.notnull(r["debt_to_equity"]) else None,
                        "ttm_pe": float(r["ttm_pe"]) if pd.notnull(r["ttm_pe"]) else None,
                        "eps_growth_yoy": None,
                    }
        except Exception as e_qfunds:
            logger.warning(f"[INTERNAL-EXPORT] Error querying quant_factors_daily fundamentals: {e_qfunds}")

        q_pit_funds = f"""
            SELECT symbol, roe_pct, operating_margin_ttm AS opm_pct, debt_to_equity,
                   pe_ratio AS ttm_pe, eps_growth_yoy, trading_date
            FROM fundamental_factors_daily
            WHERE symbol IN ({placeholders})
              AND (
                  roe_pct IS NOT NULL OR operating_margin_ttm IS NOT NULL
                  OR debt_to_equity IS NOT NULL OR pe_ratio IS NOT NULL
                  OR eps_growth_yoy IS NOT NULL
              )
            ORDER BY symbol ASC, trading_date DESC
        """
        try:
            has_ffd = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='fundamental_factors_daily'"
            ).fetchone()
            if has_ffd:
                df_pit = pd.read_sql_query(q_pit_funds, conn, params=target_symbols)
                if not df_pit.empty:
                    for _, r in df_pit.drop_duplicates(subset=["symbol"], keep="first").iterrows():
                        entry = merged_funds.setdefault(
                            r["symbol"],
                            {
                                "symbol": r["symbol"],
                                "roe_pct": None,
                                "opm_pct": None,
                                "debt_to_equity": None,
                                "ttm_pe": None,
                                "eps_growth_yoy": None,
                            },
                        )
                        for k in ("roe_pct", "opm_pct", "debt_to_equity", "ttm_pe", "eps_growth_yoy"):
                            if entry.get(k) is None and pd.notnull(r[k]):
                                entry[k] = float(r[k])
        except Exception as e_pit:
            logger.warning(f"[INTERNAL-EXPORT] Error querying fundamental_factors_daily: {e_pit}")

        latest_fundamentals = [merged_funds[s] for s in sorted(merged_funds.keys())]

    return sanitize_for_json({
        "status": "success",
        "watchlist": watchlist,
        "portfolio_symbols": portfolio_symbols,
        "priority_symbols": priority_symbols,
        "latest_ohlcv_date": latest_ohlcv_date,
        "recent_ohlcv": recent_ohlcv,
        "latest_fundamentals": latest_fundamentals,
        "push_subscriptions": get_all_subscriptions(),
        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    })


# ─────────────────────────────────────────────────────────────────────────────
# 2. BATCH UPSERT / SYNC FROM EXTERNAL WORKER TO RENDER
# ─────────────────────────────────────────────────────────────────────────────

class InternalSyncPayload(BaseModel):
    news_articles: Optional[List[Dict[str, Any]]] = Field(None, description="Processed news articles for equity_news_feed")
    catalysts: Optional[List[Dict[str, Any]]] = Field(None, description="Detected causal catalysts for market_catalysts")
    dispatch_push: Optional[bool] = Field(True, description="Whether to broadcast push notifications for new catalysts")
    push_subscriptions: Optional[List[Dict[str, Any]]] = Field(None, description="Active Web Push client subscriptions to restore/persist")
    tournament_summary: Optional[Dict[str, Any]] = Field(None, description="ML tournament summary JSON payload")
    ml_forecasts: Optional[Dict[str, Dict[str, Any]]] = Field(None, description="Precomputed multi-horizon ML forecasts")
    ohlcv_bars: Optional[List[Dict[str, Any]]] = Field(None, description="Optional daily OHLCV candlestick rows")
    factor_updates: Optional[List[Dict[str, Any]]] = Field(None, description="Optional technical and quant factor rows")


@router.post("/sync")
def sync_internal_state_endpoint(
    payload: InternalSyncPayload,
    _authorized: bool = Depends(verify_internal_token),
) -> Dict[str, Any]:
    """
    Receives precomputed artifacts from external 7GB compute runners (GitHub Actions/Kaggle)
    and merges them into the local database, file models, and in-memory caches.
    """
    sync_t0 = time.monotonic()
    try:
        payload_bytes = len(payload.model_dump_json().encode("utf-8"))
    except Exception:
        payload_bytes = 0
    db_upsert_ms = 0.0
    cache_invalidation_ms = 0.0
    db = DatabaseManager(DATABASE_PATH)
    counts = {
        "push_subscriptions_restored": 0,
        "news_articles": 0,
        "catalysts": 0,
        "catalysts_push_sent": 0,
        "news_push_sent": 0,
        "tournament_summary": 0,
        "ml_forecasts": 0,
        "ohlcv_bars": 0,
        "factor_updates": 0,
    }

    # 0. Push Subscriptions Sync -> push_subscriptions (Restore if wiped by cold restart)
    if payload.push_subscriptions:
        restored = 0
        for sub in payload.push_subscriptions:
            ep = sub.get("endpoint")
            p256dh = sub.get("p256dh")
            auth = sub.get("auth")
            ua = sub.get("user_agent")
            if ep and p256dh and auth:
                if save_subscription(ep, p256dh, auth, ua):
                    restored += 1
        counts["push_subscriptions_restored"] = restored
        logger.info(f"[INTERNAL-SYNC] Restored/verified {restored} push subscriptions in SQLite.")

    # 1. News Articles Sync -> equity_news_feed
    if payload.news_articles:
        try:
            inserted_count = db.insert_news_articles(payload.news_articles)
            counts["news_articles"] = inserted_count
            logger.info(f"[INTERNAL-SYNC] Upserted {inserted_count} news articles into equity_news_feed.")
        except Exception as e:
            logger.error(f"[INTERNAL-SYNC] Error upserting news articles: {e}", exc_info=True)

    # 2. Causal Catalysts Sync -> market_catalysts (with deduplication)
    new_catalyst_records = []
    if payload.catalysts:
        try:
            with db.write_transaction() as conn:
                existing_catalysts = {
                    (str(r[0]), str(r[1]), str(r[2]))
                    for r in conn.execute("""
                        SELECT symbol, SUBSTR(triggered_at, 1, 10), causal_headline
                        FROM market_catalysts
                    """).fetchall()
                }

                now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()

                for cat in payload.catalysts:
                    sym = cat.get("symbol", "").strip().upper()
                    trig_at = cat.get("triggered_at", now_iso)
                    trig_date = trig_at[:10]
                    headline = cat.get("causal_headline", "").strip()

                    dedup_key = (sym, trig_date, headline)
                    if dedup_key in existing_catalysts:
                        continue

                    bullets = cat.get("causal_bullets", [])
                    bullets_json = json.dumps(bullets) if isinstance(bullets, list) else str(bullets)
                    p1 = json.dumps(cat.get("pillar1", cat.get("pillar1_price", {})))
                    p2 = json.dumps(cat.get("pillar2", cat.get("pillar2_macro", {})))
                    p3 = json.dumps(cat.get("pillar3", cat.get("pillar3_corp", {})))
                    p4 = json.dumps(cat.get("pillar4", cat.get("pillar4_news", {})))

                    conn.execute("""
                        INSERT INTO market_catalysts (
                            symbol, company_name, sector, move_pct, rvol, classification,
                            pillar1_price, pillar2_macro, pillar3_corp, pillar4_news,
                            causal_headline, causal_bullets, triggered_at, push_sent
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """, (
                        sym,
                        cat.get("company_name", sym),
                        cat.get("sector", "General"),
                        float(cat.get("move_pct", 0.0)),
                        float(cat.get("rvol", 1.0)),
                        cat.get("classification", "IDIOSYNCRATIC"),
                        p1,
                        p2,
                        p3,
                        p4,
                        headline,
                        bullets_json,
                        trig_at,
                        1 if payload.dispatch_push else 0,
                    ))
                    existing_catalysts.add(dedup_key)
                    new_catalyst_records.append(cat)

                counts["catalysts"] = len(new_catalyst_records)
                logger.info(f"[INTERNAL-SYNC] Inserted {len(new_catalyst_records)} new unique catalysts.")
        except Exception as e:
            logger.error(f"[INTERNAL-SYNC] Error syncing catalysts: {e}", exc_info=True)

    # 2.1 Multi-Source Smart Burst-Throttled Web Push Dispatch
    if payload.dispatch_push:
        try:
            # Load active watchlist and portfolio symbols to prioritize alerts
            watchlist_symbols_set = set()
            portfolio_symbols_set = set()
            try:
                with db.get_connection() as conn:
                    cur = conn.cursor()
                    cur.execute("SELECT DISTINCT symbol FROM user_watchlists")
                    watchlist_symbols_set = {r[0].upper() for r in cur.fetchall() if r[0]}
                    cur.execute("SELECT DISTINCT symbol FROM portfolio_positions WHERE quantity > 0")
                    portfolio_symbols_set = {r[0].upper() for r in cur.fetchall() if r[0]}
            except Exception as e:
                logger.warning(f"[INTERNAL-SYNC] Could not fetch watchlist/portfolio symbols for push dispatch: {e}")

            raw_candidates = []

            # A. Catalysts (Highest priority)
            for c in new_catalyst_records:
                sym = c.get("symbol", "").strip().upper()
                move_pct = float(c.get("move_pct") or 0.0)
                rvol = float(c.get("rvol") or 1.0)
                icon = "🚀" if move_pct > 0 else "📉"

                title = c.get("push_title") or f"{icon} {sym} {move_pct:+.1f}% ({rvol:.1f}x Vol)"

                if c.get("push_body"):
                    body_text = c["push_body"]
                else:
                    p4 = c.get("pillar4") or {}
                    p3 = c.get("pillar3") or {}
                    p2 = c.get("pillar2") or {}
                    classification = str(c.get("classification") or p2.get("classification") or "Market Anomaly").replace("_", " ").title()
                    story = p4.get("top_story") or p3.get("summary")
                    if story and story not in ("No major wire stories in last 48h.", "No corporate actions or board meetings in window."):
                        body_text = f"{story}. Flow: {classification}."
                    else:
                        headline = c.get("causal_headline", "")
                        body_text = f"{headline} · {classification}" if headline else f"{classification} with {rvol:.1f}x volume surge."

                if len(body_text) > 160:
                    body_text = body_text[:157] + "..."

                trig_at = c.get("triggered_at", "")
                trig_date = trig_at[:10] if trig_at else datetime.date.today().isoformat()
                headline_for_key = c.get("causal_headline", "")
                alert_key = f"catalyst:{sym}:{trig_date}:{headline_for_key[:40]}"
                raw_candidates.append({
                    "type": "catalyst",
                    "key": alert_key,
                    "sym": sym,
                    "title": title,
                    "body": body_text,
                    "url": f"/stocks/{sym}" if sym else "/",
                    "priority": 100,
                })

            # B. News Articles & BSE Corporate Filings
            if payload.news_articles:
                for art in payload.news_articles:
                    sym = str(art.get("symbol", "")).strip().upper()
                    source = str(art.get("source") or "Market Wire").strip()
                    impact = str(art.get("impact_direction") or art.get("impact") or "NEUTRAL").upper()
                    headline = str(art.get("title") or art.get("headline") or "").strip()
                    bullets = art.get("summary_bullets") or art.get("summary") or []
                    summary = bullets[0] if isinstance(bullets, list) and bullets else str(bullets).strip()
                    art_id = art.get("id") or art.get("article_id") or art.get("article_url") or f"{sym}:{headline[:40]}"
                    alert_key = f"news:{art_id}"
                    conf_score = float(art.get("confidence_score") or 1.0)

                    is_user_asset = bool(sym and (sym in watchlist_symbols_set or sym in portfolio_symbols_set))
                    is_exchange_filing = ("BSE Filing" in source or "NSE Filing" in source)
                    is_high_conviction_wire = (conf_score >= 0.75 and impact in ("BULLISH", "BEARISH"))

                    # Trigger push for watchlist/portfolio equities (for ANY directional/material news),
                    # OR exchange filings, OR high-conviction wire catalysts
                    if not (is_user_asset or is_exchange_filing or is_high_conviction_wire):
                        continue

                    impact_icon = "🟢" if impact == "BULLISH" else ("🔴" if impact == "BEARISH" else "📰")
                    news_title = f"{impact_icon} {sym} · {source}" if sym else f"{impact_icon} {source}"

                    if summary and summary.lower() != headline.lower():
                        body_text = f"{headline}. {summary}"
                    else:
                        body_text = headline or summary

                    if len(body_text) > 160:
                        body_text = body_text[:157] + "..."

                    # Priority ranking: Exchange filings first (90), then watchlist/portfolio assets (85), then high conviction wire (80)
                    if is_exchange_filing:
                        prio = 90
                    elif is_user_asset:
                        prio = 85
                    else:
                        prio = 80

                    raw_candidates.append({
                        "type": "news",
                        "key": alert_key,
                        "sym": sym,
                        "title": news_title,
                        "body": body_text,
                        "url": f"/stocks/{sym}" if sym else "/",
                        "priority": prio,
                    })

            # Deduplicate across candidates and filter through ledger
            push_candidates = []
            seen_keys = set()
            for cand in raw_candidates:
                k = cand["key"]
                if k in seen_keys or is_alert_dispatched(k):
                    continue
                seen_keys.add(k)
                push_candidates.append(cand)

            # Sort by priority descending
            push_candidates.sort(key=lambda x: x["priority"], reverse=True)

            if push_candidates:
                logger.info(f"[INTERNAL-SYNC] Dispatching push notifications for {len(push_candidates)} eligible alerts.")

                MAX_INDIVIDUAL_ALERTS = 2
                INTER_ALERT_GAP_SECONDS = 2.0

                if len(push_candidates) <= MAX_INDIVIDUAL_ALERTS:
                    for alert in push_candidates:
                        try:
                            clean_t = clean_notification_headline(alert["title"])
                            clean_b = clean_notification_headline(alert["body"])
                            push_stats = broadcast_push(
                                title=clean_t,
                                body=clean_b,
                                url=alert["url"],
                                tag=f"alert-{alert['sym']}-{int(time.time() * 1000)}",
                            )
                            record_dispatched_alert(alert["key"])
                            if isinstance(push_stats, dict) and push_stats.get("sent", 0) > 0:
                                if alert["type"] == "catalyst":
                                    counts["catalysts_push_sent"] += push_stats["sent"]
                                else:
                                    counts["news_push_sent"] += push_stats["sent"]
                            logger.info(f"[INTERNAL-SYNC] Web push dispatch for {alert['key']}: {push_stats}")
                        except Exception as pe:
                            logger.warning(f"[INTERNAL-SYNC] Push dispatch error for {alert['key']}: {pe}")
                        time.sleep(INTER_ALERT_GAP_SECONDS)
                else:
                    # Smart Burst Throttling: Max 2 individual + 1 consolidated digest
                    top_alerts = push_candidates[:MAX_INDIVIDUAL_ALERTS]
                    overflow = push_candidates[MAX_INDIVIDUAL_ALERTS:]

                    for alert in top_alerts:
                        try:
                            clean_t = clean_notification_headline(alert["title"])
                            clean_b = clean_notification_headline(alert["body"])
                            push_stats = broadcast_push(
                                title=clean_t,
                                body=clean_b,
                                url=alert["url"],
                                tag=f"alert-{alert['sym']}-{int(time.time() * 1000)}",
                            )
                            record_dispatched_alert(alert["key"])
                            if isinstance(push_stats, dict) and push_stats.get("sent", 0) > 0:
                                if alert["type"] == "catalyst":
                                    counts["catalysts_push_sent"] += push_stats["sent"]
                                else:
                                    counts["news_push_sent"] += push_stats["sent"]
                            logger.info(f"[INTERNAL-SYNC] Web push dispatch for {alert['key']}: {push_stats}")
                        except Exception as pe:
                            logger.warning(f"[INTERNAL-SYNC] Push dispatch error for {alert['key']}: {pe}")
                        time.sleep(INTER_ALERT_GAP_SECONDS)

                    # Record all overflow alerts in ledger so they won't repeat
                    for alert in overflow:
                        record_dispatched_alert(alert["key"])

                    # Consolidated digest notification
                    overflow_symbols = list(dict.fromkeys([a["sym"] for a in overflow if a["sym"]]))
                    sym_str = ", ".join(overflow_symbols[:4])
                    if len(overflow_symbols) > 4:
                        sym_str += f" +{len(overflow_symbols) - 4} more"
                    digest_title = f"MIL Quant · +{len(overflow)} More Market Alerts"
                    digest_body = f"High-impact updates for {sym_str}" if sym_str else f"{len(overflow)} new regulatory filings & breaking news alerts."
                    try:
                        push_stats = broadcast_push(
                            title=digest_title,
                            body=digest_body,
                            url="/",
                            tag=f"digest-{int(time.time() * 1000)}",
                        )
                        if isinstance(push_stats, dict) and push_stats.get("sent", 0) > 0:
                            counts["news_push_sent"] += push_stats["sent"]
                        logger.info(f"[INTERNAL-SYNC] Consolidated digest push dispatch: {push_stats}")
                    except Exception as pe:
                        logger.warning(f"[INTERNAL-SYNC] Digest push dispatch warning: {pe}")

        except Exception as pe:
            logger.error(f"[INTERNAL-SYNC] Error during push notification dispatch: {pe}", exc_info=True)

    # 3. ML Tournament Summary -> data/models/tournament_summary.json
    if payload.tournament_summary:
        try:
            target_path = Path(os.getenv("MIL_TOURNAMENT_SUMMARY_PATH", "data/models/tournament_summary.json"))
            target_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = target_path.with_suffix(".tmp")
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(payload.tournament_summary, f, indent=2)
            os.replace(tmp_path, target_path)
            counts["tournament_summary"] = 1
            logger.info("[INTERNAL-SYNC] Atomically updated data/models/tournament_summary.json.")
        except Exception as e:
            logger.error(f"[INTERNAL-SYNC] Error writing tournament summary: {e}", exc_info=True)

    # 4. ML Forecasts -> update_precomputed_forecasts & data/models/precomputed_forecasts.json
    if payload.ml_forecasts:
        try:
            synced_forecast_count = update_precomputed_forecasts(payload.ml_forecasts)
            counts["ml_forecasts"] = synced_forecast_count
            logger.info(f"[INTERNAL-SYNC] Synced {synced_forecast_count} precomputed ML forecasts to cache.")
        except Exception as e:
            logger.error(f"[INTERNAL-SYNC] Error updating precomputed forecasts: {e}", exc_info=True)

    # 5 & 6. Atomic OHLCV Bars + Factor Updates + screener_latest_mv Invalidation
    # Single write_transaction guarantees zero partial commits if any write or cache invalidation fails, making retries safe & idempotent.
    if payload.ohlcv_bars or payload.factor_updates:
        db_t0 = time.monotonic()
        try:
            with db.write_transaction() as conn:
                now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
                if payload.ohlcv_bars:
                    from src.data.price_policy import upsert_ohlcv_records
                    bar_dicts = [
                        {
                            "symbol": b["symbol"],
                            "trading_date": b["trading_date"],
                            "series": b.get("series", "EQ"),
                            "open": b.get("open"),
                            "high": b.get("high"),
                            "low": b.get("low"),
                            "close": b["close"],
                            "prev_close": b.get("prev_close"),
                            "volume": b.get("volume", 0),
                            "turnover": b.get("turnover"),
                            "delivery_qty": b.get("delivery_qty"),
                            "trades_count": b.get("trades_count"),
                            "source": b.get("source") or "INTERNAL_SYNC",
                            "retrieval_timestamp": now_iso,
                            "auto_adjust": False,
                        }
                        for b in payload.ohlcv_bars
                    ]
                    written = upsert_ohlcv_records(conn, bar_dicts, default_source="INTERNAL_SYNC", auto_adjust=False)
                    counts["ohlcv_bars"] = written
                    logger.info(f"[INTERNAL-SYNC] Upserted {written} daily OHLCV bars.")

                if payload.factor_updates:
                    fact_tuples = []
                    for f in payload.factor_updates:
                        fact_tuples.append((
                            f["symbol"],
                            f["trading_date"],
                            f.get("close_cache"),
                            f.get("ret_1d"),
                            f.get("ret_5d"),
                            f.get("ret_20d"),
                            f.get("sma_20"),
                            f.get("sma_50"),
                            f.get("sma_200"),
                            f.get("volatility_annualized"),
                            f.get("vol_20d_annualized"),
                            f.get("rsi_14"),
                            f.get("beta_60d_nifty"),
                            f.get("volume_ratio_20d"),
                            f.get("volume_zscore_50d"),
                            f.get("distance_52w_high"),
                            f.get("distance_52w_low"),
                            int(f.get("is_orphaned", 0) or 0),
                            now_iso,
                        ))
                    conn.executemany("""
                        INSERT INTO quant_factors_daily (
                            symbol, trading_date, close_cache, ret_1d, ret_5d, ret_20d,
                            sma_20, sma_50, sma_200, volatility_annualized, vol_20d_annualized,
                            rsi_14, beta_60d_nifty, volume_ratio_20d, volume_zscore_50d,
                            distance_52w_high, distance_52w_low, is_orphaned, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(symbol, trading_date) DO UPDATE SET
                            close_cache=COALESCE(excluded.close_cache, quant_factors_daily.close_cache),
                            ret_1d=COALESCE(excluded.ret_1d, quant_factors_daily.ret_1d),
                            ret_5d=COALESCE(excluded.ret_5d, quant_factors_daily.ret_5d),
                            ret_20d=COALESCE(excluded.ret_20d, quant_factors_daily.ret_20d),
                            sma_20=COALESCE(excluded.sma_20, quant_factors_daily.sma_20),
                            sma_50=COALESCE(excluded.sma_50, quant_factors_daily.sma_50),
                            sma_200=COALESCE(excluded.sma_200, quant_factors_daily.sma_200),
                            volatility_annualized=COALESCE(excluded.volatility_annualized, quant_factors_daily.volatility_annualized),
                            vol_20d_annualized=COALESCE(excluded.vol_20d_annualized, quant_factors_daily.vol_20d_annualized),
                            rsi_14=COALESCE(excluded.rsi_14, quant_factors_daily.rsi_14),
                            beta_60d_nifty=COALESCE(excluded.beta_60d_nifty, quant_factors_daily.beta_60d_nifty),
                            volume_ratio_20d=COALESCE(excluded.volume_ratio_20d, quant_factors_daily.volume_ratio_20d),
                            volume_zscore_50d=COALESCE(excluded.volume_zscore_50d, quant_factors_daily.volume_zscore_50d),
                            distance_52w_high=COALESCE(excluded.distance_52w_high, quant_factors_daily.distance_52w_high),
                            distance_52w_low=COALESCE(excluded.distance_52w_low, quant_factors_daily.distance_52w_low),
                            is_orphaned=excluded.is_orphaned,
                            updated_at=excluded.updated_at
                    """, fact_tuples)
                    counts["factor_updates"] = len(fact_tuples)
                    logger.info(f"[INTERNAL-SYNC] Upserted {len(fact_tuples)} quant factor rows.")

                conn.execute("DELETE FROM screener_latest_mv")
                counts["screener_mv_cleared"] = 1
        except HTTPException:
            raise
        except Exception as e:
            logger.error(f"[INTERNAL-SYNC] Atomic sync transaction failed (rolled back): {e}", exc_info=True)
            raise HTTPException(status_code=500, detail=f"Internal sync failed atomically: {e}")
        finally:
            db_upsert_ms = round((time.monotonic() - db_t0) * 1000.0, 2)

    # 7. Autonomous Closed-Loop Post-Sync Orchestration
    # A. Recompute Portfolio Rebalance Targets (target_allocation_pct)
    if payload.factor_updates or payload.ml_forecasts or payload.tournament_summary:
        try:
            from src.quant.rebalance_engine import RebalanceEngine
            rebal_engine = RebalanceEngine(db)
            rebal_prop = rebal_engine.generate_daily_rebalance_proposal()
            counts["rebalance_proposals_generated"] = 1
            logger.info(f"[INTERNAL-SYNC] Autonomous rebalance proposal generated: {rebal_prop.get('proposal_id') if isinstance(rebal_prop, dict) else 'OK'}")
        except Exception as re_err:
            logger.warning(f"[INTERNAL-SYNC] Autonomous rebalance proposal warning: {re_err}")

    # B. Distill Copilot Knowledge Automatically
    if payload.news_articles or payload.catalysts or payload.ml_forecasts:
        try:
            from src.copilot.distiller import CopilotKnowledgeDistiller
            distiller = CopilotKnowledgeDistiller(db)
            distill_res = distiller.train()
            counts["copilot_distillation_trained"] = 1
            logger.info(f"[INTERNAL-SYNC] Autonomous CopilotKnowledgeDistiller trained: {distill_res}")
        except Exception as de_err:
            logger.warning(f"[INTERNAL-SYNC] Autonomous Copilot distillation warning: {de_err}")

    # C. Update supervisor_state & Invalidate Caches
    try:
        champion_id = None
        if payload.tournament_summary:
            champion_id = (
                payload.tournament_summary.get("champion_model")
                or payload.tournament_summary.get("active_model_id")
                or payload.tournament_summary.get("champion_id")
            )
        now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
        with db.write_transaction() as conn:
            conn.execute("""
                UPDATE supervisor_state
                SET active_model_id = COALESCE(?, active_model_id),
                    updated_at = ?
                WHERE singleton_id = 1
            """, (champion_id, now_iso))
    except Exception as se:
        logger.warning(f"[INTERNAL-SYNC] Supervisor state synchronization warning: {se}")

    # If prices, factors, or models were updated, invalidate in-memory screener & API caches
    if payload.ohlcv_bars or payload.factor_updates or payload.ml_forecasts:
        inv_t0 = time.monotonic()
        try:
            from src.api.main import invalidate_screener_cache, clear_all_api_caches
            invalidate_screener_cache()
            clear_all_api_caches()
            logger.info("[INTERNAL-SYNC] In-memory screener & API response caches invalidated.")
        except Exception as e:
            logger.warning(f"[INTERNAL-SYNC] Failed to invalidate screener cache: {e}")
        finally:
            cache_invalidation_ms = round((time.monotonic() - inv_t0) * 1000.0, 2)
        try:
            from src.storage.durable_state import mark_domain_dirty
            dirty_doms = []
            if payload.ohlcv_bars:
                dirty_doms.append("ohlcv")
            if payload.factor_updates:
                dirty_doms.append("factors")
            if dirty_doms:
                mark_domain_dirty(dirty_doms)
        except Exception:
            pass

    total_ms = round((time.monotonic() - sync_t0) * 1000.0, 2)
    timings_ms = {
        "payload_bytes": payload_bytes,
        "db_upsert_ms": db_upsert_ms,
        "cache_invalidation_ms": cache_invalidation_ms,
        "total_ms": total_ms,
    }
    logger.info(
        f"[INTERNAL-SYNC] Complete: payload_bytes={payload_bytes}, "
        f"db_upsert_ms={db_upsert_ms}, cache_invalidation_ms={cache_invalidation_ms}, total_ms={total_ms}"
    )

    return sanitize_for_json({
        "status": "synced",
        "counts": counts,
        "timings_ms": timings_ms,
        "timestamp": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    })


class ChampionArtifactItem(BaseModel):
    horizon_days: int
    run_id: str
    model_family: str
    train_start_date: str
    train_end_date: str
    feature_schema_version: str
    sha256: str
    artifact_b64: str
    total_samples: int = 0
    unique_symbols: int = 0
    oos_ic_mean: float = 0.0
    oos_rank_ic_mean: float = 0.0
    oos_ic_ir: float = 0.0
    oos_hit_rate_pct: float = 50.0
    top_decile_spread_bps: float = 0.0
    hyperparameters_json: str = "{}"
    feature_weights_json: str = "{}"


class ChampionArtifactsSyncPayload(BaseModel):
    manifest: Dict[str, Any] = Field(default_factory=dict)
    artifacts: List[ChampionArtifactItem] = Field(default_factory=list)


ALLOWED_CHAMPION_HORIZONS = {5, 20, 60}
MAX_ARTIFACTS_PER_SYNC = 3
MAX_ARTIFACT_B64_CHARS = 35_000_000
MAX_ARTIFACT_BYTES = 25_000_000
MAX_TOTAL_ARTIFACT_B64_CHARS = 70_000_000
MAX_TOTAL_ARTIFACT_BYTES = 50_000_000


@router.post("/sync-champion-artifacts")
def sync_champion_artifacts_endpoint(
    payload: ChampionArtifactsSyncPayload,
    _authorized: bool = Depends(verify_artifact_sync_token),
) -> Dict[str, Any]:
    """
    Receives promoted WalkForwardMLTrainer champion artifacts (.joblib) + manifest
    from external compute runners, validates horizon/schema/manifest/joblib integrity
    and SHA-256 checksums, stages atomically with full .bak/unlink/DB rollback, updates
    ml_training_runs, and invalidates caches.

    SECURITY NOTE: joblib deserialization executes Python pickle opcodes; therefore
    this endpoint treats any caller holding MIL_ARTIFACT_SYNC_SECRET as a fully trusted
    model/code producer and fails closed if MIL_ARTIFACT_SYNC_SECRET is unset.
    """
    import base64
    import hashlib
    import io
    import joblib
    import shutil
    from src.quant.ml_trainer import FEATURE_COLUMNS_8, FEATURE_SCHEMA_VERSION, invalidate_forecast_cache

    if not payload.artifacts:
        raise HTTPException(status_code=400, detail="EMPTY_ARTIFACTS_PAYLOAD")
    if len(payload.artifacts) > MAX_ARTIFACTS_PER_SYNC:
        raise HTTPException(status_code=413, detail="TOO_MANY_ARTIFACTS_IN_PAYLOAD")

    total_b64_chars = sum(len(item.artifact_b64 or "") for item in payload.artifacts)
    if total_b64_chars > MAX_TOTAL_ARTIFACT_B64_CHARS:
        raise HTTPException(status_code=413, detail="TOTAL_ARTIFACT_PAYLOAD_TOO_LARGE")

    models_dir = Path(os.getenv("MIL_MODELS_DIR", "data/models"))
    models_dir.mkdir(parents=True, exist_ok=True)
    db = DatabaseManager(DATABASE_PATH)

    manifest = payload.manifest or {}
    if manifest.get("status") != "PROMOTED":
        raise HTTPException(status_code=400, detail="MANIFEST_STATUS_NOT_PROMOTED")
    if manifest.get("feature_schema_version") != FEATURE_SCHEMA_VERSION:
        raise HTTPException(status_code=400, detail="MANIFEST_SCHEMA_VERSION_MISMATCH")
    manifest_horizons = manifest.get("horizons")
    if not isinstance(manifest_horizons, dict):
        raise HTTPException(status_code=400, detail="INVALID_OR_MISSING_MANIFEST_HORIZONS")

    seen_horizons: set[int] = set()
    decoded_items: List[tuple] = []
    total_raw_bytes = 0
    for item in payload.artifacts:
        h = int(item.horizon_days)
        if h not in ALLOWED_CHAMPION_HORIZONS:
            raise HTTPException(status_code=400, detail=f"UNSUPPORTED_HORIZON:{h}")
        if h in seen_horizons:
            raise HTTPException(status_code=400, detail=f"DUPLICATE_HORIZON:{h}")
        seen_horizons.add(h)

        if not (item.run_id or "").strip():
            raise HTTPException(status_code=400, detail=f"MISSING_RUN_ID for {h}D")
        if item.feature_schema_version != FEATURE_SCHEMA_VERSION:
            raise HTTPException(
                status_code=400,
                detail=f"SCHEMA_VERSION_MISMATCH for {h}D: {item.feature_schema_version} != {FEATURE_SCHEMA_VERSION}",
            )
        if int(item.total_samples or 0) < 100:
            raise HTTPException(status_code=400, detail=f"INSUFFICIENT_OOS_SAMPLES for {h}D")

        try:
            hp_check = json.loads(item.hyperparameters_json or "{}")
        except Exception:
            hp_check = {}
        if not isinstance(hp_check, dict) or hp_check.get("promotion_verdict") != "PROMOTED":
            raise HTTPException(status_code=400, detail=f"MISSING_PROMOTED_VERDICT for {h}D")

        h_key = f"{h}D"
        m_entry = manifest_horizons.get(h_key)
        expected_name = f"ml_champion_{h}d.joblib"
        if (
            not isinstance(m_entry, dict)
            or m_entry.get("promoted") is not True
            or m_entry.get("run_id") != item.run_id
            or m_entry.get("artifact") != expected_name
            or (m_entry.get("sha256") or "").strip().lower() != item.sha256.strip().lower()
        ):
            raise HTTPException(status_code=400, detail=f"MANIFEST_INCONSISTENCY for {h_key}")

        if len(item.artifact_b64) > MAX_ARTIFACT_B64_CHARS:
            raise HTTPException(status_code=413, detail=f"ARTIFACT_PAYLOAD_TOO_LARGE for {h}D")
        try:
            raw_bytes = base64.b64decode(item.artifact_b64.encode("ascii"), validate=True)
        except Exception:
            raise HTTPException(status_code=400, detail=f"INVALID_ARTIFACT_ENCODING for {h}D")
        if not raw_bytes or len(raw_bytes) > MAX_ARTIFACT_BYTES:
            raise HTTPException(status_code=413 if len(raw_bytes) > MAX_ARTIFACT_BYTES else 400, detail=f"INVALID_ARTIFACT_SIZE for {h}D")
        total_raw_bytes += len(raw_bytes)
        if total_raw_bytes > MAX_TOTAL_ARTIFACT_BYTES:
            raise HTTPException(status_code=413, detail="TOTAL_ARTIFACT_BYTES_TOO_LARGE")

        actual_sha = hashlib.sha256(raw_bytes).hexdigest()
        if not hmac.compare_digest(actual_sha, item.sha256.strip().lower()):
            raise HTTPException(
                status_code=400,
                detail=f"ARTIFACT_CHECKSUM_MISMATCH for {h}D",
            )

        # Trusted-producer joblib deserialization + schema verification before touching filesystem or DB
        try:
            loaded_obj = joblib.load(io.BytesIO(raw_bytes))
        except Exception:
            raise HTTPException(status_code=400, detail=f"CORRUPT_JOBLIB_ARTIFACT for {h}D")
        if (
            not isinstance(loaded_obj, dict)
            or not hasattr(loaded_obj.get("model"), "predict")
            or list(loaded_obj.get("feature_cols") or []) != list(FEATURE_COLUMNS_8)
            or loaded_obj.get("feature_schema_version") != FEATURE_SCHEMA_VERSION
        ):
            raise HTTPException(status_code=400, detail=f"INVALID_ARTIFACT_SCHEMA for {h}D")

        decoded_items.append((item, raw_bytes, actual_sha))

    # Ensure every horizon marked promoted in manifest is included in payload.artifacts
    manifest_promoted_horizons = {
        int(k.rstrip("D"))
        for k, v in manifest_horizons.items()
        if isinstance(v, dict) and v.get("promoted") is True
    }
    if manifest_promoted_horizons != seen_horizons:
        raise HTTPException(status_code=400, detail="MANIFEST_ARTIFACT_SET_MISMATCH")

    # Track (target_path, backup_path_or_None, existed_before) for full atomic rollback
    file_journal: List[tuple[Path, Optional[Path], bool]] = []
    prior_db_rows: Dict[int, List[Dict[str, Any]]] = {}
    synced_horizons: List[str] = []
    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    rollback_failed = False
    db_committed = False

    def _stage_replace(target_path: Path, data_bytes: bytes) -> None:
        tmp_path = target_path.with_name(f"{target_path.name}.tmp")
        tmp_path.write_bytes(data_bytes)
        existed = target_path.exists()
        bak_path: Optional[Path] = None
        if existed:
            bak_path = target_path.with_name(f"{target_path.name}.bak")
            shutil.copy2(target_path, bak_path)
        file_journal.append((target_path, bak_path, existed))
        os.replace(tmp_path, target_path)

    try:
        # Snapshot prior ml_training_runs state for affected horizons before mutation
        with db.connection_scope(read_only=True) as conn:
            for h in seen_horizons:
                rows = conn.execute(
                    "SELECT * FROM ml_training_runs WHERE horizon_days = ?",
                    (h,),
                ).fetchall()
                prior_db_rows[h] = [dict(r) for r in rows]

        for item, raw_bytes, actual_sha in decoded_items:
            h = int(item.horizon_days)
            _stage_replace(models_dir / f"ml_champion_{h}d.joblib", raw_bytes)
            _stage_replace(models_dir / f"ml_champion_{h}d.sha256", actual_sha.encode("utf-8"))

        _stage_replace(models_dir / "champion_manifest.json", json.dumps(payload.manifest, indent=2).encode("utf-8"))

        # Atomically update ml_training_runs promotion records
        with db.write_transaction() as conn:
            for item, _raw_bytes, actual_sha in decoded_items:
                h = int(item.horizon_days)
                conn.execute("UPDATE ml_training_runs SET is_champion = 0 WHERE horizon_days = ?", (h,))
                hp = json.loads(item.hyperparameters_json or "{}")
                hp["promotion_verdict"] = "PROMOTED"
                hp["artifact_sha256"] = actual_sha
                hp["feature_schema_version"] = item.feature_schema_version
                conn.execute(
                    """
                    INSERT OR REPLACE INTO ml_training_runs (
                        run_id, trained_at, model_family, horizon_days, train_start_date, train_end_date,
                        total_samples, unique_symbols, oos_ic_mean, oos_rank_ic_mean, oos_ic_ir,
                        oos_hit_rate_pct, top_decile_spread_bps, feature_weights_json, hyperparameters_json, is_champion
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)
                    """,
                    (
                        item.run_id, now_iso, item.model_family, h,
                        item.train_start_date, item.train_end_date,
                        item.total_samples, item.unique_symbols,
                        item.oos_ic_mean, item.oos_rank_ic_mean, item.oos_ic_ir,
                        item.oos_hit_rate_pct, item.top_decile_spread_bps,
                        item.feature_weights_json, json.dumps(hp),
                    ),
                )
                synced_horizons.append(f"{h}D")
        db_committed = True

        invalidate_forecast_cache()
    except HTTPException:
        raise
    except Exception as exc:
        rollback_errors: List[str] = []
        for target_path, bak_path, existed in reversed(file_journal):
            try:
                if existed and bak_path is not None and bak_path.exists():
                    shutil.copy2(bak_path, target_path)
                elif not existed and target_path.exists():
                    target_path.unlink()
            except Exception as rb_exc:
                rollback_failed = True
                rollback_errors.append(f"{target_path.name}: {rb_exc}")

        if db_committed:
            try:
                with db.write_transaction() as conn:
                    for h, prev_rows in prior_db_rows.items():
                        conn.execute("DELETE FROM ml_training_runs WHERE horizon_days = ?", (h,))
                        for pr in prev_rows:
                            cols = list(pr.keys())
                            placeholders = ", ".join(["?"] * len(cols))
                            conn.execute(
                                f"INSERT INTO ml_training_runs ({', '.join(cols)}) VALUES ({placeholders})",
                                [pr[c] for c in cols],
                            )
            except Exception as db_rb_exc:
                rollback_failed = True
                rollback_errors.append(f"db_rollback: {db_rb_exc}")

        logger.error(
            f"[INTERNAL-SYNC] Champion artifact sync failed ({exc}); rollback_errors={rollback_errors}",
            exc_info=True,
        )
        detail = f"CHAMPION_SYNC_FAILED: {exc}"
        if rollback_errors:
            detail += f" | ROLLBACK_ERRORS: {'; '.join(rollback_errors)}"
        raise HTTPException(status_code=500, detail=detail)
    finally:
        if not rollback_failed:
            for _target_path, bak_path, _existed in file_journal:
                if bak_path is not None and bak_path.exists():
                    try:
                        bak_path.unlink()
                    except Exception:
                        pass

    return sanitize_for_json({
        "status": "synced",
        "synced_horizons": synced_horizons,
        "timestamp": now_iso,
    })
