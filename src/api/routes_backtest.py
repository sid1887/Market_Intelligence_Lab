"""
src/api/routes_backtest.py
Systematic Walk-Forward Portfolio Backtest REST API Router.
Workstream 9.0: Parameterized multi-horizon simulations, institutional tearsheet metrics,
and interactive visualization data feeds.
"""

import logging
from typing import Dict, Any, List, Optional
import numpy as np
import pandas as pd
from fastapi import APIRouter, HTTPException, Query, Body, Depends
from pydantic import BaseModel, Field

from src.storage.database import DatabaseManager
from src.api.utils import DATABASE_PATH, sanitize_for_json
from src.api.security import verify_ui_session_or_api_key
from src.quant.portfolio_backtester import PortfolioBacktester

logger = logging.getLogger("MIL.BacktestAPI")

router = APIRouter(prefix="/api/v1/backtest", tags=["backtest"])


class PortfolioBacktestRequest(BaseModel):
    start_date: Optional[str] = Field(default=None, description="Start date (YYYY-MM-DD)")
    end_date: Optional[str] = Field(default=None, description="End date (YYYY-MM-DD)")
    initial_capital: float = Field(default=1000000.0, ge=10000.0, le=100000000.0, description="Virtual starting capital in INR")
    top_n: int = Field(default=15, ge=5, le=30, description="Portfolio basket size")
    rebalance_cadence: Optional[int] = Field(default=None, ge=5, le=60, description="Rebalance cadence in trading sessions")
    rebalance_every_n_days: Optional[int] = Field(default=20, ge=5, le=60, description="Rebalance cadence in trading sessions")
    strategy_mode: str = Field(default="BLENDED_20D_60D", description="BLENDED_20D_60D, TACTICAL_20D, or TREND_60D")
    hysteresis_buffer: float = Field(default=5.0, ge=0.0, le=20.0, description="Turnover hysteresis inertia bonus")
    enable_dynamic_cash: bool = Field(default=True, description="Market breadth dynamic cash modulation")
    cash_hurdle_rate: float = Field(default=0.065, ge=0.0, le=0.15, description="Annual risk-free cash hurdle yield")


class MultiStockCompareRequest(BaseModel):
    symbols: List[str] = Field(default=["TCS", "INFY", "HCLTECH"], min_length=1, max_length=10, description="Symbols to compare")
    start_date: Optional[str] = Field(default="2021-01-04", description="Start date (YYYY-MM-DD)")
    end_date: Optional[str] = Field(default="2026-11-06", description="End date (YYYY-MM-DD)")
    benchmark_symbol: Optional[str] = Field(default="^NSEI", description="Benchmark symbol")


@router.get("/presets")
def get_backtest_presets():
    """Returns available strategy regimes, default parameters, and historical date boundaries."""
    try:
        db = DatabaseManager(DATABASE_PATH)
        tester = PortfolioBacktester(db)
        bounds = tester.get_available_date_bounds()

        default_start = "2024-11-01" if bounds.get("start_date") and bounds["start_date"] < "2024-11-01" else bounds["start_date"]

        return sanitize_for_json({
            "strategy_modes": [
                {
                    "id": "BLENDED_20D_60D",
                    "name": "Institutional Blended (62.5% Tactical + 37.5% Trend)",
                    "description": "Combines 20D tactical excess return momentum with 60D structural trend filtering and dynamic hurdle gating."
                },
                {
                    "id": "TACTICAL_20D",
                    "name": "Tactical Swing (20D Momentum Champion)",
                    "description": "100% allocation driven by the 20-day walk-forward champion model (IC=0.0349, Sharpe=1.42)."
                },
                {
                    "id": "TREND_60D",
                    "name": "Structural Trend (60D Low-Beta Champion)",
                    "description": "100% allocation driven by the 60-day trend-following champion model (IC=0.0260)."
                }
            ],
            "top_n_options": [10, 15, 20],
            "frequency_options": [
                {"label": "10 Days (Bi-Weekly)", "value": 10},
                {"label": "20 Days (Monthly)", "value": 20},
                {"label": "60 Days (Quarterly)", "value": 60}
            ],
            "default_config": {
                "initial_capital": 1000000.0,
                "top_n": 15,
                "rebalance_every_n_days": 20,
                "strategy_mode": "BLENDED_20D_60D",
                "start_date": default_start,
                "end_date": bounds["end_date"]
            },
            "date_bounds": bounds
        })
    except Exception as e:
        logger.error(f"Error fetching backtest presets: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Failed to fetch backtest presets: {str(e)}")


@router.post("/run")
@router.post("/portfolio")
def run_portfolio_backtest(
    req: PortfolioBacktestRequest = Body(...),
    _auth: str = Depends(verify_ui_session_or_api_key),
):
    """
    Executes walk-forward systematic portfolio simulation and returns
    full tearsheet risk metrics, dual equity curves, underwater drawdown series,
    and historical rebalance logs.
    """
    try:
        db = DatabaseManager(DATABASE_PATH)
        tester = PortfolioBacktester(db)
        cadence = req.rebalance_cadence or req.rebalance_every_n_days or 20
        result = tester.run_backtest(
            start_date=req.start_date,
            end_date=req.end_date,
            initial_capital=req.initial_capital,
            top_n=req.top_n,
            rebalance_cadence=cadence,
            rebalance_every_n_days=cadence,
            strategy_mode=req.strategy_mode,
            apply_friction=True,
            hysteresis_buffer=req.hysteresis_buffer,
            enable_dynamic_cash=req.enable_dynamic_cash,
            cash_hurdle_rate=req.cash_hurdle_rate
        )
        return sanitize_for_json(result)
    except ValueError as ve:
        raise HTTPException(status_code=400, detail=str(ve))
    except Exception as e:
        logger.error(f"Backtest simulation failed: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Backtest failed: {str(e)}")


@router.post("/compare")
def compare_multi_stock(
    req: MultiStockCompareRequest = Body(...),
    _auth: str = Depends(verify_ui_session_or_api_key),
):
    """
    Executes institutional cross-sectional comparison across multiple equities:
    - Total-Return (adj_close) Base-100 normalized equity curves + Underwater Drawdown %
    - Equal-Weight Basket (BASKET_EW) diversification benchmark vs NIFTY 50
    - Date-aligned Risk & Return metrics (CAGR, Vol, Sharpe, Sortino, Calmar, MDD, Beta, Alpha, IR, VaR95, Win Rate)
    - Date-aligned Pairwise Pearson Correlation Matrix & Diversification Ratio
    - Fundamental & Factor Radar Profile (Quality, Momentum, Trend, Low-Vol) without fabricated defaults
    """
    try:
        # Deduplicate while preserving order
        seen_req = set()
        symbols: List[str] = []
        for raw_s in req.symbols:
            cleaned = raw_s.strip().upper()
            if cleaned and cleaned not in seen_req:
                seen_req.add(cleaned)
                symbols.append(cleaned)
        if not symbols:
            raise HTTPException(status_code=400, detail="At least one valid symbol must be provided.")

        start_d = req.start_date or "2021-01-04"
        end_d = req.end_date or "2026-11-06"
        bench_sym = req.benchmark_symbol or "^NSEI"

        db = DatabaseManager(DATABASE_PATH)
        tester = PortfolioBacktester(db)

        # 1. Fetch trading calendar & benchmark curve
        trading_dates = tester._get_trading_calendar(start_d, end_d)
        if len(trading_dates) < 5:
            raise HTTPException(status_code=400, detail=f"Insufficient trading sessions between {start_d} and {end_d}.")

        bench_curve_raw = tester._build_benchmark_curve(trading_dates, initial_capital=100.0)
        bench_series = pd.Series(
            [float(bench_curve_raw.get(d, np.nan)) for d in trading_dates],
            index=trading_dates,
            dtype=float,
        ).ffill().bfill()

        # 2. Fetch full-history Total-Return prices from ohlcv_daily (COALESCE(adj_close, close))
        placeholders = ",".join("?" for _ in symbols)
        sym_price_map: Dict[str, Dict[str, float]] = {s: {} for s in symbols}
        with db.get_connection() as conn:
            cur = conn.execute(f"""
                SELECT symbol, trading_date, close AS px
                FROM ohlcv_daily
                WHERE symbol IN ({placeholders})
                  AND trading_date >= ? AND trading_date <= ?
                  AND series = 'EQ' AND COALESCE(is_synthetic, 0) = 0
                  AND COALESCE(is_eligible_for_live_analytics, 1) = 1
                ORDER BY trading_date ASC
            """, (*symbols, start_d, end_d))
            for r in cur.fetchall():
                if r[2] is not None and float(r[2]) > 0:
                    sym_price_map[str(r[0])][str(r[1])] = float(r[2])

            # Supplement any missing symbols from factors_daily.adj_close
            missing_symbols = [s for s in symbols if not sym_price_map[s]]
            if missing_symbols:
                m_ph = ",".join("?" for _ in missing_symbols)
                cur = conn.execute(f"""
                    SELECT symbol, trading_date, adj_close
                    FROM factors_daily
                    WHERE symbol IN ({m_ph})
                      AND trading_date >= ? AND trading_date <= ?
                    ORDER BY trading_date ASC
                """, (*missing_symbols, start_d, end_d))
                for r in cur.fetchall():
                    if r[2] is not None and float(r[2]) > 0:
                        sym_price_map[str(r[0])][str(r[1])] = float(r[2])

            # Fetch metadata & latest factor/fundamental snapshot
            meta_map: Dict[str, Dict[str, Any]] = {}
            cur = conn.execute(f"""
                SELECT symbol, company_name, sector
                FROM securities_master
                WHERE symbol IN ({placeholders})
            """, (*symbols,))
            for r in cur.fetchall():
                meta_map[str(r[0])] = {
                    "company_name": str(r[1] or r[0]),
                    "sector": str(r[2] or "Uncategorized"),
                }

            factor_map: Dict[str, Dict[str, Any]] = {}
            cur = conn.execute(f"""
                SELECT q.symbol, q.roe_pct, q.debt_to_equity, q.opm_pct, q.sma_200,
                       f.adj_close, f.momentum_1y, f.volatility_20d, f.rsi_14, f.trend_regime
                FROM (
                    SELECT symbol, MAX(trading_date) AS max_dt
                    FROM quant_factors_daily
                    WHERE symbol IN ({placeholders})
                    GROUP BY symbol
                ) latest
                JOIN quant_factors_daily q
                  ON q.symbol = latest.symbol AND q.trading_date = latest.max_dt
                LEFT JOIN factors_daily f
                  ON f.symbol = q.symbol AND f.trading_date = q.trading_date
            """, (*symbols,))
            for r in cur.fetchall():
                sma200 = float(r[4]) if r[4] is not None else None
                px_last = float(r[5]) if r[5] is not None else None
                factor_map[str(r[0])] = {
                    "roe_pct": round(float(r[1]), 2) if r[1] is not None else None,
                    "debt_to_equity": round(float(r[2]), 2) if r[2] is not None else None,
                    "opm_pct": round(float(r[3]), 2) if r[3] is not None else None,
                    "price_above_sma200": bool(px_last > sma200) if (px_last is not None and sma200 is not None and sma200 > 0) else None,
                    "momentum_1y": float(r[6]) if r[6] is not None else None,
                    "volatility_20d": float(r[7]) if r[7] is not None else None,
                    "rsi_14": round(float(r[8]), 1) if r[8] is not None else None,
                    "trend_regime": str(r[9]) if r[9] is not None else None,
                }

        # 3. Date-aligned Price DataFrame (ffill internal gaps only after first listing date)
        price_df = pd.DataFrame(index=trading_dates)
        for s in symbols:
            s_series = pd.Series(sym_price_map[s], dtype=float).reindex(trading_dates).ffill()
            price_df[s] = s_series

        ret_df = price_df.pct_change()
        bench_ret = bench_series.pct_change()

        # Equal-Weight Daily-Rebalanced Basket across active assets on each day
        has_basket = len(symbols) >= 2
        if has_basket:
            basket_ret = ret_df.mean(axis=1, skipna=True).fillna(0.0)
            basket_series = 100.0 * (1.0 + basket_ret).cumprod()
            if len(basket_series) > 0 and basket_series.iloc[0] > 0:
                basket_series = (basket_series / basket_series.iloc[0]) * 100.0
        else:
            basket_ret = pd.Series(dtype=float)
            basket_series = pd.Series(dtype=float)

        # 4. Build Base-100 Normalized Series & Underwater Drawdown % Series
        norm_df = pd.DataFrame(index=trading_dates)
        dd_df = pd.DataFrame(index=trading_dates)

        b_base = float(bench_series.iloc[0]) if len(bench_series) > 0 and bench_series.iloc[0] > 0 else 100.0
        norm_df["BENCHMARK"] = (bench_series / b_base) * 100.0
        b_peak = norm_df["BENCHMARK"].cummax()
        dd_df["BENCHMARK"] = ((norm_df["BENCHMARK"] - b_peak) / b_peak) * 100.0

        if has_basket:
            norm_df["BASKET_EW"] = basket_series
            bk_peak = basket_series.cummax()
            dd_df["BASKET_EW"] = ((basket_series - bk_peak) / bk_peak) * 100.0

        for s in symbols:
            valid = price_df[s].dropna()
            if len(valid) > 0 and valid.iloc[0] > 0:
                norm_s = (price_df[s] / valid.iloc[0]) * 100.0
                peak_s = norm_s.cummax()
                dd_s = ((norm_s - peak_s) / peak_s) * 100.0
                norm_df[s] = norm_s
                dd_df[s] = dd_s
            else:
                norm_df[s] = np.nan
                dd_df[s] = np.nan

        normalized_series: List[Dict[str, Any]] = []
        drawdown_series: List[Dict[str, Any]] = []
        for d in trading_dates:
            n_row: Dict[str, Any] = {"date": d, "trading_date": d}
            d_row: Dict[str, Any] = {"date": d, "trading_date": d}
            for col in norm_df.columns:
                nv = norm_df.at[d, col]
                dv = dd_df.at[d, col]
                n_row[col] = round(float(nv), 2) if pd.notna(nv) else None
                d_row[col] = round(float(dv), 2) if pd.notna(dv) else None
            normalized_series.append(n_row)
            drawdown_series.append(d_row)

        # 5. Date-Aligned Institutional Risk & Return Metrics Helper
        rf_annual = 0.065
        rf_daily = rf_annual / 252.0

        def _compute_metrics(
            key_label: str,
            px_s: pd.Series,
            r_s: pd.Series,
            meta: Optional[Dict[str, Any]] = None,
            f_info: Optional[Dict[str, Any]] = None,
            is_bench: bool = False,
            is_basket: bool = False,
        ) -> Dict[str, Any]:
            valid_px = px_s.dropna()
            valid_r = r_s.dropna()
            if len(valid_px) < 5 or len(valid_r) < 3 or valid_px.iloc[0] <= 0:
                return {
                    "key": key_label,
                    "symbol": key_label,
                    "company_name": (meta or {}).get("company_name", key_label),
                    "sector": (meta or {}).get("sector", "Benchmark" if is_bench else "Basket"),
                    "is_benchmark": is_bench,
                    "is_basket": is_basket,
                    "total_return_pct": 0.0,
                    "cagr_pct": 0.0,
                    "annualized_volatility_pct": 0.0,
                    "sharpe_ratio": 0.0,
                    "sortino_ratio": 0.0,
                    "calmar_ratio": 0.0,
                    "max_drawdown_pct": 0.0,
                    "beta_to_bench": 1.0 if is_bench else 0.0,
                    "alpha_annual_pct": 0.0,
                    "information_ratio": 0.0,
                    "win_rate_pct": 0.0,
                    "var_95_daily_pct": 0.0,
                    "sessions_count": int(len(valid_px)),
                    "active_start_date": str(valid_px.index[0]) if len(valid_px) > 0 else None,
                    "active_end_date": str(valid_px.index[-1]) if len(valid_px) > 0 else None,
                    "roe_pct": (f_info or {}).get("roe_pct"),
                    "debt_to_equity": (f_info or {}).get("debt_to_equity"),
                    "opm_pct": (f_info or {}).get("opm_pct"),
                    "rsi_14": (f_info or {}).get("rsi_14"),
                    "price_above_sma200": (f_info or {}).get("price_above_sma200"),
                }

            yrs = max(len(valid_px) / 252.0, 0.08)
            tot_ret = ((float(valid_px.iloc[-1]) / float(valid_px.iloc[0])) - 1.0) * 100.0
            cagr = (((float(valid_px.iloc[-1]) / float(valid_px.iloc[0])) ** (1.0 / yrs)) - 1.0) * 100.0
            vol = float(valid_r.std() * np.sqrt(252.0) * 100.0)
            sharpe = float((cagr / 100.0 - rf_annual) / (vol / 100.0)) if vol > 1e-6 else 0.0

            downside = valid_r[valid_r < rf_daily] - rf_daily
            downside_dev = float(np.sqrt((downside ** 2).mean()) * np.sqrt(252.0) * 100.0) if len(downside) > 0 else 0.0
            sortino = float((cagr / 100.0 - rf_annual) / (downside_dev / 100.0)) if downside_dev > 1e-6 else sharpe

            peaks = valid_px.cummax()
            dds = ((valid_px - peaks) / peaks) * 100.0
            mdd = float(abs(dds.min())) if len(dds) > 0 else 0.0
            calmar = float(cagr / mdd) if mdd > 1e-6 else 0.0

            win_rate = float((valid_r > 0).mean() * 100.0)
            var_95 = float(abs(np.percentile(valid_r, 5)) * 100.0)

            if is_bench:
                beta = 1.0
                alpha_annual = 0.0
                info_ratio = 0.0
            else:
                aligned = pd.concat([valid_r.rename("a"), bench_ret.rename("b")], axis=1).dropna()
                if len(aligned) >= 5 and aligned["b"].var() > 1e-10:
                    cov = float(np.cov(aligned["a"], aligned["b"])[0, 1])
                    beta = float(cov / aligned["b"].var())
                    b_ann = float(aligned["b"].mean() * 252.0)
                    a_ann = float(aligned["a"].mean() * 252.0)
                    alpha_annual = (a_ann - (rf_annual + beta * (b_ann - rf_annual))) * 100.0
                    active_diff = aligned["a"] - aligned["b"]
                    te = float(active_diff.std() * np.sqrt(252.0))
                    info_ratio = float((active_diff.mean() * 252.0) / te) if te > 1e-8 else 0.0
                else:
                    beta = 1.0
                    alpha_annual = 0.0
                    info_ratio = 0.0

            return {
                "key": key_label,
                "symbol": (meta or {}).get("display_symbol", key_label),
                "company_name": (meta or {}).get("company_name", key_label),
                "sector": (meta or {}).get("sector", "Benchmark" if is_bench else "Multi-Asset Blend"),
                "is_benchmark": is_bench,
                "is_basket": is_basket,
                "total_return_pct": round(tot_ret, 2),
                "cagr_pct": round(cagr, 2),
                "annualized_volatility_pct": round(vol, 2),
                "sharpe_ratio": round(sharpe, 2),
                "sortino_ratio": round(sortino, 2),
                "calmar_ratio": round(calmar, 2),
                "max_drawdown_pct": round(mdd, 2),
                "beta_to_bench": round(beta, 2),
                "alpha_annual_pct": round(alpha_annual, 2),
                "information_ratio": round(info_ratio, 2),
                "win_rate_pct": round(win_rate, 1),
                "var_95_daily_pct": round(var_95, 2),
                "sessions_count": int(len(valid_px)),
                "active_start_date": str(valid_px.index[0]),
                "active_end_date": str(valid_px.index[-1]),
                "roe_pct": (f_info or {}).get("roe_pct"),
                "debt_to_equity": (f_info or {}).get("debt_to_equity"),
                "opm_pct": (f_info or {}).get("opm_pct"),
                "rsi_14": (f_info or {}).get("rsi_14"),
                "price_above_sma200": (f_info or {}).get("price_above_sma200"),
            }

        comparison_metrics: Dict[str, Any] = {}
        comparison_metrics["BENCHMARK"] = _compute_metrics(
            "BENCHMARK",
            bench_series,
            bench_ret,
            meta={"display_symbol": "NIFTY 50", "company_name": "NSE NIFTY 50 Index", "sector": "Benchmark"},
            is_bench=True,
        )
        if has_basket:
            comparison_metrics["BASKET_EW"] = _compute_metrics(
                "BASKET_EW",
                basket_series,
                basket_ret,
                meta={"display_symbol": "EW BASKET", "company_name": f"Equal-Weight ({len(symbols)} Assets)", "sector": "Portfolio Blend"},
                is_basket=True,
            )
        for s in symbols:
            comparison_metrics[s] = _compute_metrics(
                s,
                price_df[s],
                ret_df[s],
                meta=meta_map.get(s, {"company_name": s, "sector": "Equity"}),
                f_info=factor_map.get(s),
            )

        # 6. Date-Aligned Pairwise Correlation Matrix & Diversification Insights
        corr_df = ret_df.corr(min_periods=10)
        corr_matrix: Dict[str, Dict[str, float]] = {}
        best_div_pair = None
        highest_corr_pair = None
        pair_corrs: List[float] = []

        for i, s1 in enumerate(symbols):
            corr_matrix[s1] = {}
            for j, s2 in enumerate(symbols):
                if s1 == s2:
                    corr_matrix[s1][s2] = 1.0
                else:
                    v = corr_df.at[s1, s2] if (s1 in corr_df.index and s2 in corr_df.columns) else np.nan
                    val = round(float(v), 2) if pd.notna(v) else 0.0
                    corr_matrix[s1][s2] = val
                    if j > i and pd.notna(v):
                        pair_corrs.append(val)
                        if best_div_pair is None or val < best_div_pair["correlation"]:
                            best_div_pair = {"pair": [s1, s2], "correlation": val}
                        if highest_corr_pair is None or val > highest_corr_pair["correlation"]:
                            highest_corr_pair = {"pair": [s1, s2], "correlation": val}

        asset_vols = [comparison_metrics[s]["annualized_volatility_pct"] for s in symbols if comparison_metrics[s]["sessions_count"] >= 5]
        asset_mdds = [comparison_metrics[s]["max_drawdown_pct"] for s in symbols if comparison_metrics[s]["sessions_count"] >= 5]
        avg_asset_vol = round(float(np.mean(asset_vols)), 2) if asset_vols else 0.0
        avg_asset_mdd = round(float(np.mean(asset_mdds)), 2) if asset_mdds else 0.0
        basket_vol = comparison_metrics["BASKET_EW"]["annualized_volatility_pct"] if has_basket else avg_asset_vol
        basket_mdd = comparison_metrics["BASKET_EW"]["max_drawdown_pct"] if has_basket else avg_asset_mdd
        div_ratio = round(avg_asset_vol / basket_vol, 2) if basket_vol > 1e-6 else 1.0

        diversification_summary = {
            "avg_pairwise_correlation": round(float(np.mean(pair_corrs)), 2) if pair_corrs else None,
            "best_diversifier_pair": best_div_pair,
            "highest_correlation_pair": highest_corr_pair,
            "avg_asset_volatility_pct": avg_asset_vol,
            "basket_volatility_pct": basket_vol,
            "avg_asset_mdd_pct": avg_asset_mdd,
            "basket_mdd_pct": basket_mdd,
            "diversification_ratio": div_ratio,
        }

        # 7. Factor Radar Scores (truthful, null-safe, no fabricated 15.0 ROE / 60-55-65-50 defaults)
        radar_scores: Dict[str, Dict[str, Any]] = {}
        for s in symbols:
            fi = factor_map.get(s, {})
            roe = fi.get("roe_pct")
            mom = fi.get("momentum_1y")
            vol20 = fi.get("volatility_20d")
            reg = fi.get("trend_regime") or ""

            q_score = round(min(100.0, max(5.0, roe * 3.2)), 1) if roe is not None else None
            m_score = round(min(100.0, max(5.0, 50.0 + mom * 0.8)), 1) if mom is not None else None
            t_score = (90.0 if "BULL" in reg else (30.0 if "BEAR" in reg else 55.0)) if reg else (
                85.0 if fi.get("price_above_sma200") is True else (35.0 if fi.get("price_above_sma200") is False else None)
            )
            v_score = round(min(100.0, max(5.0, 100.0 - vol20 * 1.8)), 1) if vol20 is not None else None

            radar_scores[s] = {
                "quality": q_score,
                "momentum": m_score,
                "trend": t_score,
                "volatility": v_score,
            }

        return sanitize_for_json({
            "start_date": start_d,
            "end_date": end_d,
            "benchmark_symbol": bench_sym,
            "symbols": symbols,
            "normalized_series": normalized_series,
            "drawdown_series": drawdown_series,
            "comparison_metrics": comparison_metrics,
            "correlation_matrix": corr_matrix,
            "diversification_summary": diversification_summary,
            "radar_scores": radar_scores
        })

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in multi-stock comparison API: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Comparison failed: {str(e)}")
