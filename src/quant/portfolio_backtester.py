"""
src/quant/portfolio_backtester.py
Walk-Forward Systematic Portfolio Backtester & Institutional Risk Engine.
Workstream 9.0: Multi-horizon rebalancing across historical regimes with realistic
Indian equity delivery friction (STT, DP charges, exchange fees, slippage), cash solvency guards,
benchmark tracking, and underwater drawdown curve generation.
"""

import math
import logging
from datetime import datetime
from typing import Dict, Any, List, Optional, Tuple, Set

import numpy as np
import pandas as pd

from src.storage.database import DatabaseManager
from src.ml.registry.manager import ModelRegistryManager
from src.ml.features.builder import PITFeatureExtractor, FEATURE_COLUMNS
from src.portfolio.fee_engine import (
    calculate_order_charges,
    ANGEL_ONE_DP_CHARGE,
    STT_RATE as CANONICAL_STT_RATE,
    NSE_TXN_RATE,
    SEBI_RATE,
    STAMP_DUTY_BUY_RATE,
    GST_RATE
)

logger = logging.getLogger("MIL.PortfolioBacktester")

# Indian Statutory Delivery Friction Parameters (Delivery Equity)
STT_RATE = CANONICAL_STT_RATE         # 0.10% Securities Transaction Tax on both BUY & SELL
EXCHANGE_TURNOVER_AND_SLIP = 0.0005  # 0.05% Exchange + SEBI turnover fees + slippage penalty
BUY_FRICTION_RATE = STT_RATE + EXCHANGE_TURNOVER_AND_SLIP    # 0.0015 (15 bps)
SELL_FRICTION_RATE = STT_RATE + EXCHANGE_TURNOVER_AND_SLIP   # 0.0015 (15 bps)
FLAT_SELL_DP_CHARGE = ANGEL_ONE_DP_CHARGE  # Exact Angel One DP charge (₹23.60) per SELL leg
RISK_FREE_RATE_ANNUAL = 0.065         # 6.50% Indian 91-Day T-Bill baseline


def load_ca_split_map(conn: Any, start_date: str, end_date: str) -> Dict[Tuple[str, str], float]:
    """
    Loads deduplicated SPLIT/BONUS multipliers for [start_date, end_date].
    Fails closed if the query fails or any applied record has a malformed/nonpositive multiplier.
    """
    ca_split_map: Dict[Tuple[str, str], float] = {}
    try:
        ca_rows = conn.execute(
            """
            SELECT symbol, ex_date, UPPER(action_type) AS act_type, split_multiplier
            FROM corporate_action_adjustments
            WHERE ex_date >= ? AND ex_date <= ?
              AND COALESCE(is_applied, 1) = 1
              AND UPPER(action_type) IN ('SPLIT', 'BONUS')
            ORDER BY created_at DESC
            """,
            (start_date, end_date),
        ).fetchall()
    except Exception as ca_err:
        raise RuntimeError(f"Corporate action adjustment lookup failed: {ca_err}") from ca_err

    seen_ca: set = set()
    for ca_r in ca_rows:
        sym_ca = str(ca_r[0])
        ex_d = str(ca_r[1])
        act_t = str(ca_r[2])
        raw_mult = ca_r[3]
        try:
            mult = float(raw_mult) if raw_mult is not None else float("nan")
        except (TypeError, ValueError) as conv_err:
            raise RuntimeError(
                f"Malformed applied corporate action multiplier for {sym_ca} on {ex_d}: {raw_mult!r}"
            ) from conv_err
        if not math.isfinite(mult) or mult <= 0.0:
            raise RuntimeError(
                f"Malformed applied corporate action multiplier for {sym_ca} on {ex_d}: {raw_mult!r}"
            )
        ca_key = (sym_ca, ex_d, act_t)
        if ca_key in seen_ca:
            continue
        seen_ca.add(ca_key)
        ca_split_map[(sym_ca, ex_d)] = ca_split_map.get((sym_ca, ex_d), 1.0) * mult
    return ca_split_map


def apply_ex_date_corporate_action(
    sym: str,
    date_str: str,
    holdings: Dict[str, int],
    cash: float,
    ca_mult: float,
    ref_price: Optional[float],
    last_known_close: Dict[str, float],
) -> float:
    """
    Applies a combined SPLIT/BONUS multiplier on ex_date, crediting cash-in-lieu for
    fractional entitlements and failing closed if fractional shares lack a valid reference price
    or if ca_mult is malformed/nonpositive.
    """
    if sym not in holdings:
        return cash
    if ca_mult is None or not math.isfinite(ca_mult) or ca_mult <= 0.0:
        raise RuntimeError(f"Malformed corporate action multiplier for {sym} on {date_str}: {ca_mult!r}")
    if abs(ca_mult - 1.0) <= 1e-9:
        return cash
    exact_qty = holdings[sym] / ca_mult
    new_qty = math.floor(exact_qty + 1e-9)
    frac_shares = max(0.0, exact_qty - new_qty)
    if frac_shares > 1e-9:
        try:
            ref_f = float(ref_price) if ref_price is not None else float("nan")
        except (TypeError, ValueError):
            ref_f = float("nan")
        if not math.isfinite(ref_f) or ref_f <= 0.0:
            raise RuntimeError(
                f"Unresolved fractional corporate-action entitlement for {sym} on {date_str}: "
                f"missing or non-finite reference price ({ref_price!r}) for {frac_shares:.6f} shares"
            )
        cash += frac_shares * ref_f
    if new_qty <= 0:
        del holdings[sym]
    else:
        holdings[sym] = new_qty
    if sym in last_known_close and last_known_close[sym] > 0:
        last_known_close[sym] = last_known_close[sym] * ca_mult
    return cash


def load_ca_dividend_map(conn: Any, start_date: str, end_date: str) -> Dict[Tuple[str, str], Dict[str, float]]:
    """
    Loads deduplicated applied cash DIVIDEND records for [start_date, end_date].
    Each record stores `cash_per_share` (derived from `ratio_from - ratio_to` when `ratio_from > ratio_to > 0`)
    and `fallback_mult` (when `ratio_from == ratio_to` and `0 < split_multiplier < 1`).
    Fails closed if the query fails or any applied record has malformed/non-finite/non-positive values.
    """
    ca_div_map: Dict[Tuple[str, str], Dict[str, float]] = {}
    try:
        div_rows = conn.execute(
            """
            SELECT symbol, ex_date, ratio_from, ratio_to, split_multiplier
            FROM corporate_action_adjustments
            WHERE ex_date >= ? AND ex_date <= ?
              AND COALESCE(is_applied, 1) = 1
              AND UPPER(action_type) = 'DIVIDEND'
            ORDER BY created_at DESC
            """,
            (start_date, end_date),
        ).fetchall()
    except Exception as div_err:
        raise RuntimeError(f"Corporate action dividend lookup failed: {div_err}") from div_err

    for row in div_rows:
        sym_d = str(row[0])
        ex_d = str(row[1])
        key = (sym_d, ex_d)
        if key in ca_div_map:
            continue
        raw_from, raw_to, raw_mult = row[2], row[3], row[4]
        try:
            r_from = float(raw_from) if raw_from is not None else float("nan")
            r_to = float(raw_to) if raw_to is not None else float("nan")
            mult = float(raw_mult) if raw_mult is not None else float("nan")
        except (TypeError, ValueError) as conv_err:
            raise RuntimeError(
                f"Malformed applied dividend record for {sym_d} on {ex_d}: "
                f"ratio_from={raw_from!r}, ratio_to={raw_to!r}, split_multiplier={raw_mult!r}"
            ) from conv_err

        if (
            not math.isfinite(r_from) or not math.isfinite(r_to) or not math.isfinite(mult)
            or r_from <= 0.0 or r_to <= 0.0 or mult <= 0.0 or r_from < r_to or mult > 1.0 + 1e-9
        ):
            raise RuntimeError(
                f"Malformed applied dividend record for {sym_d} on {ex_d}: "
                f"ratio_from={raw_from!r}, ratio_to={raw_to!r}, split_multiplier={raw_mult!r}"
            )

        if r_from > r_to:
            ca_div_map[key] = {"cash_per_share": r_from - r_to, "fallback_mult": mult}
        elif mult < 1.0 - 1e-9:
            ca_div_map[key] = {"cash_per_share": 0.0, "fallback_mult": mult}
        else:
            ca_div_map[key] = {"cash_per_share": 0.0, "fallback_mult": 1.0}
    return ca_div_map


def apply_ex_date_cash_dividend(
    sym: str,
    date_str: str,
    holdings: Dict[str, int],
    cash: float,
    div_spec: Optional[Dict[str, float]],
    last_known_close: Dict[str, float],
) -> Tuple[float, float]:
    """
    Credits cash dividends on ex_date for held shares (`holdings[sym]`).
    Returns `(updated_cash, dividend_credited)`. Fails closed if `fallback_mult`
    is needed without a valid positive finite prior close price.
    """
    if not div_spec or sym not in holdings or holdings[sym] <= 0:
        return cash, 0.0
    qty = holdings[sym]
    cash_ps = float(div_spec.get("cash_per_share", 0.0))
    if cash_ps <= 0.0:
        fb_mult = float(div_spec.get("fallback_mult", 1.0))
        if fb_mult < 1.0 - 1e-9:
            p_prev = last_known_close.get(sym)
            try:
                p_val = float(p_prev) if p_prev is not None else float("nan")
            except (TypeError, ValueError):
                p_val = float("nan")
            if not math.isfinite(p_val) or p_val <= 0.0:
                raise RuntimeError(
                    f"Unresolved cash dividend for {sym} on {date_str}: missing valid prior close ({p_prev!r})"
                )
            cash_ps = p_val * (1.0 - fb_mult)
    if cash_ps <= 0.0:
        return cash, 0.0
    credit = qty * cash_ps
    return cash + credit, credit


class PortfolioBacktester:
    """
    Executes walk-forward systematic portfolio simulations with institutional friction modeling.
    Supports BLENDED_20D_60D, TACTICAL_20D, and TREND_60D strategy regimes.
    """

    def __init__(
        self,
        db_manager: Optional[DatabaseManager] = None,
        registry_manager: Optional[ModelRegistryManager] = None
    ):
        self.db = db_manager or DatabaseManager()
        self.registry = registry_manager or ModelRegistryManager(self.db)
        self.feature_extractor = PITFeatureExtractor(self.db)

    def get_available_date_bounds(self) -> Dict[str, str]:
        """Returns the earliest and latest available trading dates with verified multi-stock data."""
        from src.data.price_policy import sql_verified_research_lookback_filter
        bt_filter = sql_verified_research_lookback_filter(
            alias="o", factor_alias="q", eligibility_col="is_eligible_for_backtest", lookback_sessions=21
        )
        with self.db.get_connection() as conn:
            cur = conn.execute(f"""
                SELECT MIN(q.trading_date) as min_d, MAX(q.trading_date) as max_d
                FROM quant_factors_daily q
                JOIN ohlcv_daily o ON o.symbol = q.symbol AND o.trading_date = q.trading_date
                WHERE COALESCE(q.is_orphaned, 0) = 0
                  AND {bt_filter}
            """)
            row = cur.fetchone()
            min_d = str(row[0]) if row and row[0] else "2024-10-21"
            max_d = str(row[1]) if row and row[1] else "2026-11-06"

            # Check where at least 10 verified symbols are present
            cur = conn.execute(f"""
                SELECT q.trading_date
                FROM quant_factors_daily q
                JOIN ohlcv_daily o ON o.symbol = q.symbol AND o.trading_date = q.trading_date
                WHERE COALESCE(q.is_orphaned, 0) = 0
                  AND {bt_filter}
                GROUP BY q.trading_date
                HAVING COUNT(*) >= 10
                ORDER BY q.trading_date ASC LIMIT 1
            """)
            row_sym = cur.fetchone()
            if row_sym and row_sym[0]:
                min_d = str(row_sym[0])

        return {"start_date": min_d, "end_date": max_d}

    def _get_trading_calendar(self, start_date: str, end_date: str) -> List[str]:
        """Retrieves all settled trading sessions in chronological order."""
        from src.data.price_policy import sql_verified_research_filter
        bt_filter = sql_verified_research_filter(eligibility_col="is_eligible_for_backtest")
        with self.db.get_connection() as conn:
            cur = conn.execute(f"""
                SELECT DISTINCT trading_date
                FROM ohlcv_daily
                WHERE trading_date >= ? AND trading_date <= ?
                  AND {bt_filter}
                ORDER BY trading_date ASC
            """, (start_date, end_date))
            dates = [str(r[0]) for r in cur.fetchall()]
        return dates

    def _build_benchmark_curve(
        self,
        trading_dates: List[str],
        initial_capital: float
    ) -> Dict[str, float]:
        """
        Builds a continuous benchmark curve normalized to initial_capital.
        Prioritizes NIFTY 50 TRI, seamlessly transitions to PRI if TRI ends,
        and falls back to equal-weighted universe daily returns when index bars are missing.
        """
        if not trading_dates:
            return {}

        start_d, end_d = trading_dates[0], trading_dates[-1]

        # 1. Fetch official NIFTY 50 index prices
        with self.db.get_connection() as conn:
            cur = conn.execute("""
                SELECT trading_date, index_type, close
                FROM index_daily
                WHERE index_name = 'NIFTY 50'
                  AND trading_date >= ? AND trading_date <= ?
                ORDER BY trading_date ASC
            """, (start_d, end_d))
            rows = cur.fetchall()

        tri_prices: Dict[str, float] = {}
        pri_prices: Dict[str, float] = {}
        for r in rows:
            d = str(r[0])
            itype = str(r[1]).upper()
            val = float(r[2]) if r[2] is not None else 0.0
            if val > 0:
                if itype == "TRI":
                    tri_prices[d] = val
                elif itype == "PRI":
                    pri_prices[d] = val

        # 2. Pre-fetch equal-weighted daily market return for fallback (true arithmetic mean of verified stock returns)
        from src.data.price_policy import sql_verified_research_lookback_filter
        bt_filter = sql_verified_research_lookback_filter(
            alias="o", factor_alias="q", eligibility_col="is_eligible_for_backtest", lookback_sessions=21
        )
        with self.db.get_connection() as conn:
            cur = conn.execute(f"""
                SELECT q.trading_date, AVG(q.ret_1d) as avg_ret
                FROM quant_factors_daily q
                JOIN ohlcv_daily o ON o.symbol = q.symbol AND o.trading_date = q.trading_date
                WHERE q.trading_date >= ? AND q.trading_date <= ?
                  AND q.ret_1d IS NOT NULL
                  AND COALESCE(q.is_orphaned, 0) = 0
                  AND {bt_filter}
                GROUP BY q.trading_date
                ORDER BY q.trading_date ASC
            """, (start_d, end_d))
            univ_returns = {str(r[0]): float(r[1]) for r in cur.fetchall() if r[1] is not None}

        bench_nav = float(initial_capital)
        bench_curve: Dict[str, float] = {}

        prev_tri: Optional[float] = None
        prev_pri: Optional[float] = None

        for idx, d in enumerate(trading_dates):
            if idx == 0:
                bench_curve[d] = round(bench_nav, 2)
                prev_tri = tri_prices.get(d)
                prev_pri = pri_prices.get(d)
                continue

            daily_return = 0.0
            curr_tri = tri_prices.get(d)
            curr_pri = pri_prices.get(d)

            # Strategy: TRI if continuous, else PRI, else equal-weighted universe returns (ADR-0004)
            if curr_tri and prev_tri and prev_tri > 0:
                daily_return = (curr_tri / prev_tri) - 1.0
            elif curr_pri and prev_pri and prev_pri > 0:
                daily_return = (curr_pri / prev_pri) - 1.0
            elif d in univ_returns:
                daily_return = univ_returns[d]

            bench_nav = max(1.0, bench_nav * (1.0 + daily_return))
            bench_curve[d] = round(bench_nav, 2)

            if curr_tri:
                prev_tri = curr_tri
            if curr_pri:
                prev_pri = curr_pri

        return bench_curve

    def _score_universe_at_date(
        self,
        as_of_date: str,
        strategy_mode: str,
        active_models: Dict[int, Any]
    ) -> List[Tuple[str, float]]:
        """
        Computes point-in-time cross-sectional rankings strictly using data <= as_of_date.
        Returns list of (symbol, score) sorted descending.
        """
        # Attempt ML Model scoring
        m20 = active_models.get(20)
        m60 = active_models.get(60)

        # Mode weights
        if strategy_mode == "TACTICAL_20D":
            w20, w60 = 1.0, 0.0
        elif strategy_mode == "TREND_60D":
            w20, w60 = 0.0, 1.0
        else:  # BLENDED_20D_60D (62.5% / 37.5%)
            w20, w60 = 0.625, 0.375

        # Check if we can use machine learning models
        can_use_ml = (w20 > 0 and m20 is not None) or (w60 > 0 and m60 is not None)

        if can_use_ml:
            try:
                feats = self.feature_extractor.extract_panel(as_of_date, as_of_date)
                if not feats.empty and len(feats) >= 5:
                    # Align feature column names
                    for c in FEATURE_COLUMNS:
                        if c in feats.columns and f"factor_{c}" not in feats.columns:
                            feats[f"factor_{c}"] = feats[c]

                    rank_sum = np.zeros(len(feats), dtype=float)
                    scored = False

                    if w20 > 0 and m20 is not None:
                        try:
                            cols = list(m20.feature_names_in_) if hasattr(m20, "feature_names_in_") else [f"factor_{c}" for c in FEATURE_COLUMNS if f"factor_{c}" in feats.columns]
                            p20 = m20.predict(feats[cols])
                            r20 = pd.Series(p20).rank(pct=True).values
                            rank_sum += w20 * r20
                            scored = True
                        except Exception as e20:
                            logger.debug(f"20D prediction error on {as_of_date}: {e20}")

                    if w60 > 0 and m60 is not None:
                        try:
                            cols = list(m60.feature_names_in_) if hasattr(m60, "feature_names_in_") else [f"factor_{c}" for c in FEATURE_COLUMNS if f"factor_{c}" in feats.columns]
                            p60 = m60.predict(feats[cols])
                            r60 = pd.Series(p60).rank(pct=True).values
                            rank_sum += w60 * r60
                            scored = True
                        except Exception as e60:
                            logger.debug(f"60D prediction error on {as_of_date}: {e60}")

                    if scored:
                        feats["final_score"] = rank_sum * 100.0
                        sorted_f = feats.sort_values(by="final_score", ascending=False)
                        return [(str(row["symbol"]), float(row["final_score"])) for _, row in sorted_f.iterrows()]
            except Exception as ml_err:
                logger.debug(f"ML extraction failed on {as_of_date}, falling back to factor ledger: {ml_err}")

        # Fallback to verified factor database ranking (excludes provisional/unverified vendor rows)
        from src.data.price_policy import sql_verified_research_lookback_filter
        bt_filter = sql_verified_research_lookback_filter(
            alias="o", factor_alias="q", eligibility_col="is_eligible_for_backtest", lookback_sessions=21
        )
        with self.db.get_connection() as conn:
            cur = conn.execute(f"""
                SELECT q.symbol, COALESCE(q.ret_20d, 0.0), COALESCE(q.ret_5d, 0.0), COALESCE(q.ret_1d, 0.0),
                       COALESCE(q.roe_pct, 0.0), COALESCE(q.debt_to_equity, 0.5), COALESCE(q.opm_pct, 0.0)
                FROM quant_factors_daily q
                JOIN ohlcv_daily o ON o.symbol = q.symbol AND o.trading_date = q.trading_date
                WHERE q.trading_date = ? AND COALESCE(q.is_orphaned, 0) = 0
                  AND {bt_filter}
            """, (as_of_date,))
            rows = cur.fetchall()

        if not rows:
            return []

        scores: List[Tuple[str, float]] = []
        for r in rows:
            sym = str(r[0])
            r20 = float(r[1])
            r5 = float(r[2])
            r1 = float(r[3])
            roe = float(r[4])
            de = float(r[5])
            opm = float(r[6])

            if strategy_mode == "TACTICAL_20D":
                final_s = r20 * 0.5 + r5 * 0.3 + r1 * 0.2
            elif strategy_mode == "TREND_60D":
                final_s = (roe / 100.0) * 0.4 + (opm / 100.0) * 0.3 + r20 * 0.3 - de * 0.1
            else:
                final_s = r20 * 0.4 + r5 * 0.2 + (roe / 100.0) * 0.2 + (opm / 100.0) * 0.2

            scores.append((sym, final_s))

        # Deduplicate symbols if any appeared multiple times in factor tables
        deduped: Dict[str, float] = {}
        for s, score in scores:
            if s not in deduped or score > deduped[s]:
                deduped[s] = score

        final_scores = list(deduped.items())

        # Phase 2: Survivorship-aware active PIT universe filtering
        active_pit = set(self.db.get_pit_active_symbols(as_of_date))
        if active_pit:
            final_scores = [x for x in final_scores if x[0] in active_pit]

        final_scores.sort(key=lambda x: x[1], reverse=True)
        return final_scores

    def run_backtest(
        self,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        initial_capital: float = 1000000.0,
        top_n: int = 15,
        rebalance_cadence: Optional[int] = None,
        rebalance_every_n_days: Optional[int] = 20,
        strategy_mode: str = "BLENDED_20D_60D",
        apply_friction: bool = True,
        hysteresis_buffer: float = 5.0,
        enable_dynamic_cash: bool = True,
        cash_hurdle_rate: float = 0.065
    ) -> Dict[str, Any]:
        """
        Executes systematic portfolio backtesting across the specified window.
        
        Enforces:
        - Strict point-in-time availability (data <= t).
        - Turnover hysteresis bands (inertia buffer +delta_hyst on incumbent holdings).
        - Regime-gated dynamic cash allocation driven by universe market breadth B(t).
        - Daily risk-free cash yield accrual at cash_hurdle_rate (repo rate).
        - SELL-before-BUY ordering with capital recycling.
        - Statutory friction (15 bps on buy, 15 bps + ₹23.60 DP on sell) if apply_friction=True.
        - Strict cash solvency clamp (floor division against total friction-adjusted cost).
        - Continuous Mark-to-Market NAV valuation.
        """
        cadence = rebalance_cadence if rebalance_cadence is not None else (rebalance_every_n_days or 20)
        bounds = self.get_available_date_bounds()
        eff_start = start_date or bounds["start_date"]
        eff_end = end_date or bounds["end_date"]

        trading_dates = self._get_trading_calendar(eff_start, eff_end)
        if len(trading_dates) < 5:
            raise ValueError(f"Insufficient trading sessions ({len(trading_dates)}) between {eff_start} and {eff_end}.")

        # 1. Preload active models
        active_models: Dict[int, Any] = {}
        try:
            deployments = self.registry.get_horizon_deployments()
            for h, dep in deployments.items():
                mid = dep.get("active_model_id")
                if mid:
                    m_obj, _ = self.registry.load_model_by_id(mid)
                    if m_obj is not None:
                        active_models[h] = m_obj
        except Exception as e:
            logger.warning(f"Could not load ML horizon models: {e}. Using factor rank fallback.")

        # 2. Pre-cache daily closing and open prices: (symbol, date) -> price (ADR-0009: Signal at Close t, Fill at Open t+1)
        from src.data.price_policy import sql_verified_research_filter
        bt_filter = sql_verified_research_filter(eligibility_col="is_eligible_for_backtest")
        with self.db.get_connection() as conn:
            cur = conn.execute(f"""
                SELECT symbol, trading_date, open, close
                FROM ohlcv_daily
                WHERE trading_date >= ? AND trading_date <= ?
                  AND {bt_filter}
            """, (trading_dates[0], trading_dates[-1]))
            price_map: Dict[Tuple[str, str], float] = {}
            open_price_map: Dict[Tuple[str, str], float] = {}
            for r in cur.fetchall():
                sym = str(r[0])
                d_val = str(r[1])
                o = float(r[2]) if r[2] is not None else 0.0
                c = float(r[3]) if r[3] is not None else 0.0
                if c > 0:
                    price_map[(sym, d_val)] = c
                if o > 0:
                    open_price_map[(sym, d_val)] = o

            # 2a. Pre-cache deduplicated SPLIT/BONUS and DIVIDEND corporate actions for ex_date adjustments
            ca_split_map = load_ca_split_map(conn, trading_dates[0], trading_dates[-1])
            ca_div_map = load_ca_dividend_map(conn, trading_dates[0], trading_dates[-1])

        # 2b. Pre-cache universe market breadth: trading_date -> breadth float [0.0, 1.0]
        breadth_map: Dict[str, float] = {}
        if enable_dynamic_cash:
            with self.db.get_connection() as conn:
                try:
                    cur = conn.execute("""
                        SELECT 
                            trading_date,
                            COUNT(*) as total_with_sma,
                            SUM(CASE WHEN close > sma_200 THEN 1 ELSE 0 END) as above_sma
                        FROM factors_daily
                        WHERE sma_200 IS NOT NULL AND trading_date >= ? AND trading_date <= ?
                        GROUP BY trading_date
                    """, (trading_dates[0], trading_dates[-1]))
                    for r in cur.fetchall():
                        d_str = str(r[0])
                        tot = int(r[1])
                        abv = int(r[2])
                        breadth_map[d_str] = (abv / tot) if tot > 0 else 0.50
                except Exception as b_err:
                    logger.debug(f"Could not load breadth from factors_daily: {b_err}")

        # 3. Build continuous benchmark curve
        benchmark_curve = self._build_benchmark_curve(trading_dates, initial_capital)

        # 4. Initialize portfolio simulation state
        cash = float(initial_capital)
        holdings: Dict[str, int] = {}            # symbol -> quantity
        last_known_close: Dict[str, float] = {}  # symbol -> last close price (prevents 0-val drop)
        
        equity_curve: List[Dict[str, Any]] = []
        rebalance_log: List[Dict[str, Any]] = []

        total_friction_paid = 0.0
        total_cash_yield_earned = 0.0
        total_dividends_received = 0.0
        total_trades = 0
        total_rebalances = 0

        # Dynamic friction rates based on parameter
        b_friction_rate = BUY_FRICTION_RATE if apply_friction else 0.0
        s_friction_rate = SELL_FRICTION_RATE if apply_friction else 0.0
        dp_charge = FLAT_SELL_DP_CHARGE if apply_friction else 0.0

        # Daily cash hurdle yield factor
        daily_yield_factor = ((1.0 + cash_hurdle_rate) ** (1.0 / 252.0)) - 1.0 if cash_hurdle_rate > 0 else 0.0

        # 5. Day-by-Day Walk-Forward Simulation Loop
        # Signals computed at EOD t are queued and executed at Session t+1 Open (no T+0 look-ahead in Day t EOD NAV)
        pending_rebalance: Optional[Dict[str, Any]] = None

        for step_idx, date_str in enumerate(trading_dates):
            # 5.0 Apply ex-date cash DIVIDEND credits first (on pre-split shares), then SPLIT/BONUS adjustments
            for sym in list(holdings.keys()):
                div_spec = ca_div_map.get((sym, date_str))
                if div_spec:
                    cash, div_credit = apply_ex_date_cash_dividend(sym, date_str, holdings, cash, div_spec, last_known_close)
                    total_dividends_received += div_credit
                ca_mult = ca_split_map.get((sym, date_str))
                if ca_mult and ca_mult > 0 and abs(ca_mult - 1.0) > 1e-9:
                    ref_p = open_price_map.get((sym, date_str)) or price_map.get((sym, date_str)) or 0.0
                    cash = apply_ex_date_corporate_action(sym, date_str, holdings, cash, ca_mult, ref_p, last_known_close)

            # 5a. Execute any pending rebalance queued at EOD t-1 strictly at Session t Open prices (no close/stale fallback)
            if pending_rebalance is not None:
                signal_date = pending_rebalance["signal_date"]
                target_weights = pending_rebalance["target_weights"]
                target_symbols = pending_rebalance["target_symbols"]
                b_val = pending_rebalance["b_val"]
                target_cash_weight = pending_rebalance["target_cash_weight"]
                target_equity_weight = pending_rebalance["target_equity_weight"]
                pending_rebalance = None

                total_rebalances += 1
                exec_prices: Dict[str, float] = {}
                current_stock_value = 0.0
                all_symbols = sorted(set(list(holdings.keys()) + target_symbols))
                for sym in all_symbols:
                    open_p = open_price_map.get((sym, date_str))
                    if open_p is not None and open_p > 0:
                        exec_prices[sym] = open_p
                    if sym in holdings:
                        val_p = exec_prices.get(sym) or price_map.get((sym, date_str)) or last_known_close.get(sym, 0.0)
                        current_stock_value += holdings[sym] * val_p

                nav_before = cash + current_stock_value
                if nav_before <= 0:
                    nav_before = initial_capital

                sells_queue: List[Dict[str, Any]] = []
                buys_queue: List[Dict[str, Any]] = []
                turnover_volume = 0.0

                for sym in all_symbols:
                    p = exec_prices.get(sym, 0.0)
                    if p <= 0:
                        continue

                    curr_qty = holdings.get(sym, 0)
                    w_target = target_weights.get(sym, 0.0)
                    target_val = nav_before * w_target
                    target_qty = math.floor(target_val / p) if p > 0 else 0

                    delta = target_qty - curr_qty
                    if delta < 0:
                        sells_queue.append({
                            "symbol": sym,
                            "quantity": abs(delta),
                            "price": p,
                            "current_qty": curr_qty
                        })
                        turnover_volume += abs(delta) * p
                    elif delta > 0:
                        buys_queue.append({
                            "symbol": sym,
                            "desired_quantity": delta,
                            "price": p,
                            "current_qty": curr_qty
                        })
                        turnover_volume += delta * p

                session_friction = 0.0
                session_orders = 0

                # EXECUTE SELLS FIRST (Recycle capital)
                for s in sells_queue:
                    sym = s["symbol"]
                    s_qty = s["quantity"]
                    p = s["price"]
                    curr_qty = s["current_qty"]

                    gross_val = s_qty * p
                    friction = (gross_val * s_friction_rate) + (dp_charge if apply_friction else 0.0)
                    net_proceeds = gross_val - friction

                    cash += net_proceeds
                    session_friction += friction
                    total_friction_paid += friction
                    session_orders += 1
                    total_trades += 1

                    rem_qty = curr_qty - s_qty
                    if rem_qty <= 0:
                        if sym in holdings:
                            del holdings[sym]
                    else:
                        holdings[sym] = rem_qty

                # EXECUTE BUYS SECOND (With Cash Solvency Clamping)
                for b in buys_queue:
                    sym = b["symbol"]
                    desired_qty = b["desired_quantity"]
                    p = b["price"]
                    curr_qty = b["current_qty"]

                    cost_per_share = p * (1.0 + b_friction_rate)
                    max_affordable = math.floor(cash / cost_per_share) if cost_per_share > 0 else 0
                    exec_qty = min(desired_qty, max_affordable)

                    if exec_qty <= 0:
                        continue

                    gross_val = exec_qty * p
                    friction = gross_val * b_friction_rate
                    total_debit = gross_val + friction

                    cash -= total_debit
                    session_friction += friction
                    total_friction_paid += friction
                    session_orders += 1
                    total_trades += 1

                    holdings[sym] = curr_qty + exec_qty
                    last_known_close[sym] = p

                new_invested = sum(holdings[s] * exec_prices.get(s, last_known_close.get(s, 0.0)) for s in holdings)
                nav_after = cash + new_invested
                turnover_pct = (turnover_volume / (2.0 * nav_before) * 100.0) if nav_before > 0 else 0.0

                rebalance_log.append({
                    "date": signal_date,
                    "execution_date": date_str,
                    "nav": round(nav_after, 2),
                    "nav_before": round(nav_before, 2),
                    "nav_after": round(nav_after, 2),
                    "turnover_pct": round(turnover_pct, 2),
                    "orders_count": session_orders,
                    "friction_paid": round(session_friction, 2),
                    "top_holdings": target_symbols[:5],
                    "holdings_count": len(holdings),
                    "market_breadth": round(b_val, 4) if b_val is not None else 0.5,
                    "target_cash_pct": round(target_cash_weight * 100.0, 2),
                    "target_equity_pct": round(target_equity_weight * 100.0, 2)
                })

            # 5f. Daily Cash Hurdle Yield Accrual (Risk-Free Interest on unallocated cash)
            if cash > 0 and daily_yield_factor > 0:
                daily_interest = cash * daily_yield_factor
                cash += daily_interest
                total_cash_yield_earned += daily_interest

            # 5g. End-of-Day Mark-to-Market Valuation (strictly at EOD t Close)
            daily_invested = 0.0
            for sym, qty in holdings.items():
                p = price_map.get((sym, date_str)) or last_known_close.get(sym, 0.0)
                if p > 0:
                    last_known_close[sym] = p
                daily_invested += qty * p

            daily_nav = cash + daily_invested
            bench_val = benchmark_curve.get(date_str, initial_capital)

            equity_curve.append({
                "date": date_str,
                "trading_date": date_str,
                "nav": round(daily_nav, 2),
                "strategy_nav": round(daily_nav, 2),
                "portfolio_value": round(daily_nav, 2),
                "benchmark_nav": round(bench_val, 2),
                "benchmark_value": round(bench_val, 2),
                "cash": round(cash, 2),
                "cash_balance": round(cash, 2),
                "drawdown_pct": 0.0,            # Populated in pass below
                "benchmark_drawdown_pct": 0.0   # Populated in pass below
            })

            # 5h. Evaluate Rebalance Signal at EOD t for execution at Session t+1 Open
            is_rebalance_session = (step_idx % cadence == 0)
            if is_rebalance_session and step_idx + 1 < len(trading_dates):
                ranked_candidates = self._score_universe_at_date(date_str, strategy_mode, active_models)

                if hysteresis_buffer > 0 and len(holdings) > 0:
                    current_held_set = set(holdings.keys())
                    buffered_candidates = []
                    for sym, s_val in ranked_candidates:
                        bonus = hysteresis_buffer if sym in current_held_set else 0.0
                        buffered_candidates.append((sym, s_val + bonus))
                    buffered_candidates.sort(key=lambda x: x[1], reverse=True)
                    top_candidates = buffered_candidates[:top_n]
                else:
                    top_candidates = ranked_candidates[:top_n]

                target_symbols = [c[0] for c in top_candidates]

                b_val = breadth_map.get(date_str, 0.60)
                if enable_dynamic_cash and b_val is not None:
                    if b_val >= 0.50:
                        target_cash_weight = 0.00
                    elif b_val >= 0.35:
                        target_cash_weight = 0.20
                    else:
                        target_cash_weight = 0.40
                else:
                    target_cash_weight = 0.00

                target_equity_weight = 1.0 - target_cash_weight

                target_weights: Dict[str, float] = {}
                if target_symbols:
                    w_each = target_equity_weight / len(target_symbols)
                    for sym in target_symbols:
                        target_weights[sym] = w_each

                pending_rebalance = {
                    "signal_date": date_str,
                    "target_weights": target_weights,
                    "target_symbols": target_symbols,
                    "b_val": b_val,
                    "target_cash_weight": target_cash_weight,
                    "target_equity_weight": target_equity_weight,
                }

        # 6. Compute Drawdown Curves
        peak_nav = initial_capital
        peak_bench = initial_capital
        max_drawdown = 0.0

        for pt in equity_curve:
            nav = pt["nav"]
            b_nav = pt["benchmark_nav"]

            if nav > peak_nav:
                peak_nav = nav
            if b_nav > peak_bench:
                peak_bench = b_nav

            dd = ((nav - peak_nav) / peak_nav * 100.0) if peak_nav > 0 else 0.0
            b_dd = ((b_nav - peak_bench) / peak_bench * 100.0) if peak_bench > 0 else 0.0

            pt["drawdown_pct"] = round(dd, 2)
            pt["benchmark_drawdown_pct"] = round(b_dd, 2)

            if abs(dd) > max_drawdown:
                max_drawdown = abs(dd)

        # 7. Compute Tearsheet Performance & Risk Metrics
        final_nav = equity_curve[-1]["nav"] if equity_curve else initial_capital
        final_bench = equity_curve[-1]["benchmark_nav"] if equity_curve else initial_capital

        total_return_pct = ((final_nav / initial_capital) - 1.0) * 100.0
        benchmark_return_pct = ((final_bench / initial_capital) - 1.0) * 100.0

        num_sessions = len(equity_curve)
        years = num_sessions / 252.0 if num_sessions > 0 else 1.0

        cagr_pct = (((final_nav / initial_capital) ** (1.0 / max(years, 0.1))) - 1.0) * 100.0 if final_nav > 0 else -100.0
        benchmark_cagr_pct = (((final_bench / initial_capital) ** (1.0 / max(years, 0.1))) - 1.0) * 100.0 if final_bench > 0 else -100.0
        cagr_rounded = round(cagr_pct, 2)
        benchmark_cagr_rounded = round(benchmark_cagr_pct, 2)
        alpha_cagr_rounded = round(cagr_rounded - benchmark_cagr_rounded, 2)
        total_return_rounded = round(total_return_pct, 2)
        benchmark_return_rounded = round(benchmark_return_pct, 2)
        alpha_total_rounded = round(total_return_rounded - benchmark_return_rounded, 2)
        alpha_pct = alpha_cagr_rounded

        # Daily returns series
        daily_navs = [pt["nav"] for pt in equity_curve]
        daily_returns = np.diff(daily_navs) / daily_navs[:-1] if len(daily_navs) > 1 else np.array([0.0])

        ann_volatility_pct = float(np.std(daily_returns) * math.sqrt(252.0) * 100.0) if len(daily_returns) > 1 else 0.0

        rf_daily = RISK_FREE_RATE_ANNUAL / 252.0
        excess_daily_returns = daily_returns - rf_daily

        # Sharpe Ratio
        if len(daily_returns) > 1 and np.std(daily_returns) > 1e-6:
            sharpe_ratio = float((np.mean(excess_daily_returns) / np.std(daily_returns)) * math.sqrt(252.0))
        else:
            sharpe_ratio = 0.0

        # Sortino Ratio
        downside_returns = excess_daily_returns[excess_daily_returns < 0]
        if len(downside_returns) > 0 and np.std(downside_returns) > 1e-6:
            downside_std = float(np.sqrt(np.mean(downside_returns ** 2)) * math.sqrt(252.0))
            sortino_ratio = float((cagr_pct / 100.0 - RISK_FREE_RATE_ANNUAL) / (downside_std if downside_std > 0 else 1.0))
        else:
            sortino_ratio = sharpe_ratio

        # Calmar Ratio
        calmar_ratio = float(cagr_pct / max(max_drawdown, 0.01))

        # Win Rate
        positive_days = int(np.sum(daily_returns > 0))
        win_rate_pct = float((positive_days / len(daily_returns)) * 100.0) if len(daily_returns) > 0 else 0.0

        # Friction Drag
        friction_drag_bps = float((total_friction_paid / initial_capital) * 10000.0)

        summary_metrics = {
            "initial_capital": round(initial_capital, 2),
            "final_nav": round(final_nav, 2),
            "total_return_pct": total_return_rounded,
            "benchmark_return_pct": benchmark_return_rounded,
            "alpha_pct": alpha_cagr_rounded,
            "alpha_cagr_pct": alpha_cagr_rounded,
            "alpha_total_pct": alpha_total_rounded,
            "cagr_pct": cagr_rounded,
            "benchmark_cagr_pct": benchmark_cagr_rounded,
            "annualized_volatility_pct": round(ann_volatility_pct, 2),
            "sharpe_ratio": round(sharpe_ratio, 2),
            "sortino_ratio": round(sortino_ratio, 2),
            "max_drawdown_pct": round(max_drawdown, 2),
            "calmar_ratio": round(calmar_ratio, 2),
            "win_rate_pct": round(win_rate_pct, 2),
            "total_rebalances": total_rebalances,
            "total_trades": total_trades,
            "total_friction_paid": round(total_friction_paid, 2),
            "friction_drag_bps": round(friction_drag_bps, 2),
            "cash_yield_earned": round(total_cash_yield_earned, 2),
            "total_dividends_received": round(total_dividends_received, 2),
            "hysteresis_buffer": hysteresis_buffer,
            "enable_dynamic_cash": enable_dynamic_cash,
            "cash_hurdle_rate": cash_hurdle_rate,
            "start_date": eff_start,
            "end_date": eff_end,
            "trading_sessions": num_sessions,
            "strategy_mode": strategy_mode,
            "top_n": top_n,
            "rebalance_cadence": cadence,
            "rebalance_every_n_days": cadence
        }

        logger.info(
            f"Backtest {strategy_mode} Complete: "
            f"Return={total_return_pct:.2f}% (Bench={benchmark_return_pct:.2f}%, Alpha={alpha_pct:.2f}%), "
            f"Sharpe={sharpe_ratio:.2f}, MDD={max_drawdown:.2f}%, Friction=₹{total_friction_paid:,.2f}"
        )

        return {
            "summary_metrics": summary_metrics,
            "equity_curve": equity_curve,
            "rebalance_log": rebalance_log
        }
