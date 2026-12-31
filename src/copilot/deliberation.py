"""
Market Intelligence Lab — Multi-Agent Deliberation & Quantitative Copilot Architecture.
Milestone B12.0: Upgraded Intent-Routed Institutional Quantitative Intelligence.

Supports 4 Intelligent Modes:
1. DIRECT_QA: Concise, data-grounded answers citing exact prices, ML alpha bps, RSI/SMA, and news.
2. COMPARE: Head-to-head multi-stock quantitative comparison across momentum, ML drift, fundamentals, and risk.
3. PORTFOLIO_WATCHLIST: Actionable analysis of user watchlists, portfolio exposure, and screener leaders.
4. DEBATE_THESIS: 3-agent institutional committee (Bull Analyst -> Bear Analyst -> PM Judge).

Supports live multi-turn history and live streaming via Server-Sent Events (SSE).
"""

import os
import re
import gc
import json
import time
import asyncio
import logging
from datetime import datetime, timezone
from typing import AsyncGenerator, Dict, Any, List, Optional, Tuple

LLM_STAGE_TIMEOUT_SEC = 12.0

from src.copilot.llm_client import (
    get_copilot_client,
    is_live_llm_configured,
    call_llm_completion,
    get_last_call_telemetry,
    set_last_call_telemetry,
    sanitize_assistant_output,
)
from src.copilot.distiller import CopilotKnowledgeDistiller, store_teacher_trace
from src.copilot.mcp_bridge import QuantMCPBridge
from src.copilot.trader_dna import TraderDNAEngine
from src.copilot.memory_store import CopilotMemoryStore
from src.copilot.regime_analogs import PITMarketRegimeAnalogEngine
from src.portfolio.position_sizer import FrictionAwarePositionSizer
from src.copilot.live_tools import fetch_live_intraday_quote, search_live_web_catalysts
from src.storage.database import DatabaseManager
from src.api.utils import DATABASE_PATH

logger = logging.getLogger("copilot.deliberation")

ALIAS_MAP: Dict[str, str] = {
    "SUZLON": "SUZLON",
    "RELIANCE": "RELIANCE", "RIL": "RELIANCE",
    "TCS": "TCS",
    "INFOSYS": "INFY", "INFY": "INFY",
    "HDFC": "HDFCBANK", "HDFCBANK": "HDFCBANK", "HDFC BANK": "HDFCBANK",
    "ICICI": "ICICIBANK", "ICICIBANK": "ICICIBANK", "ICICI BANK": "ICICIBANK",
    "SBI": "SBIN", "SBIN": "SBIN", "STATE BANK": "SBIN", "STATE BANK OF INDIA": "SBIN",
    "BHARTI": "BHARTIARTL", "AIRTEL": "BHARTIARTL", "BHARTIARTL": "BHARTIARTL",
    "ITC": "ITC",
    "COLPAL": "COLPAL", "COLGATE": "COLPAL", "COLGATE PALMOLIVE": "COLPAL",
    "HINDUNILVR": "HINDUNILVR", "HUL": "HINDUNILVR",
    "LT": "LT", "L&T": "LT", "LARSEN": "LT",
    "TATA MOTORS": "TATAMOTORS", "TATAMOTORS": "TATAMOTORS",
    "TATA STEEL": "TATASTEEL", "TATASTEEL": "TATASTEEL",
    "RVNL": "RVNL", "BEL": "BEL", "HAL": "HAL", "BHEL": "BHEL",
    "NHPC": "NHPC", "NTPC": "NTPC", "ONGC": "ONGC", "COAL INDIA": "COALINDIA", "COALINDIA": "COALINDIA",
    "ZOMATO": "ETERNAL", "ETERNAL": "ETERNAL",
    "BAJAJ FINANCE": "BAJFINANCE", "BAJFINANCE": "BAJFINANCE",
    "MOREPENLAB": "MOREPENLAB", "TRIDENT": "TRIDENT", "DRONACHRYA": "DRONACHRYA",
    "WIPRO": "WIPRO", "HCLTECH": "HCLTECH", "MARUTI": "MARUTI",
    "SUNPHARMA": "SUNPHARMA", "ASIANPAINT": "ASIANPAINT", "KOTAKBANK": "KOTAKBANK",
    "AXISBANK": "AXISBANK", "ADANIENT": "ADANIENT", "ADANIPORTS": "ADANIPORTS",
    "POWERGRID": "POWERGRID", "TITAN": "TITAN", "IRFC": "IRFC", "PFC": "PFC", "RECLTD": "RECLTD"
}


class MultiAgentDeliberationEngine:
    def __init__(self, bridge: Optional[Any] = None):
        if bridge is not None and hasattr(bridge, "get_connection"):
            self.db = bridge
            self.bridge = QuantMCPBridge(db_manager=self.db)
        elif bridge is not None and hasattr(bridge, "db"):
            self.bridge = bridge
            self.db = self.bridge.db
        else:
            self.bridge = bridge or QuantMCPBridge()
            self.db = getattr(self.bridge, "db", None) or DatabaseManager()
        self.trader_dna = TraderDNAEngine(self.db)
        self.memory_store = CopilotMemoryStore(self.db)
        self.position_sizer = FrictionAwarePositionSizer(db=self.db)
        self.regime_analogs = PITMarketRegimeAnalogEngine(db=self.db)

    def _get_active_alias_map(self) -> Dict[str, str]:
        """Returns the base ALIAS_MAP merged with dynamic aliases from securities_master."""
        if hasattr(self, "_cached_alias_map") and self._cached_alias_map:
            return self._cached_alias_map

        merged = dict(ALIAS_MAP)
        try:
            if hasattr(self, "db") and self.db is not None:
                with self.db.get_connection() as conn:
                    rows = conn.execute(
                        "SELECT symbol, company_name FROM securities_master WHERE is_active = 1 ORDER BY symbol ASC"
                    ).fetchall()
                    for r in rows:
                        sym = str(r["symbol"]).strip().upper()
                        merged[sym] = sym
                        cname = (r["company_name"] or "").strip().upper()
                        # Add clean company name without Ltd / Limited suffixes
                        clean_cname = re.sub(r"\b(LTD|LIMITED|PVT|CORP|CORPORATION|INC)\b", "", cname).strip()
                        if clean_cname and 3 <= len(clean_cname) <= 25 and clean_cname not in merged:
                            merged[clean_cname] = sym
        except Exception:
            pass
        self._cached_alias_map = merged
        return merged

    # ─────────────────────────────────────────────────────────────────────────────
    # 1. SYMBOL EXTRACTION & INTENT CLASSIFICATION
    # ─────────────────────────────────────────────────────────────────────────────

    def _extract_symbols(self, prompt: str, default_symbol: Optional[str] = None) -> List[str]:
        """Extracts up to 3 stock symbols mentioned in prompt, resolving aliases."""
        syms: List[str] = []
        p_upper = " " + (prompt or "").upper() + " "
        active_aliases = self._get_active_alias_map()

        # 1. Check known multi-word / single-word aliases first
        for alias, canonical in sorted(active_aliases.items(), key=lambda x: -len(x[0])):
            pattern = r"\b" + re.escape(alias) + r"\b"
            if re.search(pattern, p_upper):
                if canonical not in syms:
                    syms.append(canonical)
                if len(syms) >= 3:
                    break

        # 2. General 2-10 char uppercase tokens
        stopwords = {
            "WHAT", "WHEN", "WHERE", "WHICH", "THAT", "THIS", "WILL", "HAVE", "WITH",
            "FROM", "ABOUT", "TODAY", "STOCK", "STOCKS", "VS", "THE", "AND", "FOR",
            "ARE", "CAN", "HOW", "WHY", "DID", "BUY", "SELL", "HOLD", "HIGH", "LOW",
            "DROP", "MOVE", "GAIN", "FALL", "NEWS", "OPEN", "CLOSE", "VIEW", "DEBATE",
            "BULL", "BEAR", "MEMO", "PE", "ROE", "OPM", "SMA", "RSI", "NSE", "BSE", "MIL"
        }
        if len(syms) < 3:
            for match in re.findall(r"\b[A-Z0-9-]{2,12}\b", p_upper):
                token = match.strip()
                if token in stopwords:
                    continue
                if (token in active_aliases.values() or token in active_aliases) and token not in syms:
                    syms.append(active_aliases.get(token, token))
                if len(syms) >= 3:
                    break

        # 3. Include default symbol if specified and not already present
        if default_symbol and default_symbol not in ("NIFTY 50", "UNIVERSE", ""):
            clean_def = default_symbol.strip().upper()
            clean_def = active_aliases.get(clean_def, clean_def)
            if clean_def not in syms:
                syms.insert(0, clean_def)

        return syms[:3]

    def _classify_intent(self, prompt: str, symbols: List[str]) -> str:
        """
        Classifies user prompt into 1 of 4 modes:
        - DEBATE_THESIS: Bull vs Bear 3-agent committee
        - COMPARE: Multi-stock head-to-head comparison
        - PORTFOLIO_WATCHLIST: Portfolio, watchlist, or screener queries
        - DIRECT_QA: Direct, conversational Q&A on specific ticker or market
        """
        p = (prompt or "").lower().strip()

        # 1. DEBATE_THESIS: explicit request for bull/bear committee or investment memo
        debate_triggers = [
            "debate", "bull vs bear", "bull and bear", "investment memo",
            "trade thesis", "bear thesis", "bull thesis", "committee", "3-agent"
        ]
        if any(t in p for t in debate_triggers) or p in ("debate bull vs bear thesis", "debate thesis"):
            return "DEBATE_THESIS"

        # 2. COMPARE: 2+ symbols or comparison operators
        compare_triggers = [" vs ", " vs. ", "compare", "better", "difference between", "head to head", "which is better"]
        if len(symbols) >= 2 or any(t in p for t in compare_triggers):
            return "COMPARE"

        # 3. PORTFOLIO_WATCHLIST: watchlist, holdings, or screener overview
        portfolio_triggers = ["watchlist", "portfolio", "holdings", "screener", "top stocks", "top picks", "my stocks"]
        if any(t in p for t in portfolio_triggers) and not any(sym.lower() in p for sym in symbols):
            return "PORTFOLIO_WATCHLIST"

        # 4. DIRECT_QA: Default for all specific questions, follow-ups, and inquiries
        return "DIRECT_QA"

    # ─────────────────────────────────────────────────────────────────────────────
    # 2. RICH MULTI-SOURCE GROUNDING CONTEXT
    # ─────────────────────────────────────────────────────────────────────────────

    def _build_grounded_context(
        self,
        symbols: List[str],
        context_override: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """
        Queries live SQLite & precomputed caches for target symbols and macro telemetry in < 15ms.
        """
        stocks_data: Dict[str, Any] = {}
        target_syms = symbols if symbols else ["NIFTY 50"]

        with self.db.get_connection() as conn:
            for s in target_syms:
                sym = s.strip().upper()
                # 1. Fundamentals & technicals (live settled close from ohlcv_daily + non-null fundamentals)
                funds = self.bridge.get_stock_fundamentals(sym)
                # 2. Historical drawdown, swing dip, and 52W range telemetry (750 bars / ~3 years)
                drawdowns = self.bridge.get_historical_drawdown_telemetry(sym)
                # 3. Multi-horizon ML forecast
                ml_fc = self.bridge.get_ml_champion_forecast(sym)
                # 4. GARCH 20D bounds
                garch = self.bridge.get_forecast_bounds(sym)
                # 5. Latest 3 catalysts
                catalysts = []
                try:
                    cats = conn.execute("""
                        SELECT causal_headline, triggered_at
                        FROM market_catalysts
                        WHERE symbol = ?
                        ORDER BY triggered_at DESC
                        LIMIT 3
                    """, (sym,)).fetchall()
                    catalysts = [dict(c) for c in cats]
                except Exception as ce:
                    logger.debug(f"[COPILOT] Catalysts query error for {sym}: {ce}")

                # 6. Latest 3 news headlines
                news = []
                try:
                    news_rows = conn.execute("""
                        SELECT title, source, published_at, impact_direction
                        FROM equity_news_feed
                        WHERE symbol = ?
                        ORDER BY published_at DESC
                        LIMIT 3
                    """, (sym,)).fetchall()
                    news = [dict(n) for n in news_rows]
                except Exception as ne:
                    logger.debug(f"[COPILOT] News query error for {sym}: {ne}")

                # 7. Exact verified historical lookback bars (up to 65 daily bars for 5D, 20D, 60D lookbacks)
                from src.data.price_policy import sql_verified_live_analytics_filter
                live_ohlcv_pred = sql_verified_live_analytics_filter("o")
                bars_rows = conn.execute(f"""
                    SELECT o.trading_date, o.close, o.high, o.low, o.volume, o.source
                    FROM ohlcv_daily o
                    WHERE o.symbol = ? AND (o.series = 'EQ' OR o.series IS NULL OR o.series = '')
                      AND {live_ohlcv_pred}
                    ORDER BY o.trading_date DESC, o.retrieval_timestamp DESC
                    LIMIT 65
                """, (sym,)).fetchall()
                bars = [dict(b) for b in bars_rows]

                latest_close = (
                    float(bars[0]["close"])
                    if len(bars) > 0 and bars[0].get("close")
                    else (float(funds["current_price"]) if funds.get("current_price") is not None else None)
                )
                latest_date = bars[0]["trading_date"] if len(bars) > 0 else funds.get("as_of_date")
                close_5d_ago = float(bars[5]["close"]) if len(bars) > 5 and bars[5].get("close") else None
                date_5d_ago = bars[5]["trading_date"] if len(bars) > 5 else None
                close_20d_ago = float(bars[20]["close"]) if len(bars) > 20 and bars[20].get("close") else None
                date_20d_ago = bars[20]["trading_date"] if len(bars) > 20 else None
                close_60d_ago = float(bars[60]["close"]) if len(bars) > 60 and bars[60].get("close") else None
                date_60d_ago = bars[60]["trading_date"] if len(bars) > 60 else None

                ret_5d_pct = round(((latest_close - close_5d_ago) / close_5d_ago) * 100, 2) if (latest_close is not None and close_5d_ago and close_5d_ago > 0) else None
                ret_20d_pct = round(((latest_close - close_20d_ago) / close_20d_ago) * 100, 2) if (latest_close is not None and close_20d_ago and close_20d_ago > 0) else None
                ret_60d_pct = round(((latest_close - close_60d_ago) / close_60d_ago) * 100, 2) if (latest_close is not None and close_60d_ago and close_60d_ago > 0) else None

                settled_eod_close = latest_close
                current_price = (
                    settled_eod_close
                    if (settled_eod_close is not None and settled_eod_close > 0)
                    else funds.get("current_price")
                )

                # 8. Live Intraday Quote (< 2.5s timeout, 60s cache) - never overwrite settled_eod_close
                live_q: Dict[str, Any] = {}
                if os.getenv("MIL_OFFLINE_TEST_MODE") != "1":
                    try:
                        live_q = fetch_live_intraday_quote(sym, self.db)
                        if live_q.get("is_live") and live_q.get("ltp"):
                            current_price = float(live_q["ltp"])
                    except Exception as lqe:
                        logger.debug(f"[COPILOT] Live intraday quote fetch error for {sym}: {lqe}")

                # 9. Live Web Search & News Catalysts (< 2.5s timeout, 300s cache)
                live_web: List[Dict[str, Any]] = []
                try:
                    cname = funds.get("company_name", sym)
                    live_web = search_live_web_catalysts(sym, cname, "")
                except Exception as webe:
                    logger.debug(f"[COPILOT] Live web catalyst search error for {sym}: {webe}")

                stocks_data[sym] = {
                    "symbol": sym,
                    "company_name": funds.get("company_name", sym),
                    "sector": funds.get("sector", "Equity"),
                    "current_price": current_price,
                    "as_of_date": latest_date,
                    "latest_close": latest_close,
                    "latest_date": latest_date,
                    "close_5d_ago": close_5d_ago,
                    "date_5d_ago": date_5d_ago,
                    "ret_5d_pct": ret_5d_pct,
                    "close_20d_ago": close_20d_ago,
                    "date_20d_ago": date_20d_ago,
                    "ret_20d_pct": ret_20d_pct,
                    "close_60d_ago": close_60d_ago,
                    "date_60d_ago": date_60d_ago,
                    "ret_60d_pct": ret_60d_pct,
                    "lookback_bars": bars,
                    "technicals": funds.get("technicals", {}),
                    "fundamentals": funds.get("fundamentals", {}),
                    "historical_drawdowns": drawdowns,
                    "forecast_20d": garch,
                    "ml_forecast": ml_fc,
                    "catalysts": catalysts,
                    "news": news,
                    "live_quote": live_q,
                    "live_web_catalysts": live_web,
                    "price_evidence": {
                        "settled_eod_close": settled_eod_close,
                        "settled_eod_date": latest_date,
                        "settled_eod_source": bars[0].get("source") if bars else "ohlcv_daily",
                        "live_quote_price": live_q.get("ltp") if isinstance(live_q, dict) else None,
                        "live_quote_source": live_q.get("source") if isinstance(live_q, dict) else None,
                        "live_quote_as_of": live_q.get("timestamp") if isinstance(live_q, dict) else None,
                        "has_price_divergence": bool(
                            isinstance(live_q, dict)
                            and live_q.get("ltp")
                            and settled_eod_close
                            and abs(float(live_q["ltp"]) - float(settled_eod_close)) / max(float(settled_eod_close), 1.0) > 0.005
                        ),
                    },
                }

            # Global database coverage counts (distinct from selected symbol scope)
            global_coverage: Dict[str, Any] = {
                "active_universe_count": 0,
                "same_session_verified_count": 0,
                "latest_available_count": 0,
                "latest_verified_date": None,
            }
            try:
                from src.data.price_policy import sql_verified_live_analytics_filter
                live_o_pred = sql_verified_live_analytics_filter("o")
                act_row = conn.execute(
                    "SELECT COUNT(*) FROM securities_master WHERE is_active = 1 AND COALESCE(instrument_type, 'EQ') = 'EQ'"
                ).fetchone()
                global_coverage["active_universe_count"] = int(act_row[0] or 0) if act_row else 0
                dt_row = conn.execute(
                    f"""
                    SELECT MAX(q.trading_date)
                    FROM quant_factors_daily q
                    JOIN ohlcv_daily o ON o.symbol = q.symbol AND o.trading_date = q.trading_date
                    JOIN securities_master s ON s.symbol = q.symbol
                    WHERE COALESCE(q.is_orphaned, 0) = 0
                      AND s.is_active = 1
                      AND COALESCE(s.instrument_type, 'EQ') = 'EQ'
                      AND {live_o_pred}
                    """
                ).fetchone()
                lv_dt = dt_row[0] if dt_row else None
                global_coverage["latest_verified_date"] = lv_dt
                if lv_dt:
                    ss_row = conn.execute(
                        f"""
                        SELECT COUNT(DISTINCT q.symbol)
                        FROM quant_factors_daily q
                        JOIN ohlcv_daily o ON o.symbol = q.symbol AND o.trading_date = q.trading_date
                        JOIN securities_master s ON s.symbol = q.symbol
                        WHERE q.trading_date = ?
                          AND COALESCE(q.is_orphaned, 0) = 0
                          AND s.is_active = 1
                          AND COALESCE(s.instrument_type, 'EQ') = 'EQ'
                          AND {live_o_pred}
                        """,
                        (lv_dt,),
                    ).fetchone()
                    global_coverage["same_session_verified_count"] = int(ss_row[0] or 0) if ss_row else 0
                    la_row = conn.execute(
                        f"""
                        SELECT COUNT(DISTINCT q.symbol)
                        FROM quant_factors_daily q
                        JOIN ohlcv_daily o ON o.symbol = q.symbol AND o.trading_date = q.trading_date
                        JOIN securities_master s ON s.symbol = q.symbol
                        WHERE q.trading_date <= ?
                          AND COALESCE(q.is_orphaned, 0) = 0
                          AND s.is_active = 1
                          AND COALESCE(s.instrument_type, 'EQ') = 'EQ'
                          AND {live_o_pred}
                        """,
                        (lv_dt,),
                    ).fetchone()
                    global_coverage["latest_available_count"] = int(la_row[0] or 0) if la_row else 0
            except Exception as cov_err:
                logger.debug(f"Global coverage query error: {cov_err}")

            # Global Watchlist & Portfolio context
            try:
                watch_rows = conn.execute("SELECT * FROM user_watchlists ORDER BY symbol ASC").fetchall()
                watchlists = [dict(w) for w in watch_rows]
            except Exception as we:
                logger.debug(f"Watchlist context query error: {we}")
                watchlists = []

            try:
                pos_rows = conn.execute("SELECT * FROM portfolio_positions WHERE quantity > 0 ORDER BY symbol ASC").fetchall()
                positions = [dict(p) for p in pos_rows]
            except Exception as pe:
                logger.debug(f"Portfolio context query error: {pe}")
                positions = []

        macro = self.bridge.get_macro_context()

        # Top screener leaders (only query if general intent or explicitly requested to conserve memory)
        screener_leaders: List[Dict[str, Any]] = []
        if not symbols or (context_override and context_override.get("include_screener")):
            now_ts = time.time()
            if hasattr(self, "_cached_screener_leaders") and (now_ts - getattr(self, "_cached_screener_ts", 0)) < 300:
                screener_leaders = self._cached_screener_leaders
            else:
                try:
                    from src.quant.screener import FactorScreener
                    scr = FactorScreener(self.db)
                    top_df = scr.screen(limit=5)
                    if not top_df.empty:
                        screener_leaders = top_df[["symbol", "close", "composite_score", "ret_20d"]].to_dict(orient="records")
                        self._cached_screener_leaders = screener_leaders
                        self._cached_screener_ts = now_ts
                except Exception as se:
                    logger.debug(f"Screener leader query: {se}")

        # Account & portfolio telemetry for quant reasoning
        portfolio_telemetry: Dict[str, Any] = {}
        account_summary: Dict[str, Any] = {}
        try:
            from src.quant.execution_engine import PaperTradingEngine
            exec_eng = PaperTradingEngine(self.db)
            account_id = context_override.get("account_id", "paper_alpha_2") if context_override else "paper_alpha_2"
            account_summary = exec_eng.get_account_summary(account_id)
            portfolio_telemetry["paper_alpha_2"] = exec_eng.get_account_summary("paper_alpha_2")
            portfolio_telemetry["paper_manual_1"] = exec_eng.get_account_summary("paper_manual_1")
            portfolio_telemetry["paper_alpha_1"] = exec_eng.get_account_summary("paper_alpha_1")
        except Exception as pe:
            logger.debug(f"Portfolio telemetry query error: {pe}")

        # Trader DNA behavioral profiling
        trader_profile: Dict[str, Any] = {}
        trader_dna_prompt = ""
        try:
            trader_profile = self.trader_dna.get_live_execution_profile()
            trader_dna_prompt = self.trader_dna.format_dna_for_prompt()
        except Exception as te:
            logger.debug(f"[COPILOT] Trader DNA profile fetch skipped: {te}")

        # Conversational episodic memory retrieval
        episodes: List[Dict[str, Any]] = []
        memory_prompt = ""
        try:
            episodes = self.memory_store.retrieve_relevant_episodes(target_syms, "")
            memory_prompt = self.memory_store.format_episodes_for_prompt(episodes)
        except Exception as me:
            logger.debug(f"[COPILOT] Episodic memory fetch skipped: {me}")

        primary_sym = target_syms[0] if target_syms else "NIFTY 50"
        primary_data = stocks_data.get(primary_sym, {})

        conformal_cones = None
        try:
            px_now = float(primary_data.get("latest_close", primary_data.get("current_price", 0.0)) or 0.0)
            if px_now > 0:
                from src.quant.conformal_cones import compute_conformal_price_cone
                from src.quant.regime_hmm import load_regime_hmm_state

                hmm_reg = load_regime_hmm_state().get("latest_regime", "HIGH_VOL_CHOP")
                fc20 = primary_data.get("forecast_20d") or {}
                exp_ret = float(fc20.get("expected_return_pct", 0.0) or 0.0) / 100.0
                ann_vol = float((primary_data.get("technicals") or {}).get("volatility_annualized") or 0.25)
                conformal_cones = compute_conformal_price_cone(
                    current_price=px_now,
                    expected_return=exp_ret,
                    annual_vol=ann_vol,
                    horizon_days=20,
                    regime=hmm_reg,
                )
        except Exception:
            conformal_cones = None

        return {
            "symbols": target_syms,
            "primary_symbol": primary_sym,
            "stocks": stocks_data,
            # Backward-compatible root keys for single-symbol callers
            "symbol": primary_sym,
            "company_name": primary_data.get("company_name", primary_sym),
            "price": primary_data.get("current_price", 0.0),
            "current_price": primary_data.get("current_price", 0.0),
            "as_of_date": primary_data.get("as_of_date"),
            "latest_close": primary_data.get("latest_close", primary_data.get("current_price", 0.0)),
            "latest_date": primary_data.get("latest_date", primary_data.get("as_of_date")),
            "close_5d_ago": primary_data.get("close_5d_ago"),
            "date_5d_ago": primary_data.get("date_5d_ago"),
            "ret_5d_pct": primary_data.get("ret_5d_pct"),
            "close_20d_ago": primary_data.get("close_20d_ago"),
            "date_20d_ago": primary_data.get("date_20d_ago"),
            "ret_20d_pct": primary_data.get("ret_20d_pct"),
            "close_60d_ago": primary_data.get("close_60d_ago"),
            "date_60d_ago": primary_data.get("date_60d_ago"),
            "ret_60d_pct": primary_data.get("ret_60d_pct"),
            "trend": primary_data.get("technicals", {}).get("trend_regime", "NEUTRAL"),
            "technicals": primary_data.get("technicals", {}),
            "fundamentals": primary_data.get("fundamentals", {}),
            "historical_drawdowns": primary_data.get("historical_drawdowns", {}),
            "forecast_20d": primary_data.get("forecast_20d", {}),
            "conformal_cones": conformal_cones,
            "ml_forecast": primary_data.get("ml_forecast", {}),
            "recent_actions": self.bridge.get_nse_corporate_actions(primary_sym)[:3],
            "macro_environment": macro,
            "news_headlines": primary_data.get("news", []),
            "recent_news": primary_data.get("news", []),
            "account_summary": account_summary,
            "portfolio_telemetry": portfolio_telemetry,
            "user_watchlists": [dict(w) for w in watchlists],
            "portfolio_positions": [dict(p) for p in positions],
            "screener_leaders": screener_leaders,
            "trader_dna": trader_profile,
            "trader_dna_prompt": trader_dna_prompt,
            "memory_episodes": episodes,
            "memory_prompt": memory_prompt,
            "live_quote": primary_data.get("live_quote"),
            "live_web_catalysts": primary_data.get("live_web_catalysts", []),
            "price_evidence": primary_data.get("price_evidence", {}),
            "global_coverage": global_coverage,
        }

    def build_quant_context(
        self,
        symbol: str,
        context_override: Optional[Dict[str, Any]] = None
    ) -> Dict[str, Any]:
        """Backward-compatible single-symbol context builder."""
        sym = symbol.strip().upper()
        return self._build_grounded_context([sym], context_override)

    _get_quant_context = build_quant_context

    # ─────────────────────────────────────────────────────────────────────────────
    # 3. DIRECT RESPONSE GENERATOR (TELEGRAM & ASYNC CALLS)
    # ─────────────────────────────────────────────────────────────────────────────

    async def generate_direct_response(
        self,
        prompt: str,
        symbol: Optional[str] = None,
        history: Optional[List[Dict[str, str]]] = None
    ) -> str:
        """
        Generates a direct, grounded quantitative response without SSE chunk wrappers.
        Used by Telegram Pocket Terminal and non-streaming REST callers.
        """
        symbols = self._extract_symbols(prompt, default_symbol=symbol)
        intent = self._classify_intent(prompt, symbols)
        loop = asyncio.get_running_loop()
        grounded = await loop.run_in_executor(None, self._build_grounded_context, symbols)

        # Check if live LLM is configured (Groq / Gemini)
        if is_live_llm_configured():
            try:
                reply = await self._call_llm_intent(intent, prompt, grounded, history)
                if reply and len(reply.strip()) > 30:
                    clean_res = reply.strip()
                    try:
                        primary = symbols[0] if symbols else (symbol or "NIFTY 50")
                        self.memory_store.distill_and_record_turn(prompt, primary, clean_res)
                    except Exception:
                        pass
                    return clean_res
            except Exception as e:
                logger.warning(f"[COPILOT] Live LLM call failed ({e}), using deterministic synthesis.")

        # Deterministic Grounded Synthesis Fallback
        ans = ""
        if intent == "COMPARE":
            ans = self._generate_deterministic_comparison(symbols, grounded)
        elif intent == "PORTFOLIO_WATCHLIST":
            ans = self._generate_deterministic_portfolio_watchlist(grounded)
        elif intent == "DEBATE_THESIS":
            memo, _ = self._generate_deterministic_judge(grounded)
            ans = memo
        else:
            ans = self._generate_deterministic_qa(prompt, grounded)

        try:
            primary = symbols[0] if symbols else (symbol or "NIFTY 50")
            self.memory_store.distill_and_record_turn(prompt, primary, ans)
        except Exception:
            pass
        return ans

    # ─────────────────────────────────────────────────────────────────────────────
    # 4. SSE STREAMING INTERFACE (WEB COPILOT DRAWER)
    # ─────────────────────────────────────────────────────────────────────────────

    async def run_deliberation_stream(
        self,
        symbol: str,
        user_prompt: str = "Debate Bull vs Bear Thesis",
        context_override: Optional[Dict[str, Any]] = None,
        history: Optional[List[Dict[str, str]]] = None
    ) -> AsyncGenerator[str, None]:
        """
        Main SSE Streaming entry point. Intelligently routes between:
        - DIRECT_QA: 2-3 paragraph sharp response
        - COMPARE: Multi-stock head-to-head table
        - PORTFOLIO_WATCHLIST: Watchlist & screener analysis
        - DEBATE_THESIS: 3-agent committee (Bull -> Bear -> Judge)
        """
        symbols = self._extract_symbols(user_prompt, default_symbol=symbol)
        intent = self._classify_intent(user_prompt, symbols)
        primary_sym = symbols[0] if symbols else (symbol or "NIFTY 50")

        # 1. Telemetry Query Event
        yield self._sse_event({
            "stage": "telemetry",
            "status": f"Querying quantitative factors & ML forecasts for {primary_sym}...",
            "progress": 10
        })
        await asyncio.sleep(0.1)

        loop = asyncio.get_running_loop()
        grounded = await loop.run_in_executor(None, self._build_grounded_context, symbols, context_override)

        # 1b. Live Market Telemetry & Trader DNA Event
        live_q = grounded.get("live_quote") or {}
        dna = grounded.get("trader_dna") or {}
        streak = dna.get("consecutive_losses", 0)
        dna_badge = "Active"
        if dna.get("in_defensive_cooldown"):
            dna_badge = f"Defensive Cooldown ({streak}L Streak)"
        elif streak >= 2:
            dna_badge = f"Defensive Sizing ({streak}L Streak)"

        yield self._sse_event({
            "stage": "live_telemetry",
            "status": f"Fused live market pulse & behavioral DNA for {primary_sym}...",
            "progress": 20,
            "live_quote": {
                "symbol": primary_sym,
                "ltp": live_q.get("ltp", grounded.get("current_price")),
                "change_pct": live_q.get("change_pct", 0.0),
                "is_live": live_q.get("is_live", False),
                "source": live_q.get("source", "EOD")
            },
            "web_catalysts_count": len(grounded.get("live_web_catalysts", [])),
            "trader_dna_badge": dna_badge
        })
        await asyncio.sleep(0.05)

        # ─────────────────────────────────────────────────────────────────────────
        # ROUTE A: DEBATE_THESIS (The 3-Agent Committee)
        # ─────────────────────────────────────────────────────────────────────────
        if intent == "DEBATE_THESIS":
            async for chunk in self._stream_3_agent_committee(primary_sym, user_prompt, grounded, history=history):
                yield chunk
            return

        # ─────────────────────────────────────────────────────────────────────────
        # ROUTE B: DIRECT_QA, COMPARE, PORTFOLIO_WATCHLIST
        # ─────────────────────────────────────────────────────────────────────────
        stage_label = "conversational"
        status_msg = (
            f"Conducting head-to-head quantitative comparison for {' vs '.join(symbols)}..."
            if intent == "COMPARE"
            else "Reviewing institutional watchlist and portfolio exposure..."
            if intent == "PORTFOLIO_WATCHLIST"
            else f"Quant Copilot analyzing telemetry for {primary_sym}..."
        )

        yield self._sse_event({
            "stage": stage_label,
            "status": status_msg,
            "progress": 30
        })

        reply_content = ""
        live_llm = is_live_llm_configured()
        if live_llm:
            try:
                async for kind, payload in self._run_coro_with_keepalives(
                    self._call_llm_intent(intent, user_prompt, grounded, history)
                ):
                    if kind == "keepalive":
                        yield payload
                    elif kind == "result":
                        reply_content = payload
            except Exception as e:
                logger.warning(f"[COPILOT] Live LLM streaming failed ({e}), falling back to deterministic synthesis.")

        reply_content = sanitize_assistant_output(reply_content)
        if not reply_content:
            if intent == "COMPARE":
                reply_content = self._generate_deterministic_comparison(symbols, grounded)
            elif intent == "PORTFOLIO_WATCHLIST":
                reply_content = self._generate_deterministic_portfolio_watchlist(grounded)
            else:
                reply_content = self._generate_deterministic_qa(user_prompt, grounded)

        # Stream content in readable chunks
        for chunk in self._split_chunks(reply_content, chunk_size=35):
            yield self._sse_event({
                "stage": stage_label,
                "delta": chunk,
                "progress": 75
            })
            await asyncio.sleep(0.015)

        # Record turn in episodic memory
        try:
            self.memory_store.distill_and_record_turn(user_prompt, primary_sym, reply_content)
        except Exception as me:
            logger.debug(f"[COPILOT] Episodic memory turn recording skipped: {me}")

        # Send completion event
        primary_stock = grounded.get("stocks", {}).get(primary_sym, {})
        price = primary_stock.get("current_price", 0.0)
        fc = primary_stock.get("forecast_20d", {})

        telemetry = get_last_call_telemetry()
        model_used = telemetry.get("model_id") or ("groq:gpt-oss-120b" if live_llm else "local:deterministic-quant")
        token_usage = telemetry.get("token_usage") or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

        ml_fc_obj = primary_stock.get("ml_forecast") or {}
        conv_score = ml_fc_obj.get("conviction_score") if ml_fc_obj.get("valid") else None
        yield self._sse_event({
            "stage": "complete",
            "status": "Analysis complete.",
            "progress": 100,
            "conversational_response": reply_content,
            "model_used": model_used,
            "token_usage": token_usage,
            "result": {
                "symbol": primary_sym,
                "verdict": "QUANT_ANALYSIS_COMPLETE",
                "conviction_score": conv_score,
                "entry_price": price if price else None,
                "target_price": fc.get("expected_20d_price"),
                "stop_loss": fc.get("invalidation_floor"),
                "conversational_response": reply_content,
                "ml_forecast": primary_stock.get("ml_forecast"),
                "price_evidence": primary_stock.get("price_evidence"),
                "model_used": model_used,
                "token_usage": token_usage
            }
        })
        yield "data: [DONE]\n\n"
        try:
            from src.storage.cache import enforce_rss_memory_guard
            gc.collect()
            enforce_rss_memory_guard(threshold_mb=365.0)
        except Exception:
            gc.collect()

    # ─────────────────────────────────────────────────────────────────────────────
    # 5. 3-AGENT COMMITTEE STREAM (DEBATE_THESIS)
    # ─────────────────────────────────────────────────────────────────────────────

    async def _stream_3_agent_committee(
        self,
        symbol: str,
        user_prompt: str,
        context: Dict[str, Any],
        history: Optional[List[Dict[str, str]]] = None,
    ) -> AsyncGenerator[str, None]:
        """Executes Bull -> Bear -> Judge committee stream."""
        price = context.get("current_price", 0.0)
        company_name = context.get("company_name", symbol)
        fundamentals = context.get("fundamentals", {})
        technicals = context.get("technicals", {})
        forecast = context.get("forecast_20d", {})

        # STAGE 1: BULL ANALYST
        yield self._sse_event({
            "stage": "bull_analyst",
            "status": f"Bull Analyst: Evaluating order books, 20D momentum, and growth moats for {symbol}...",
            "progress": 30
        })

        bull_content = ""
        roe_fmt = f"{fundamentals.get('roe_pct'):.1f}%" if fundamentals.get('roe_pct') is not None else "N/A (unavailable)"
        opm_fmt = f"{fundamentals.get('opm_pct'):.1f}%" if fundamentals.get('opm_pct') is not None else "N/A (unavailable)"
        ret_fmt = f"{technicals.get('ret_20d_pct'):+.2f}%" if technicals.get('ret_20d_pct') is not None else "N/A (unavailable)"
        target_fmt = f"₹{forecast.get('expected_20d_price'):.2f}" if forecast.get('expected_20d_price') is not None else "N/A (unavailable)"
        pe_fmt = f"{fundamentals.get('ttm_pe'):.1f}x" if fundamentals.get('ttm_pe') is not None else "N/A (unavailable)"
        de_fmt = f"{fundamentals.get('debt_to_equity'):.2f}x" if fundamentals.get('debt_to_equity') is not None else "N/A (unavailable)"
        floor_fmt = f"₹{forecast.get('invalidation_floor'):.2f}" if forecast.get('invalidation_floor') is not None else "N/A (unavailable)"

        if is_live_llm_configured():
            try:
                async for kind, payload in self._run_coro_with_keepalives(
                    self._stream_llm_role(
                        role="Bullish Research & Momentum Analyst",
                        instruction=(
                            f"Present the strongest data-backed bullish thesis for {symbol} ({company_name}) at {f'₹{price:.2f}' if (price is not None and price > 0) else 'Unavailable'}. "
                            f"Cite ROE ({roe_fmt}), OPM ({opm_fmt}), "
                            f"20D momentum ({ret_fmt}), and GARCH 20D target {target_fmt}."
                        ),
                        context=context,
                        history=history,
                    )
                ):
                    if kind == "keepalive":
                        yield payload
                    elif kind == "result":
                        bull_content = payload
            except Exception as e:
                logger.warning(f"Bull Analyst LLM failed: {e}")
                bull_content = self._generate_deterministic_bull(context)
        else:
            bull_content = self._generate_deterministic_bull(context)

        for chunk in self._split_chunks(bull_content):
            yield self._sse_event({"stage": "bull_analyst", "delta": chunk, "progress": 45})
            await asyncio.sleep(0.02)

        # STAGE 2: BEAR ANALYST
        yield self._sse_event({
            "stage": "bear_analyst",
            "status": f"Bear Analyst: Scrutinizing valuation multiple sanity, debt load, and tail risks for {symbol}...",
            "progress": 55
        })

        bear_content = ""
        if is_live_llm_configured():
            try:
                async for kind, payload in self._run_coro_with_keepalives(
                    self._stream_llm_role(
                        role="Bearish Risk Management Analyst",
                        instruction=(
                            f"Stress-test downside tail risks and valuation multiple for {symbol}. "
                            f"Scrutinize P/E ({pe_fmt}), D/E ({de_fmt}), "
                            f"and 80% invalidation floor {floor_fmt}."
                        ),
                        context=context,
                        counter_argument=bull_content
                    )
                ):
                    if kind == "keepalive":
                        yield payload
                    elif kind == "result":
                        bear_content = payload
            except Exception as e:
                logger.warning(f"Bear Analyst LLM failed: {e}")
                bear_content = self._generate_deterministic_bear(context)
        else:
            bear_content = self._generate_deterministic_bear(context)

        for chunk in self._split_chunks(bear_content):
            yield self._sse_event({"stage": "bear_analyst", "delta": chunk, "progress": 75})
            await asyncio.sleep(0.02)

        # STAGE 3: PORTFOLIO MANAGER JUDGE
        yield self._sse_event({
            "stage": "judge_synthesis",
            "status": f"PM Judge: Synthesizing institutional verdict and risk/reward parameters for {symbol}...",
            "progress": 85
        })

        judge_content = ""
        verdict_meta: Dict[str, Any] = {}
        if is_live_llm_configured():
            try:
                async for kind, payload in self._run_coro_with_keepalives(
                    self._stream_llm_judge(context, bull_content, bear_content)
                ):
                    if kind == "keepalive":
                        yield payload
                    elif kind == "result":
                        judge_content, verdict_meta = payload
            except Exception as e:
                logger.warning(f"Judge LLM failed: {e}")
                judge_content, verdict_meta = self._generate_deterministic_judge(context)
        else:
            judge_content, verdict_meta = self._generate_deterministic_judge(context)

        for chunk in self._split_chunks(judge_content):
            yield self._sse_event({"stage": "judge_synthesis", "delta": chunk, "progress": 95})
            await asyncio.sleep(0.02)

        telemetry = get_last_call_telemetry()
        model_used = telemetry.get("model_id") or ("groq:gpt-oss-120b" if is_live_llm_configured() else "local:deterministic-quant")
        token_usage = telemetry.get("token_usage") or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

        # Record turn in episodic memory
        try:
            self.memory_store.distill_and_record_turn(user_prompt, symbol, judge_content)
        except Exception as me:
            logger.debug(f"[COPILOT] Episodic memory turn recording skipped: {me}")

        stream_vetoes = list(
            verdict_meta.get("hard_veto_reasons")
            or verdict_meta.get("hard_vetoes")
            or []
        )
        stream_coaching = (
            verdict_meta.get("trader_dna_eval")
            or verdict_meta.get("coaching")
            or {}
        )
        # COMPLETE
        yield self._sse_event({
            "stage": "complete",
            "status": "Deliberation concluded successfully.",
            "progress": 100,
            "model_used": model_used,
            "token_usage": token_usage,
            "result": {
                "symbol": symbol,
                "verdict": verdict_meta.get("verdict", "TACTICAL_SWING_LONG"),
                "conviction_score": verdict_meta.get("conviction_score", 76),
                "entry_price": price,
                "target_price": verdict_meta.get("target_price") if verdict_meta.get("target_price") is not None else forecast.get("upper_80"),
                "stop_loss": verdict_meta.get("stop_loss") if verdict_meta.get("stop_loss") is not None else forecast.get("lower_80"),
                "can_trade": bool(verdict_meta.get("can_trade", True)) and (len(stream_vetoes) == 0),
                "hard_veto_reasons": stream_vetoes,
                "hard_vetoes": stream_vetoes,
                "position_sizing": verdict_meta.get("position_sizing", {}),
                "trader_dna_eval": stream_coaching,
                "coaching": stream_coaching,
                "regime_analogs": verdict_meta.get("regime_analogs"),
                "conformal_cones": verdict_meta.get("conformal_cones"),
                "bull_thesis": bull_content,
                "bear_thesis": bear_content,
                "judge_memo": judge_content,
                "ml_forecast": context.get("ml_forecast"),
                "model_used": model_used,
                "token_usage": token_usage
            }
        })
        yield "data: [DONE]\n\n"
        try:
            from src.storage.cache import enforce_rss_memory_guard
            gc.collect()
            enforce_rss_memory_guard(threshold_mb=365.0)
        except Exception:
            gc.collect()

    # ─────────────────────────────────────────────────────────────────────────────
    # 6. DETERMINISTIC SYNTHESIS ENGINES
    # ─────────────────────────────────────────────────────────────────────────────

    def _generate_deterministic_qa(self, prompt: str, context: Dict[str, Any]) -> str:
        """Generates a question-aware, concise, and data-grounded quantitative answer."""
        p_lower = (prompt or "").lower().strip()
        primary_sym = context.get("primary_symbol", "NIFTY 50")
        stock = context.get("stocks", {}).get(primary_sym, {})

        # 0. Check Offline Student Distillation Corpus First
        try:
            distiller = CopilotKnowledgeDistiller(self.db)
            distilled_resp = distiller.retrieve_and_hydrate(prompt, "DIRECT_QA", primary_sym, stock)
            if distilled_resp:
                set_last_call_telemetry("local:distilled-v1", {
                    "prompt_tokens": len(prompt) // 4,
                    "completion_tokens": len(distilled_resp) // 4,
                    "total_tokens": (len(prompt) + len(distilled_resp)) // 4
                })
                return distilled_resp
        except Exception as de:
            logger.debug(f"[COPILOT] Student distillation check skipped: {de}")

        set_last_call_telemetry("local:deterministic-quant", {
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0
        })
        price = stock.get("current_price")
        has_price = price is not None and price > 0
        price_str = f"₹{price:.2f}" if has_price else "Unavailable"
        as_of = stock.get("as_of_date") or "Unknown"
        comp = stock.get("company_name", primary_sym)
        tech = stock.get("technicals", {})
        fund = stock.get("fundamentals", {})
        ml = stock.get("ml_forecast", {})
        fc = stock.get("forecast_20d", {})
        catalysts = stock.get("catalysts", [])
        drawdowns = stock.get("historical_drawdowns", {})

        # 1. GREETING INTENT
        if p_lower in ("hi", "hello", "hey", "hola", "greetings") or p_lower.startswith(("hi ", "hello ", "hey ")):
            drift_lbl = "Bullish" if tech.get("ret_20d_pct", 0) > 0 else "Consolidating"
            roe_val = fund.get("roe_pct")
            roe_txt = f"{roe_val:.1f}%" if roe_val is not None else "Unavailable (awaiting verified financial statement)"
            return (
                f"Hello! I am your institutional Quant Copilot. I have live telemetry loaded for **{primary_sym}** ({comp}) "
                f"currently trading at **{price_str}** (as of {as_of}).\n\n"
                f"Our systematic models project a **{drift_lbl}** momentum bias with an ROE of **{roe_txt}**. "
                f"You can ask me about its historical drawdowns, 52-week swing levels, GARCH volatility cones, "
                f"or click *'Bull vs Bear Debate'* for a full multi-agent committee deliberation."
            )

        # 2. DIP / DRAWDOWN / CRASH / PULLBACK / LOW INTENT
        dip_words = ["dip", "drawdown", "crash", "drop", "fell", "fall", "lowest", "trough", "bottom", "pullback"]
        if any(w in p_lower for w in dip_words):
            last_dip = drawdowns.get("last_major_dip")
            h52 = drawdowns.get("high_52w", {})
            l52 = drawdowns.get("low_52w", {})
            pb60 = drawdowns.get("peak_60d", {})
            worst_drops = drawdowns.get("worst_single_day_drops", [])
            
            dip_details = ""
            if last_dip:
                dip_details = (
                    f"### Last Major Peak-to-Trough Drawdown (>= 8%)\n"
                    f"• **Peak:** **₹{last_dip.get('peak_price', 0):.2f}** on **{last_dip.get('peak_date', 'N/A')}**\n"
                    f"• **Trough:** **₹{last_dip.get('trough_price', 0):.2f}** on **{last_dip.get('trough_date', 'N/A')}**\n"
                    f"• **Peak-to-Trough Decline:** **{last_dip.get('drop_pct', 0):.2f}%** over {last_dip.get('days_to_trough', 0)} sessions\n"
                    f"• **Current Status:** {last_dip.get('status', 'Consolidating')}\n\n"
                )
            
            worst_lines = "\n".join([f"• **{w.get('date')}:** **{w.get('return_pct'):+.2f}%** (Close: ₹{w.get('close', 0):.2f})" for w in worst_drops[:3]])
            
            return (
                f"## Historical Drawdown & Dip Analysis for {primary_sym}\n\n"
                f"{dip_details}"
                f"### 52-Week & Swing Range\n"
                f"• **52-Week High:** **₹{h52.get('price', 0):.2f}** on {h52.get('date', 'N/A')} (`{h52.get('distance_pct', 0):+.2f}%` from current price)\n"
                f"• **52-Week Low:** **₹{l52.get('price', 0):.2f}** on {l52.get('date', 'N/A')} (`{l52.get('distance_pct', 0):+.2f}%` from current price)\n"
                f"• **Recent 60-Day Pullback:** **{pb60.get('pullback_pct', 0):+.2f}%** from peak of **₹{pb60.get('price', 0):.2f}** ({pb60.get('date', 'N/A')})\n\n"
                f"### Top 3 Worst Single-Day Drops (Past ~3 Years)\n"
                f"{worst_lines}"
            )

        # 3. FUNDAMENTALS / ROE / VALUATION / PE INTENT
        fund_words = ["roe", "opm", "margin", "valuation", "pe", "debt", "fundamental", "earnings", "ratio"]
        if any(w in p_lower for w in fund_words):
            roe_val = fund.get("roe_pct")
            roe_str = f"{roe_val:.1f}%" if roe_val is not None else "—"
            opm_val = fund.get("opm_pct")
            opm_str = f"{opm_val:.1f}%" if opm_val is not None else "—"
            pe_val = fund.get("ttm_pe")
            pe_str = f"{pe_val:.1f}x" if pe_val is not None else "—"
            de_val = fund.get("debt_to_equity")
            de_str = f"{de_val:.2f}x" if de_val is not None else "0.00x"
            
            return (
                f"## Fundamental & Valuation Audit: {primary_sym} ({comp})\n\n"
                f"• **Return on Equity (ROE):** **{roe_str}**\n"
                f"• **Operating Margin (OPM TTM):** **{opm_str}**\n"
                f"• **TTM P/E Multiple:** **{pe_str}**\n"
                f"• **Debt to Equity:** **{de_str}** (clean balance sheet profile)\n"
                f"• **Sector:** {stock.get('sector', 'NSE Equities')}\n\n"
                f"Live settled price is **{price_str}** as of {as_of}."
            )

        # 4. TRADER DNA / HOLDING / BUY / SIZING / COACHING INTENT
        trader_dna = context.get("trader_dna", {})
        open_holdings = trader_dna.get("open_holdings", [])
        holding_match = next((h for h in open_holdings if h.get("symbol") == primary_sym), None)
        trade_keywords = ["buy", "purchase", "invest", "holding", "holdings", "cooldown", "breakeven", "dna", "coach", "should i", "allocation", "size", "drag", "friction"]

        if holding_match or any(k in p_lower for k in trade_keywords):
            if not has_price:
                return (
                    f"## Trader DNA Behavioral & Execution Analysis for {primary_sym}\n\n"
                    f"• **Live Market Price:** Unavailable (no verified price in database)\n"
                    f"• **Coaching Guard:** `VETOED_NO_PRICE`\n"
                    f"• **Coaching Advice:** Position sizing and fee-drag calculations are withheld until a verified market price is available."
                )
            target_20 = fc.get("expected_20d_price")
            stop_floor = fc.get("invalidation_floor")
            if target_20 is None or stop_floor is None:
                return (
                    f"## Trader DNA Behavioral & Execution Analysis for {primary_sym}\n\n"
                    f"• **Live Market Price:** {price_str}\n"
                    f"• **Coaching Guard:** `VETOED_UNAVAILABLE_BOUNDS`\n"
                    f"• **Coaching Advice:** Target and stop-loss forecast bounds are unavailable; fee-drag and sizing calculations are withheld rather than fabricated."
                )
            eval_res = self.trader_dna.evaluate_proposed_trade(primary_sym, price, target_20, stop_floor)

            hold_sec = ""
            if holding_match:
                hold_sec = (
                    f"### Open Position Status: {primary_sym}\n"
                    f"• **Current Holding:** **{holding_match.get('quantity')} shares** @ avg ₹{holding_match.get('avg_buy_price', 0):.2f}\n"
                    f"• **Current Value:** **₹{holding_match.get('current_value', 0):.2f}** (Unrealized P&L: **₹{holding_match.get('unrealized_pnl', 0):+.2f}**)\n\n"
                )

            return (
                f"## Trader DNA Behavioral & Execution Analysis for {primary_sym}\n\n"
                f"{hold_sec}"
                f"• **Live Market Price:** **₹{price:.2f}**\n"
                f"• **Coaching Guard:** `{eval_res.get('coaching_status')}`\n"
                f"• **Coaching Advice:** {eval_res.get('advice')}\n"
                f"• **Recommended Allocation:** Up to **₹{eval_res.get('max_capital_allowed', 0):,.2f}** ({eval_res.get('recommended_shares', 0)} shares)\n"
                f"• **Fee Drag Breakeven:** **₹{eval_res.get('breakeven_price', price):.2f}** (`+{eval_res.get('fee_drag_pct', 0):.2f}%` gross required to cover ₹23.60 DP fee + taxes)\n"
                f"• **Expected 20D Target:** **₹{target_20:.2f}** (Net Upside after friction: `{eval_res.get('net_upside_pct', 0):+.2f}%`)\n"
                f"• **Stop Loss:** **₹{stop_floor:.2f}** (Net Risk after friction: `{eval_res.get('net_risk_pct', 0):.2f}%`)"
            )

        # 5. DEFAULT: TECHNICALS & ML SYSTEMATIC DRIFT
        mom_20d = tech.get("ret_20d_pct")
        mom_20d_str = f"{mom_20d:+.2f}%" if mom_20d is not None else "N/A"
        sma200 = tech.get("sma_200")
        sma200_str = f"₹{sma200:.2f}" if sma200 else "N/A"
        above_200 = ("above" if tech.get("price_above_sma200") else "below") if sma200 else "uncalibrated relative to"
        roe = fund.get("roe_pct")
        roe_str = f"{roe:.1f}%" if roe is not None else "N/A"
        pe = fund.get("ttm_pe")
        pe_str = f"{pe:.1f}x" if pe is not None else "N/A"
        de_val = fund.get("debt_to_equity")
        de_str = f"{de_val:.2f}x" if de_val is not None else "N/A"

        ml_valid = bool(ml.get("valid"))
        fc_20 = (ml.get("forecasts") or {}).get("20D") or {}
        if ml_valid and fc_20.get("expected_return_pct") is not None:
            ml_bps = fc_20.get("expected_excess_bps")
            ml_ret = fc_20.get("expected_return_pct")
            bps_str = f" (`{ml_bps:+.1f} bps` excess vs benchmark)" if ml_bps is not None else ""
            ml_section = (
                f"• **20-Day Forecast Drift:** **{ml_ret:+.2f}%**{bps_str}\n"
                f"• **Algorithm Conviction:** `{ml.get('conviction_tier') or 'UNSPECIFIED'}`"
                + (f" ({ml.get('conviction_score')}/100 machine weight)" if ml.get("conviction_score") is not None else "")
                + "\n"
            )
        else:
            ml_section = "• **20-Day ML Forecast:** Unavailable (no promoted ML forecast for this symbol)\n"

        target_20 = fc.get("expected_20d_price")
        stop_floor = fc.get("invalidation_floor")
        target_20_str = f"₹{target_20:.2f}" if target_20 is not None else "Unavailable"
        stop_floor_str = f"₹{stop_floor:.2f}" if stop_floor is not None else "Unavailable"

        cat_str = ""
        if catalysts:
            cat_str = f" Recent price catalyst: *\"{catalysts[0].get('causal_headline', '')}\"*."

        return (
            f"**{primary_sym} ({stock.get('company_name', primary_sym)})** is trading at **{price_str}**, positioned **{above_200}** its 200-day SMA ({sma200_str}) with **{mom_20d_str}** 20-day price momentum.{cat_str}\n\n"
            f"### Multi-Horizon Systematic Alpha\n"
            f"{ml_section}"
            f"• **GARCH Probability Bounds:** Expected Target: **{target_20_str}** | Invalidation Floor: **{stop_floor_str}**\n\n"
            f"### Fundamental Profile\n"
            f"• **Return on Equity (ROE):** {roe_str} | **TTM P/E Multiple:** {pe_str} | **Debt/Equity (leverage ratio, not total liabilities):** {de_str}"
        )

    def _generate_deterministic_comparison(self, symbols: List[str], context: Dict[str, Any]) -> str:
        """Generates a structured head-to-head comparison table and analytical verdict."""
        if len(symbols) < 2:
            return self._generate_deterministic_qa("Compare", context)

        stocks = context.get("stocks", {})
        s1, s2 = symbols[0], symbols[1]
        d1 = stocks.get(s1, {})
        d2 = stocks.get(s2, {})

        p1, p2 = d1.get("current_price"), d2.get("current_price")
        p1_str = f"₹{p1:.2f}" if (p1 is not None and p1 > 0) else "Unavailable"
        p2_str = f"₹{p2:.2f}" if (p2 is not None and p2 > 0) else "Unavailable"
        t1, t2 = d1.get("technicals", {}), d2.get("technicals", {})
        f1, f2 = d1.get("fundamentals", {}), d2.get("fundamentals", {})
        ml1, ml2 = d1.get("ml_forecast", {}), d2.get("ml_forecast", {})

        fc1_20 = ml1.get("forecasts", {}).get("20D", {})
        fc2_20 = ml2.get("forecasts", {}).get("20D", {})
        bps1 = fc1_20.get("expected_excess_bps", 0.0)
        bps2 = fc2_20.get("expected_excess_bps", 0.0)

        # Winner verdict
        winner = s1 if bps1 >= bps2 else s2
        spread = abs(bps1 - bps2)

        return (
            f"## Head-to-Head Quantitative Comparison: {s1} vs {s2}\n\n"
            f"| Metric | **{s1}** | **{s2}** | Advantage |\n"
            f"| :--- | :--- | :--- | :--- |\n"
            f"| **Current Price** | {p1_str} | {p2_str} | — |\n"
            f"| **20D Momentum** | {t1.get('ret_20d_pct', 0.0):+.2f}% | {t2.get('ret_20d_pct', 0.0):+.2f}% | **{s1 if t1.get('ret_20d_pct', 0) > t2.get('ret_20d_pct', 0) else s2}** |\n"
            f"| **20D ML Alpha** | `{bps1:+.1f} bps` | `{bps2:+.1f} bps` | **{s1 if bps1 > bps2 else s2}** |\n"
            f"| **Conviction Tier** | `{ml1.get('conviction_tier', 'MODERATE')}` | `{ml2.get('conviction_tier', 'MODERATE')}` | — |\n"
            f"| **ROE** | {f1.get('roe_pct', '—')}% | {f2.get('roe_pct', '—')}% | **{s1 if (f1.get('roe_pct') or 0) > (f2.get('roe_pct') or 0) else s2}** |\n"
            f"| **P/E Multiple** | {f1.get('ttm_pe', '—')}x | {f2.get('ttm_pe', '—')}x | **{s1 if (f1.get('ttm_pe') or 999) < (f2.get('ttm_pe') or 999) else s2}** |\n\n"
            f"### Quantitative Verdict\n"
            f"**Preferred Asset:** **`{winner}`** exhibits stronger forward alpha drift with a `{spread:.1f} bps` expected excess return spread over the next 20 trading sessions."
        )

    def _generate_deterministic_portfolio_watchlist(self, context: Dict[str, Any]) -> str:
        """Analyzes active watchlist items and screener leaders."""
        watchlists = context.get("user_watchlists", [])
        screener = context.get("screener_leaders", [])

        wl_lines = []
        if watchlists:
            for w in watchlists[:5]:
                sym = w["symbol"]
                tgt = w.get("target_price")
                stop = w.get("stop_loss")
                tgt_s = f"Target: ₹{tgt:.2f}" if tgt else "Target: Open"
                stop_s = f"SL: ₹{stop:.2f}" if stop else "SL: Dynamic"
                wl_lines.append(f"• **{sym}** ({tgt_s} | {stop_s})")
        else:
            wl_lines.append("• *No symbols currently saved in watchlist.*")

        scr_lines = []
        if screener:
            for s in screener[:5]:
                sym = s.get("symbol", "")
                price = s.get("close")
                score = s.get("composite_score") or 0.0
                p_disp = f"₹{price:.2f}" if (price is not None and price > 0) else "Unavailable"
                scr_lines.append(f"• **{sym}**: {p_disp} · Factor Score: **{score:.1f}**")

        return (
            f"## Institutional Watchlist & Alpha Screener Overview\n\n"
            f"### Active Watchlist Trackers\n"
            + "\n".join(wl_lines) + "\n\n"
            f"### Top Factor Screener Opportunities\n"
            + "\n".join(scr_lines) + "\n\n"
            f"Use `/forecast <SYMBOL>` to inspect multi-horizon model weights for any ticker."
        )

    # ─────────────────────────────────────────────────────────────────────────────
    # 7. LLM INTEGRATION HELPERS
    # ─────────────────────────────────────────────────────────────────────────────

    async def _call_llm_intent(
        self,
        intent: str,
        user_prompt: str,
        context: Dict[str, Any],
        history: Optional[List[Dict[str, str]]] = None
    ) -> str:
        """Executes live LLM completion (Groq or Gemini) conditioned on multi-turn history."""
        sys_msg = (
            "You are the Principal Quantitative Analyst for Market Intelligence Lab, an institutional terminal. "
            "You answer user inquiries with sharp, conversational, data-grounded insights citing exact telemetry from the context.\n\n"
            "STRICT FORMATTING & REASONING RULES:\n"
            "1. ANTI-LATEX MANDATE: Absolutely NEVER use LaTeX math delimiters (no \\[ \\], no \\( \\), no \\frac, no \\text, no \\mathbf, no $$). Write all math in plain Indian notation (e.g. ₹1,332.30 ÷ 1.212 = ₹1,099.26 or (₹1,500 - ₹1,400) / ₹1,400 = +7.14%).\n"
            "2. DIRECT ANSWER FIRST: Always lead with a 1-2 sentence direct answer in bold, followed by a compact Markdown table or 3-4 bullet points. Never use snake_case variable names in prose (write 'Return (20-Day)' instead of 'ret_20d_pct', 'Price-to-Earnings' instead of 'pe_ratio').\n"
            "3. GREETINGS: For greetings ('hi', 'hello', 'hey'), provide a natural 2-sentence conversational greeting welcoming the user, stating the live price and fundamental standing (e.g. ROE) of the primary symbol, and inviting them to explore dips, volatility cones, or multi-agent debate.\n"
            "4. DIPS & DRAWDOWNS: For dips, pullbacks, or market crashes, directly cite the exact dates and percentage drop of the last major peak-to-trough decline (from historical_drawdowns), 52-week high/low distances, and worst 3 single-day drops.\n"
            "5. LOOKBACK PERFORMANCE: For 5D/20D/60D performance, cite exact lookback prices and dates (e.g. ₹1,744.50 on 2026-11-18 vs ₹1,680.00 on 2026-10-21, +3.84%).\n"
            "6. FUNDAMENTALS & PEERS: For fundamentals and valuation, cite exact ROE, OPM, TTM P/E, and Debt/Equity. For comparisons, compare tickers side-by-side in a compact table. IMPORTANT: Debt-to-Equity is a leverage ratio (debt divided by equity), NOT total liabilities. If total liabilities, annual corporate tax expense, or balance-sheet line items are absent from telemetry, state explicitly that they are unavailable and do NOT substitute D/E or invent estimates.\n"
            "7. NO CANNED TEMPLATES: Never use a rigid 3-block (Bull/Bear/Judge) template unless the user specifically asks for a Bull vs Bear thesis debate.\n"
            "8. EVIDENCE & SCOPE GROUNDING: For database-wide symbol counts, ALWAYS use `global_coverage` (`active_universe_count`, `same_session_verified_count`, `latest_available_count`, `latest_verified_date`), never the length of `stocks` (which only holds the selected symbol(s)). Always cite source and date for every price (`price_evidence.settled_eod_close` on `settled_eod_date` vs `live_quote_price` from `live_quote_source`), and state both if they differ. Distinguish official scheduled event dates from estimates or unknown.\n"
            "9. NO SCRATCHPAD & NO FABRICATED NUMBERS: Output ONLY the final user-facing answer (never planning notes or drafts). Never invent targets, stop losses, tax amounts, brokerage/DP fees, position limits, or cooldown/coaching states that are not explicitly present in the telemetry context.\n"
            "Cite exact numbers. Use clean Markdown."
        )

        dna_prompt = context.get("trader_dna_prompt", "")
        mem_prompt = context.get("memory_prompt", "")
        if dna_prompt:
            sys_msg += f"\n\n{dna_prompt}"
        if mem_prompt:
            sys_msg += f"\n\n{mem_prompt}"

        messages = [{"role": "system", "content": sys_msg}]

        # Inject up to 6 past conversation turns
        if history:
            for turn in history[-6:]:
                role = turn.get("role", "user")
                content = turn.get("content", "")
                if role in ("user", "assistant") and content:
                    messages.append({"role": role, "content": content})

        # Append current user prompt + grounded data
        ctx_summary = {
            "symbols": context.get("symbols"),
            "primary_symbol": context.get("primary_symbol"),
            "global_coverage": context.get("global_coverage"),
            "stocks": {
                sym: {
                    "price": d.get("current_price"),
                    "latest_close": d.get("latest_close"),
                    "latest_date": d.get("latest_date"),
                    "close_5d_ago": d.get("close_5d_ago"),
                    "date_5d_ago": d.get("date_5d_ago"),
                    "ret_5d_pct": d.get("ret_5d_pct"),
                    "close_20d_ago": d.get("close_20d_ago"),
                    "date_20d_ago": d.get("date_20d_ago"),
                    "ret_20d_pct": d.get("ret_20d_pct"),
                    "close_60d_ago": d.get("close_60d_ago"),
                    "date_60d_ago": d.get("date_60d_ago"),
                    "ret_60d_pct": d.get("ret_60d_pct"),
                    "technicals": d.get("technicals"),
                    "fundamentals": d.get("fundamentals"),
                    "historical_drawdowns": d.get("historical_drawdowns"),
                    "ml_forecast": d.get("ml_forecast"),
                    "garch": d.get("forecast_20d"),
                    "catalysts": d.get("catalysts"),
                    "live_quote": d.get("live_quote"),
                    "price_evidence": d.get("price_evidence"),
                    "live_web_catalysts": d.get("live_web_catalysts"),
                }
                for sym, d in context.get("stocks", {}).items()
            },
            "macro": context.get("macro_environment")
        }

        user_content = (
            f"Telemetry Context:\n{json.dumps(ctx_summary, separators=(',', ':'), default=str)}\n\n"
            f"User Inquiry:\n{user_prompt}"
        )
        messages.append({"role": "user", "content": user_content})

        reply = await call_llm_completion(messages, max_tokens=750, temperature=0.2)
        clean_reply = sanitize_assistant_output(reply)

        # Distillation Pipeline: Store high-quality teacher trace
        if clean_reply and len(clean_reply) > 60:
            try:
                telemetry = get_last_call_telemetry()
                teacher_model = telemetry.get("model_id", "teacher-llm")
                primary_sym = context.get("primary_symbol", "NIFTY 50")
                primary_stock = context.get("stocks", {}).get(primary_sym, {})
                sector = primary_stock.get("sector", "Equity")
                store_teacher_trace(
                    db_manager=self.db,
                    intent=intent,
                    symbol=primary_sym,
                    sector=sector,
                    user_prompt=user_prompt,
                    teacher_model=teacher_model,
                    teacher_response=clean_reply,
                    telemetry_features=primary_stock
                )
            except Exception as te:
                logger.debug(f"[COPILOT] Distillation teacher trace storage skipped: {te}")

        return clean_reply

    async def _run_coro_with_keepalives(self, coro, interval: float = 1.5) -> AsyncGenerator[Tuple[str, Any], None]:
        """
        Executes an async coroutine while periodically yielding keepalive SSE pings
        to prevent HTTP/2 connection drops and proxy buffer timeouts.
        Yields ('keepalive', ': keepalive\n\n') while waiting, then ('result', res).
        """
        task = asyncio.create_task(coro)
        while not task.done():
            try:
                res = await asyncio.wait_for(asyncio.shield(task), timeout=interval)
                yield ("result", res)
                return
            except asyncio.TimeoutError:
                yield ("keepalive", ": keepalive\n\n")
        res = await task
        yield ("result", res)

    def _sse_event(self, data: Dict[str, Any]) -> str:
        from src.api.utils import sanitize_for_json
        return f"data: {json.dumps(sanitize_for_json(data))}\n\n"

    def _split_chunks(self, text: str, chunk_size: int = 40):
        for i in range(0, len(text), chunk_size):
            yield text[i:i + chunk_size]

    def _compact_deliberation_context(self, context: Dict[str, Any]) -> Dict[str, Any]:
        """
        Builds a compact scalar-focused JSON payload for Bull/Bear/Judge prompts
        so requests stay well within Groq's 8,000 TPM free-tier limit instead of
        dumping raw 16k-token history/news arrays with indentation.
        """
        raw_draw = context.get("historical_drawdowns") or {}
        draw_summary = {
            k: raw_draw.get(k)
            for k in ("high_52w", "low_52w", "pct_from_52w_high", "last_major_dip", "worst_3_days")
            if raw_draw.get(k) is not None
        }
        catalysts = [
            {
                "headline": str(c.get("causal_headline") or "")[:120],
                "at": str(c.get("triggered_at") or "")[:10],
            }
            for c in (context.get("catalysts") or [])[:3]
            if isinstance(c, dict)
        ]
        news = [
            {
                "title": str(n.get("title") or "")[:120],
                "source": n.get("source"),
                "at": str(n.get("published_at") or "")[:10],
            }
            for n in (context.get("news") or [])[:3]
            if isinstance(n, dict)
        ]
        ml_raw = context.get("ml_forecast") or {}
        ml_summary = {
            "valid": ml_raw.get("valid"),
            "status": ml_raw.get("status"),
            "conviction_score": ml_raw.get("conviction_score"),
            "reason": str(ml_raw.get("reason") or "")[:120] if ml_raw.get("reason") else None,
        }
        return {
            "symbol": context.get("symbol"),
            "company_name": context.get("company_name"),
            "sector": context.get("sector"),
            "as_of_date": context.get("as_of_date"),
            "current_price": context.get("current_price"),
            "price_evidence": context.get("price_evidence"),
            "technicals": context.get("technicals"),
            "fundamentals": context.get("fundamentals"),
            "forecast_20d": context.get("forecast_20d"),
            "ml_forecast": ml_summary,
            "drawdowns": draw_summary,
            "catalysts": catalysts,
            "news": news,
            "macro": context.get("macro_environment"),
            "global_coverage": context.get("global_coverage"),
        }

    async def _stream_llm_role(
        self, role: str, instruction: str, context: Dict[str, Any], counter_argument: Optional[str] = None, history: Optional[List[Dict[str, str]]] = None
    ) -> str:
        t0 = time.monotonic()
        compact_ctx = self._compact_deliberation_context(context)
        ctx_json = json.dumps(compact_ctx, separators=(",", ":"), default=str)
        trimmed_counter = (counter_argument or "")[:1800]
        messages = [
            {
                "role": "system",
                "content": (
                    f"You are a specialized institutional quant agent: {role}. "
                    "Output ONLY the final user-facing thesis (no planning notes or scratchpad). "
                    "Be concise, analytical, cite specific data points with source and date, and never invent missing metrics, targets, stop losses, taxes, or fees. "
                    "Debt-to-Equity is a leverage ratio, NOT total liabilities."
                ),
            },
        ]
        if history:
            for turn in history[-4:]:
                r = turn.get("role", "user")
                c = turn.get("content", "")
                if r in ("user", "assistant") and c:
                    messages.append({"role": r, "content": str(c)[:800]})
        messages.append(
            {"role": "user", "content": f"Context:\n{ctx_json}\n\n{f'Prior Bull Thesis:\n{trimmed_counter}' if trimmed_counter else ''}\n\nTask:\n{instruction}"}
        )
        reply = await asyncio.wait_for(
            call_llm_completion(messages, max_tokens=650, temperature=0.3),
            timeout=LLM_STAGE_TIMEOUT_SEC,
        )
        clean = sanitize_assistant_output(reply)
        tel = get_last_call_telemetry()
        logger.info(
            f"[COPILOT-STAGE] role='{role}' latency_ms={round((time.monotonic() - t0) * 1000.0, 1)} "
            f"ctx_chars={len(ctx_json)} model={tel.get('model_id')} tokens={tel.get('total_tokens', 0)} "
            f"output_ok={bool(clean)}"
        )
        return clean

    async def _stream_llm_judge(
        self, context: Dict[str, Any], bull_arg: str, bear_arg: str
    ) -> Tuple[str, Dict[str, Any]]:
        t0 = time.monotonic()
        compact_ctx = self._compact_deliberation_context(context)
        ctx_json = json.dumps(compact_ctx, separators=(",", ":"), default=str)
        messages = [
            {
                "role": "system",
                "content": (
                    "You are the Senior Portfolio Manager Judge at a multi-strategy quantitative fund. "
                    "Output ONLY the final decision memo (no planning notes or scratchpad). "
                    "Review the Bull and Bear analyst arguments alongside the empirical econometric forecast. "
                    "Synthesize a final trade verdict (STRONG_BUY | TACTICAL_SWING_LONG | HOLD | AVOID | INSUFFICIENT_EVIDENCE), "
                    "and a structured decision memo in professional Markdown. Do NOT invent missing targets, stop losses, taxes, fees, or liabilities. "
                    "Debt-to-Equity is a leverage ratio, NOT total liabilities."
                )
            },
            {
                "role": "user",
                "content": (
                    f"Quantitative Context:\n{ctx_json}\n\n"
                    f"Bull Analyst Thesis:\n{(bull_arg or '')[:1800]}\n\n"
                    f"Bear Analyst Thesis:\n{(bear_arg or '')[:1800]}\n\n"
                    f"Deliver the Final Portfolio Manager Decision Memo."
                )
            }
        ]
        raw_content = await asyncio.wait_for(
            call_llm_completion(messages, max_tokens=750, temperature=0.3),
            timeout=LLM_STAGE_TIMEOUT_SEC,
        ) or ""
        content = sanitize_assistant_output(raw_content)
        tel = get_last_call_telemetry()
        logger.info(
            f"[COPILOT-STAGE] role='Judge' latency_ms={round((time.monotonic() - t0) * 1000.0, 1)} "
            f"ctx_chars={len(ctx_json)} model={tel.get('model_id')} tokens={tel.get('total_tokens', 0)} "
            f"output_ok={bool(content)}"
        )
        if not content:
            return self._generate_deterministic_judge(context)

        sym = context.get("symbol", "")
        price = context.get("current_price")
        forecast = context.get("forecast_20d") or {}

        # Never fabricate +8%/-6% target or stop-loss defaults when forecast bounds are absent.
        target = forecast.get("upper_80") if forecast.get("upper_80") is not None else forecast.get("expected_20d_price")
        stop = forecast.get("lower_80") if forecast.get("lower_80") is not None else forecast.get("invalidation_floor")

        upper_c = content.upper()
        if "STRONG_BUY" in upper_c:
            verdict = "STRONG_BUY"
            conviction = 84
        elif "TACTICAL_SWING_LONG" in upper_c or "SWING" in upper_c:
            verdict = "TACTICAL_SWING_LONG"
            conviction = 74
        elif "HOLD" in upper_c:
            verdict = "HOLD"
            conviction = 55
        elif "AVOID" in upper_c or "ABSTAIN" in upper_c or "NO_TRADE" in upper_c:
            verdict = "ABSTAIN"
            conviction = 35
        else:
            verdict = "INSUFFICIENT_EVIDENCE"
            conviction = 45

        # Hard Veto Safety Evaluation Override:
        # Enforce that LLM narrative CANNOT override deterministic friction, cooldown, or PIT data gates!
        hard_vetoes: List[str] = []
        f = context.get("fundamentals", {})
        if f.get("data_status") == "SECTOR_ESTIMATE" or f.get("data_tier") == "STALE":
            hard_vetoes.append("STALE_OR_FABRICATED_FUNDAMENTALS: Lacks verified point-in-time financial statements.")

        sizer_res = None
        eval_res = {}
        try:
            profile = self.trader_dna.get_live_execution_profile()
            open_holdings = profile.get("open_positions", [])
            avail_cap = float(profile.get("total_capital") or 5000.0)
            if avail_cap <= 0:
                avail_cap = 5000.0

            ml_fc = context.get("ml_forecast") or {}
            try:
                live_meta_prob = float(ml_fc.get("prob_outperform") or ml_fc.get("calibrated_meta_prob") or 0.55)
            except (TypeError, ValueError):
                live_meta_prob = 0.55
            live_meta_prob = max(0.05, min(0.95, live_meta_prob))

            if price is not None and price > 0 and target is not None and stop is not None:
                sizer_res = self.position_sizer.solve_position_size(
                    capital=avail_cap,
                    entry_price=price,
                    stop_loss=stop,
                    target_price=target,
                    meta_prob=live_meta_prob,
                    candidate_symbol=sym,
                    open_positions=open_holdings,
                    custom_size_multiplier=profile.get("size_multiplier", 1.0)
                )
                if not sizer_res.can_trade:
                    hard_vetoes.extend(sizer_res.veto_reasons)

                eval_res = self.trader_dna.evaluate_proposed_trade(
                    symbol=sym, entry_price=price, target_price=target, stop_price=stop,
                    budget=sizer_res.allocated_capital if sizer_res.can_trade else min(1500.0, avail_cap),
                    holding_horizon_days=20
                )
                if eval_res.get("coaching_status") == "COOLDOWN_ACTIVE":
                    hard_vetoes.append(f"COOLDOWN_ACTIVE: {eval_res.get('advice')}")
                elif not eval_res.get("can_trade") and eval_res.get("violations"):
                    hard_vetoes.extend(eval_res.get("violations"))
            else:
                hard_vetoes.append("UNAVAILABLE_FORECAST_BOUNDS: Target/stop-loss forecast bounds are unavailable; sizing skipped.")
        except Exception as gate_err:
            logger.debug(f"[LLM_JUDGE] Hard veto evaluation non-fatal error: {gate_err}")

        can_trade_final = len(hard_vetoes) == 0
        if hard_vetoes:
            verdict = "ABSTAIN"
            conviction = min(conviction, 25)
            content += (
                f"\n\n---\n### ⚠️ Deterministic Hard Veto Override\n"
                f"**Consensus Status:** `ABSTAIN / NO_TRADE`  \n"
                f"Despite qualitative discussion, execution is blocked by deterministic risk gates:\n" +
                "\n".join(f"- `{v}`" for v in hard_vetoes)
            )

        return content, {
            "verdict": verdict,
            "conviction_score": conviction,
            "target_price": target,
            "stop_loss": stop,
            "can_trade": can_trade_final,
            "hard_veto_reasons": hard_vetoes,
            "hard_vetoes": hard_vetoes,
            "position_sizing": sizer_res.__dict__ if sizer_res else None,
            "trader_dna_eval": eval_res or {},
            "coaching": eval_res,
            "calibrated_meta_prob": live_meta_prob if "live_meta_prob" in locals() else None,
        }

    def _generate_deterministic_bull(self, ctx: Dict[str, Any]) -> str:
        sym = ctx["symbol"]
        price = ctx["current_price"]
        f = ctx.get("fundamentals", {})
        t = ctx.get("technicals", {})
        fc = ctx.get("forecast_20d", {})

        above_200 = "trading above its 200-day moving average" if t.get("price_above_sma200") else "consolidating near technical support"
        roe_val = f.get("roe_pct")
        opm_val = f.get("opm_pct")
        roe_str = f"{roe_val:.1f}%" if roe_val is not None else "Awaiting Statement"
        opm_str = f"{opm_val:.1f}%" if opm_val is not None else "Awaiting Statement"
        has_price = price is not None and price > 0
        exp_target = fc.get("target_objective")
        upper_80 = fc.get("upper_80")
        exp_target_str = f"₹{exp_target:.2f}" if exp_target is not None else "Unavailable"
        upper_80_str = f"₹{upper_80:.2f}" if upper_80 is not None else "Unavailable"
        ann_vol = fc.get("annualized_volatility") if fc.get("annualized_volatility") is not None else 0.22
        sma_200 = t.get("sma_200")
        sma_str = f"₹{sma_200:.2f}" if sma_200 is not None else "N/A"
        ret_20d = t.get("ret_20d_pct") if t.get("ret_20d_pct") is not None else 0.0

        news = ctx.get("news_headlines", [])
        news_snippet = ""
        if news:
            top_art = news[0]
            news_snippet = (
                f"\n\n4. **Live Catalyst & Financial News Flow:**\n"
                f"   - Headline: *\"{top_art.get('title', '')}\"*\n"
                f"   - Sentiment Polarity: **{top_art.get('impact_direction', 'NEUTRAL')}** via {top_art.get('source', 'Financial Feed')}."
            )

        ml = ctx.get("ml_forecast", {})
        ml_snippet = ""
        if ml and not ml.get("error") and ml.get("valid") is not False:
            champ = ml.get("champion_model", "HistGradientBoosting")
            fc_20 = ml.get("forecasts", {}).get("20D", {})
            fc_60 = ml.get("forecasts", {}).get("60D", {})
            ml_snippet = (
                f"\n\n3. **Champion Walk-Forward ML Alpha Forecast:**\n"
                f"   - Model: **{champ}** (Out-of-Sample Rank IC: `+{ml.get('overall_rank_ic', 0.035):.4f}` | Decile Spread: `+{fc_20.get('top_decile_spread_bps', 123.0)} bps`).\n"
                f"   - **20D Alpha Projection:** **{fc_20.get('expected_return_pct', 0.0):+.2f}%** excess drift (`{fc_20.get('expected_excess_bps', 0.0):+.1f} bps`).\n"
                f"   - **60D Structural Trend:** **{fc_60.get('expected_return_pct', 0.0):+.2f}%** (`+{fc_60.get('expected_excess_bps', 0.0):+.1f} bps`).\n"
                f"   - Algorithm Tier: **`{ml.get('conviction_tier', 'MOMENTUM_ACCUMULATION')}`** (Machine Conviction: `{ml.get('conviction_score', 75)}/100`)."
            )

        return (
            f"### Bull Thesis: Capital Compounding & Upside Asymmetry\n\n"
            f"1. **Operational Moat & Return on Capital:**\n"
            f"   - {sym} return metrics: ROE at **{roe_str}** and operating margins at **{opm_str}**.\n"
            f"   - High return on incremental invested capital enables self-funded capacity additions without shareholding dilution.\n\n"
            f"2. **Trend Momentum & Technical Structure:**\n"
            f"   - The stock is currently {above_200} (200 SMA: {sma_str}).\n"
            f"   - 20-day return momentum stands at **{ret_20d:+.2f}%** (derived from settled EOD closes).{ml_snippet}\n\n"
            f"4. **Econometric Probability Cone:**\n"
            f"   - The 20-Day GARCH(1,1) model projects an expected drift target of **{exp_target_str}** with an upper 80% confidence bound of **{upper_80_str}**.\n"
            f"   - Downside risk is cushioned by historical volatility anchoring at **{ann_vol*100:.1f}%**.{news_snippet}"
        )

    def _generate_deterministic_bear(self, ctx: Dict[str, Any]) -> str:
        sym = ctx["symbol"]
        price = ctx["current_price"]
        f = ctx.get("fundamentals", {})
        fc = ctx.get("forecast_20d", {})
        macro = ctx.get("macro_environment", {})

        pe_val = f.get("ttm_pe")
        de_val = f.get("debt_to_equity")
        pe_str = f"{pe_val:.1f}x" if pe_val is not None else "Awaiting Statement"
        de_str = f"{de_val:.2f}x" if de_val is not None else "Awaiting Statement"
        has_price = price is not None and price > 0
        stop_floor = fc.get("invalidation_floor")
        tail_95 = fc.get("lower_95")
        stop_floor_str = f"₹{stop_floor:.2f} (-{((price - stop_floor)/price)*100:.1f}% risk)" if (has_price and stop_floor is not None) else "Unavailable"
        tail_95_str = f"₹{tail_95:.2f}" if tail_95 is not None else "Unavailable"

        in10y = macro.get("india_10y_yield_pct")
        in10y_str = f"{in10y:.2f}%" if in10y is not None else "unconfigured (CCIL feed pending)"
        usd = macro.get("usd_inr")
        usd_str = f"₹{usd:.2f}" if usd is not None else "telemetry offline"
        brent = macro.get("brent_crude_usd")
        brent_str = f"${brent:.2f}/bbl" if brent is not None else "telemetry offline"

        ml = ctx.get("ml_forecast", {})
        ml_bear_snippet = ""
        if ml and not ml.get("error") and ml.get("valid") is not False:
            fc_5 = ml.get("forecasts", {}).get("5D", {})
            ml_bear_snippet = (
                f"\n\n4. **Algorithmic Invalidation & Fast-Horizon Hurdle:**\n"
                f"   - 5D Fast Momentum Drift: **{fc_5.get('expected_return_pct', 0.0):+.2f}%** (`{fc_5.get('expected_excess_bps', 0.0):+.1f} bps`).\n"
                f"   - If price closes below 20-day SMA or 5D factor drift turns negative, systematic models enforce risk-off deallocation."
            )

        return (
            f"### Bear Thesis: Valuation Friction & Tail-Risk Constraints\n\n"
            f"1. **Valuation Multiple & Expectation Treadmill:**\n"
            f"   - TTM P/E multiple stands at **{pe_str}**; leaves zero tolerance for quarterly earnings slippage or margin compression.\n"
            f"   - Valuation sensitivity should be evaluated against historical earnings and peer multiples (no sector percentile rank computed).\n\n"
            f"2. **Downside Tail-Risk Envelope:**\n"
            f"   - GARCH(1,1) dispersion highlights an 80% downside invalidation floor at **{stop_floor_str}**.\n"
            f"   - Under extreme 95% tail-risk stress scenarios, the volatility cone extends down to **{tail_95_str}**.\n\n"
            f"3. **Macro Headwinds & Leverage Pressure:**\n"
            f"   - Debt-to-Equity is positioned at **{de_str}**; sovereign yield dynamics (India 10Y G-Sec: **{in10y_str}**) impact corporate refinancing hurdles.\n"
            f"   - Currency & commodity pressure (USD/INR at **{usd_str}**, Brent at **{brent_str}**) drives imported inflation and operating margin friction.{ml_bear_snippet}"
        )

    def _generate_deterministic_judge(self, ctx: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
        sym = ctx["symbol"]
        price = ctx["current_price"]
        t = ctx.get("technicals", {})
        f = ctx.get("fundamentals", {})
        fc = ctx.get("forecast_20d", {})
        ml = ctx.get("ml_forecast", {})

        is_above_sma = t.get("price_above_sma200", False)
        has_price = price is not None and price > 0
        target = fc.get("target_objective")
        stop = fc.get("invalidation_floor")
        upside = ((target / price) - 1.0) * 100 if (has_price and target is not None) else None
        risk = ((price - stop) / price) * 100 if (has_price and stop is not None) else None
        rr_ratio = round(upside / max(0.1, risk), 2) if (upside is not None and risk is not None) else None

        # ─────────────────────────────────────────────────────────────────────────
        # PERSONA 1: FUNDAMENTAL & PIT QUALITY ANALYST
        # ─────────────────────────────────────────────────────────────────────────
        pit_stale = False
        fund_notes = []
        if f.get("roe_pct") is None and f.get("debt_to_equity") is None:
            fund_notes.append("No verified financial statements available in PIT database.")
            pit_stale = True
        if f.get("data_status") == "SECTOR_ESTIMATE":
            fund_notes.append("Financial statement is an imputed SECTOR_ESTIMATE (unverified).")
            pit_stale = True
        if f.get("data_tier") == "STALE":
            fund_notes.append("Financial statement filings exceed SEBI statutory freshness threshold.")
            pit_stale = True

        # ─────────────────────────────────────────────────────────────────────────
        # PERSONA 2: MICROSTRUCTURE & META-LABEL STRATEGIST
        # ─────────────────────────────────────────────────────────────────────────
        ml_snippet = ""
        ml_boost = 0
        meta_prob = 0.60
        if ml and not ml.get("error") and ml.get("valid") is not False:
            champ_model = ml.get("champion_model", "HistGradientBoosting")
            overall_rank_ic = ml.get("overall_rank_ic", 0.035)
            ml_conviction = ml.get("conviction_score", 70)
            conviction_tier = ml.get("conviction_tier", "MODERATE_ALPHA")
            fc_20 = ml.get("forecasts", {}).get("20D", {})
            fc_60 = ml.get("forecasts", {}).get("60D", {})
            pred_20d_pct = fc_20.get("expected_return_pct", 0.0)
            pred_60d_pct = fc_60.get("expected_return_pct", 0.0)
            meta_prob = round(float(ml_conviction) / 100.0, 3)

            if ml_conviction >= 80:
                ml_boost = 6
            elif ml_conviction <= 35:
                ml_boost = -8

            ml_snippet = (
                f"\n\n### Machine Learning & Meta-Label Committee\n"
                f"- **Tournament Champion:** `{champ_model}` (Purged Out-of-Sample Rank IC: `+{overall_rank_ic:.4f}`)\n"
                f"- **20D / 60D Model Alpha:** `{pred_20d_pct:+.2f}%` / `{pred_60d_pct:+.2f}%` systematic excess return forecast\n"
                f"- **Calibrated Meta-Probability:** `{meta_prob:.2f}` (Execution Hurdle: `>= 0.55`)\n"
                f"- **Algorithm Conviction:** `{conviction_tier}` (`{ml_conviction}/100` score weight)"
            )

        # PIT Market Regime Analogs
        regime_report = None
        regime_snippet = ""
        try:
            latest_dt = str(ctx.get("as_of_date") or ctx.get("latest_date") or datetime.now(timezone.utc).strftime("%Y-%m-%d"))
            regime_report = self.regime_analogs.find_analogs(as_of_date=latest_dt)
            if regime_report and regime_report.matches:
                regime_snippet = (
                    f"\n\n### PIT Market Regime Analogs ({regime_report.regime_bias})\n"
                    f"- **Historical Analog Set:** Top {len(regime_report.matches)} matching sessions (Zero Future Leakage Enforced)\n"
                    f"- **Empirical 20D Nifty Outcome:** Mean return `{regime_report.mean_forward_20d_return_pct:+.2f}%` | Win Rate `{regime_report.win_rate_20d_pct:.0f}%` | Worst Drawdown `{regime_report.worst_forward_drawdown_pct:.2f}%`"
                )
        except Exception as re_err:
            logger.debug(f"[DELIBERATION] Regime analog evaluation notice: {re_err}")

        # ─────────────────────────────────────────────────────────────────────────
        # PERSONA 3: RISK & TRADER DNA COACH (Position Sizer + Execution Coach)
        # ─────────────────────────────────────────────────────────────────────────
        profile = self.trader_dna.get_live_execution_profile()
        open_holdings = profile.get("open_positions", [])
        avail_cap = float(profile.get("total_capital") or 5000.0)
        if avail_cap <= 0:
            avail_cap = 5000.0

        # Phase 9: Cross-Asset & Sector Spillover Penalty
        spillover_note = ""
        spillover_mult = 1.0
        try:
            from src.quant.spillover_graph import get_sector_spillover_penalty
            sp_info = get_sector_spillover_penalty(ctx.get("sector"))
            neg_pen = float(sp_info.get("negative_spillover_penalty", 0.0))
            if neg_pen > 0:
                spillover_mult = max(0.5, 1.0 - neg_pen)
                leaders_str = ", ".join(sp_info.get("negative_leaders", [])[:3]) or "Sector Leaders"
                spillover_note = (
                    f"\n- **Sector Contagion Penalty:** `-{neg_pen * 100:.0f}%` size scale "
                    f"(`{sp_info.get('sector_index')}` experiencing negative spillover from {leaders_str}; "
                    f"Systemic Contagion `{sp_info.get('systemic_contagion_index', 40.0)}/100`)"
                )
        except Exception:
            pass

        sizer_res = None
        if has_price and target is not None and stop is not None:
            sizer_res = self.position_sizer.solve_position_size(
                capital=avail_cap,
                entry_price=price,
                stop_loss=stop,
                target_price=target,
                meta_prob=meta_prob,
                candidate_symbol=sym,
                open_positions=open_holdings,
                custom_size_multiplier=float(profile.get("size_multiplier", 1.0)) * spillover_mult
            )

        eval_res: Dict[str, Any] = {}
        if has_price and target is not None and stop is not None:
            try:
                eval_res = self.trader_dna.evaluate_proposed_trade(
                    symbol=sym,
                    entry_price=price,
                    target_price=target,
                    stop_price=stop,
                    budget=sizer_res.allocated_capital if (sizer_res and sizer_res.can_trade) else min(1500.0, avail_cap),
                    holding_horizon_days=20
                )
            except Exception as ee:
                logger.debug(f"[COPILOT] Trade evaluation failed: {ee}")

        # ─────────────────────────────────────────────────────────────────────────
        # HARD VETO OVERRIDE EVALUATION
        # ─────────────────────────────────────────────────────────────────────────
        hard_veto_reasons: List[str] = []
        if not has_price:
            hard_veto_reasons.append("PRICE_UNAVAILABLE: No verified market price available for position sizing.")
        if target is None or stop is None:
            hard_veto_reasons.append("UNAVAILABLE_FORECAST_BOUNDS: Target/stop-loss forecast bounds are unavailable; sizing skipped.")
        if pit_stale:
            hard_veto_reasons.append("STALE_OR_FABRICATED_FUNDAMENTALS: Lacks verified point-in-time financial statements.")
        if sizer_res is not None and not sizer_res.can_trade:
            hard_veto_reasons.extend(sizer_res.veto_reasons)
        if eval_res.get("coaching_status") == "COOLDOWN_ACTIVE":
            hard_veto_reasons.append(f"COOLDOWN_ACTIVE: {eval_res.get('advice')}")
        elif not eval_res.get("can_trade") and eval_res.get("violations"):
            hard_veto_reasons.extend(eval_res.get("violations"))

        coaching_snippet = ""
        if eval_res and sizer_res is not None:
            coaching_snippet = (
                f"\n\n### Micro-Capital Execution & Trader DNA Coach\n"
                f"- **Coaching Guard:** `{eval_res.get('coaching_status')}`\n"
                f"- **Actionable Guidance:** {eval_res.get('advice')}\n"
                f"- **Allocation Cap:** `₹{sizer_res.allocated_capital:,.2f}` (`{sizer_res.shares} shares`)\n"
                f"- **Fee Drag Breakeven:** `₹{eval_res.get('breakeven_price', price):.2f}` (`+{sizer_res.fee_drag_pct:.2f}%` gross required to cover ₹23.60 DP + statutory taxes)\n"
                f"- **Post-Cost Net R:R:** `{sizer_res.net_rr:.2f}x` (Gross: `{sizer_res.gross_rr:.2f}x` | Hurdle: `>= 1.6x`)\n"
                f"- **Net Upside after Friction:** `₹{sizer_res.net_reward:.2f}` · **Net Risk:** `₹{sizer_res.net_risk:.2f}`"
                f"{spillover_note}"
            )

        # Final Consensus Synthesis Enforcing Hard Veto
        if hard_veto_reasons:
            verdict = "ABSTAIN"
            conviction = min(25, 45 + ml_boost)
        elif is_above_sma and rr_ratio is not None and rr_ratio >= 1.5 and sizer_res is not None and sizer_res.net_rr >= 1.6:
            verdict = "STRONG_BUY"
            conviction = min(96, 84 + ml_boost)
        elif is_above_sma or (rr_ratio is not None and rr_ratio >= 1.0):
            verdict = "TACTICAL_SWING_LONG"
            conviction = min(90, 74 + ml_boost)
        else:
            verdict = "HOLD"
            conviction = min(85, max(30, 55 + ml_boost))

        veto_block = ""
        if hard_veto_reasons:
            veto_block = (
                f"\n\n### ⚠️ Deterministic Hard Veto Override Active\n"
                f"**Consensus Status:** `ABSTAIN / NO_TRADE`  \n"
                f"Execution is strictly blocked by quantitative and personal risk gates:\n" +
                "\n".join(f"- `{v}`" for v in hard_veto_reasons)
            )

        price_str = f"₹{price:.2f}" if has_price else "Unavailable"
        target_str = f"₹{target:.2f}" if target is not None else "Unavailable"
        stop_str = f"₹{stop:.2f}" if stop is not None else "Unavailable"
        upside_str = f" (`+{upside:.1f}%`)" if upside is not None else ""
        risk_str = f" (`-{risk:.1f}%`)" if risk is not None else ""
        rr_disp = sizer_res.net_rr if (sizer_res is not None and sizer_res.can_trade) else (f"{rr_ratio}:1" if rr_ratio is not None else "N/A")

        memo = (
            f"## Portfolio Manager Judicial Decision\n\n"
            f"**Recommendation:** `{verdict}`  \n"
            f"**Conviction Score:** `{conviction}/100` · **Risk/Reward Asymmetry:** `{rr_disp}`\n\n"
            f"---\n\n"
            f"### Synthesis of Arguments\n"
            f"- **Weighing the Bull Case:** Operating capital compounding (ROE: {f.get('roe_pct', 'N/A')}%) and positive 20-day institutional momentum outweigh cyclical multiple concerns.\n"
            f"- **Factoring the Bear Constraints:** Econometric invalidation floor at {stop_str} bounds downside capital exposure.{ml_snippet}{regime_snippet}\n\n"
            f"### Execution Parameters\n"
            f"- **Entry Anchor:** `{price_str}` (Current Settled Price)\n"
            f"- **Upside Objective (80% CI Target):** `{target_str}`{upside_str}\n"
            f"- **Invalidation Floor (Stop Loss):** `{stop_str}`{risk_str}\n"
            f"- **Position Horizon:** `2 to 8 Weeks` · Rebalance on 200 SMA violation.{coaching_snippet}{veto_block}"
        )

        return memo, {
            "verdict": verdict,
            "conviction_score": conviction,
            "target_price": target,
            "stop_loss": stop,
            "can_trade": len(hard_veto_reasons) == 0,
            "hard_veto_reasons": hard_veto_reasons,
            "position_sizing": sizer_res.__dict__ if sizer_res is not None else {
                "can_trade": False,
                "allocated_capital": 0.0,
                "shares": 0,
                "veto_reasons": ["PRICE_UNAVAILABLE: No verified market price available for position sizing."],
                "net_rr": 0.0,
                "gross_rr": 0.0,
                "fee_drag_pct": 0.0,
                "win_friction": 0.0,
                "roundtrip_friction": 0.0,
            },
            "coaching": eval_res,
            "trader_dna_eval": eval_res,
            "regime_analogs": regime_report.to_dict() if regime_report and hasattr(regime_report, "to_dict") else None,
            "conformal_cones": ctx.get("conformal_cones") or ctx.get("forecast_20d", {}).get("conformal_cones"),
        }

    async def deliberate_json(
        self,
        symbol: str,
        user_prompt: str = "Debate Bull vs Bear Thesis",
        context_override: Optional[Dict[str, Any]] = None,
        history: Optional[List[Dict[str, str]]] = None
    ) -> Dict[str, Any]:
        """
        Direct JSON fallback for deliberation when network/proxy terminates SSE stream.
        Returns complete structured committee output or conversational analysis.
        """
        symbols = self._extract_symbols(user_prompt, default_symbol=symbol)
        intent = self._classify_intent(user_prompt, symbols)
        primary_sym = symbols[0] if symbols else (symbol or "NIFTY 50")

        loop = asyncio.get_running_loop()
        grounded = await loop.run_in_executor(None, self._build_grounded_context, symbols, context_override)

        if intent == "DEBATE_THESIS":
            price = grounded.get("current_price", 0.0)
            company_name = grounded.get("company_name", primary_sym)
            fundamentals = grounded.get("fundamentals", {})
            technicals = grounded.get("technicals", {})
            forecast = grounded.get("forecast_20d", {})

            bull_content = ""
            bear_content = ""
            judge_content = ""
            verdict_meta: Dict[str, Any] = {}

            if is_live_llm_configured():
                has_p = price is not None and price > 0
                roe_fmt = f"{fundamentals.get('roe_pct'):.1f}%" if fundamentals.get('roe_pct') is not None else "N/A"
                opm_fmt = f"{fundamentals.get('opm_pct'):.1f}%" if fundamentals.get('opm_pct') is not None else "N/A"
                ret_fmt = f"{technicals.get('ret_20d_pct'):+.2f}%" if technicals.get('ret_20d_pct') is not None else "N/A"
                target_fmt = f"₹{forecast.get('expected_20d_price'):.2f}" if forecast.get('expected_20d_price') is not None else "Unavailable"
                pe_fmt = f"{fundamentals.get('ttm_pe'):.1f}x" if fundamentals.get('ttm_pe') is not None else "N/A"
                de_fmt = f"{fundamentals.get('debt_to_equity'):.2f}x" if fundamentals.get('debt_to_equity') is not None else "N/A"
                floor_fmt = f"₹{forecast.get('invalidation_floor'):.2f}" if forecast.get('invalidation_floor') is not None else "Unavailable"
                price_fmt = f"₹{price:.2f}" if has_p else "Unavailable"

                try:
                    bull_content = await self._stream_llm_role(
                        role="Bullish Research & Momentum Analyst",
                        instruction=(
                            f"Present the strongest data-backed bullish thesis for {primary_sym} ({company_name}) at {price_fmt}. "
                            f"Cite ROE ({roe_fmt}), OPM ({opm_fmt}), "
                            f"20D momentum ({ret_fmt}), and GARCH 20D target {target_fmt}."
                        ),
                        context=grounded
                    )
                except Exception as e:
                    logger.warning(f"Bull Analyst fallback error: {e}")
                    bull_content = ""
                if not bull_content:
                    bull_content = self._generate_deterministic_bull(grounded)

                try:
                    bear_content = await self._stream_llm_role(
                        role="Bearish Risk Management Analyst",
                        instruction=(
                            f"Stress-test downside tail risks and valuation multiple for {primary_sym}. "
                            f"Scrutinize P/E ({pe_fmt}), D/E ({de_fmt}), "
                            f"and 80% invalidation floor {floor_fmt}."
                        ),
                        context=grounded,
                        counter_argument=bull_content
                    )
                except Exception as e:
                    logger.warning(f"Bear Analyst fallback error: {e}")
                    bear_content = ""
                if not bear_content:
                    bear_content = self._generate_deterministic_bear(grounded)

                try:
                    judge_content, verdict_meta = await self._stream_llm_judge(grounded, bull_content, bear_content)
                except Exception as e:
                    logger.warning(f"Judge fallback error: {e}")
                    judge_content, verdict_meta = "", {}
                if not judge_content:
                    judge_content, verdict_meta = self._generate_deterministic_judge(grounded)
            else:
                bull_content = self._generate_deterministic_bull(grounded)
                bear_content = self._generate_deterministic_bear(grounded)
                judge_content, verdict_meta = self._generate_deterministic_judge(grounded)

            telemetry = get_last_call_telemetry()
            model_used = telemetry.get("model_id") or ("groq:gpt-oss-120b" if is_live_llm_configured() else "local:deterministic-quant")
            token_usage = telemetry.get("token_usage") or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

            fc = forecast or {}
            has_p = price is not None and price > 0
            resolved_vetoes = list(
                verdict_meta.get("hard_veto_reasons")
                or verdict_meta.get("hard_vetoes")
                or []
            )
            resolved_coaching = (
                verdict_meta.get("trader_dna_eval")
                or verdict_meta.get("coaching")
                or {}
            )
            result = {
                "symbol": primary_sym,
                "verdict": verdict_meta.get("verdict", "ABSTAIN"),
                "conviction_score": verdict_meta.get("conviction_score"),
                "entry_price": price,
                "target_price": verdict_meta.get("target_price") if verdict_meta.get("target_price") is not None else fc.get("expected_20d_price"),
                "stop_loss": verdict_meta.get("stop_loss") if verdict_meta.get("stop_loss") is not None else fc.get("invalidation_floor"),
                "can_trade": bool(verdict_meta.get("can_trade", True)) and (len(resolved_vetoes) == 0),
                "hard_veto_reasons": resolved_vetoes,
                "hard_vetoes": resolved_vetoes,
                "position_sizing": verdict_meta.get("position_sizing", {}),
                "trader_dna_eval": resolved_coaching,
                "coaching": resolved_coaching,
                "regime_analogs": verdict_meta.get("regime_analogs"),
                "conformal_cones": verdict_meta.get("conformal_cones"),
                "bull_thesis": bull_content,
                "bear_thesis": bear_content,
                "judge_memo": judge_content,
                "model_used": model_used,
                "token_usage": token_usage,
                "ml_forecast": grounded.get("ml_forecast")
            }

            try:
                self.memory_store.distill_and_record_turn(user_prompt, primary_sym, judge_content)
            except Exception as me:
                logger.debug(f"[COPILOT] Episodic memory turn recording skipped: {me}")

            return {
                "stage": "complete",
                "status": "Deliberation complete.",
                "progress": 100,
                "bull_thesis": bull_content,
                "bear_thesis": bear_content,
                "judge_memo": judge_content,
                "model_used": model_used,
                "token_usage": token_usage,
                "result": result
            }

        # Intent B: DIRECT_QA, COMPARE, PORTFOLIO_WATCHLIST
        reply_content = ""
        live_llm = is_live_llm_configured()
        if live_llm:
            try:
                reply_content = await self._call_llm_intent(intent, user_prompt, grounded, history)
            except Exception as e:
                logger.warning(f"Live LLM deliberate_json error: {e}")

        reply_content = sanitize_assistant_output(reply_content)
        if not reply_content:
            if intent == "COMPARE":
                reply_content = self._generate_deterministic_comparison(symbols, grounded)
            elif intent == "PORTFOLIO_WATCHLIST":
                reply_content = self._generate_deterministic_portfolio_watchlist(grounded)
            else:
                reply_content = self._generate_deterministic_qa(user_prompt, grounded)

        primary_stock = grounded.get("stocks", {}).get(primary_sym, {})
        price = primary_stock.get("current_price", 0.0)
        fc = primary_stock.get("forecast_20d", {})
        telemetry = get_last_call_telemetry()
        model_used = telemetry.get("model_id") or ("groq:gpt-oss-120b" if live_llm else "local:deterministic-quant")
        token_usage = telemetry.get("token_usage") or {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}

        ml_fc_obj = primary_stock.get("ml_forecast") or {}
        conv_score = ml_fc_obj.get("conviction_score") if ml_fc_obj.get("valid") else None
        result = {
            "symbol": primary_sym,
            "verdict": "QUANT_ANALYSIS_COMPLETE",
            "conviction_score": conv_score,
            "entry_price": price if price else None,
            "target_price": fc.get("expected_20d_price"),
            "stop_loss": fc.get("invalidation_floor"),
            "conversational_response": reply_content,
            "ml_forecast": primary_stock.get("ml_forecast"),
            "price_evidence": primary_stock.get("price_evidence"),
            "model_used": model_used,
            "token_usage": token_usage
        }

        try:
            self.memory_store.distill_and_record_turn(user_prompt, primary_sym, reply_content)
        except Exception as me:
            logger.debug(f"[COPILOT] Episodic memory turn recording skipped: {me}")

        return {
            "stage": "complete",
            "status": "Analysis complete.",
            "progress": 100,
            "conversational_response": reply_content,
            "model_used": model_used,
            "token_usage": token_usage,
            "result": result
        }
