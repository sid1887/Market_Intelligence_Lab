"""
src/quant/backtest_analytics.py
Feature 4: Rolling 60D Sharpe & Alpha, Monthly Return Heatmap, and Bootstrap Monte Carlo Cone.
"""
from __future__ import annotations

from typing import Any, Dict, List
import numpy as np
import pandas as pd


def compute_rolling_sharpe_alpha(
    equity_curve: List[Dict[str, Any]],
    window: int = 60,
    rf_annual: float = 0.065,
) -> List[Dict[str, Any]]:
    if len(equity_curve) < window + 2:
        return []
    df = pd.DataFrame(equity_curve).sort_values("trading_date").reset_index(drop=True)
    p_ret = df["portfolio_value"].astype(float).pct_change().fillna(0.0)
    b_ret = df["benchmark_value"].astype(float).pct_change().fillna(0.0)
    daily_rf = rf_annual / 252.0

    excess = p_ret - daily_rf
    roll_mean = excess.rolling(window).mean()
    roll_std = excess.rolling(window).std(ddof=1)
    roll_sharpe = (roll_mean / roll_std.replace(0.0, np.nan)) * np.sqrt(252.0)
    roll_alpha_ann = (p_ret - b_ret).rolling(window).mean() * 252.0 * 100.0

    out: List[Dict[str, Any]] = []
    for i in range(window, len(df)):
        s_val = roll_sharpe.iloc[i]
        a_val = roll_alpha_ann.iloc[i]
        out.append(
            {
                "trading_date": str(df["trading_date"].iloc[i])[:10],
                "rolling_sharpe": round(float(s_val), 3) if pd.notna(s_val) else 0.0,
                "rolling_alpha_ann_pct": round(float(a_val), 2) if pd.notna(a_val) else 0.0,
            }
        )
    return out


def compute_monthly_returns_heatmap(equity_curve: List[Dict[str, Any]]) -> Dict[str, Dict[str, float]]:
    if len(equity_curve) < 2:
        return {}
    df = pd.DataFrame(equity_curve)
    df["dt"] = pd.to_datetime(df["trading_date"])
    df = df.sort_values("dt")
    df["ym"] = df["dt"].dt.to_period("M")

    monthly_last = df.groupby("ym")["portfolio_value"].last()
    monthly_ret = monthly_last.pct_change().dropna()
    heatmap: Dict[str, Dict[str, float]] = {}
    for period, r in monthly_ret.items():
        yr = str(period.year)
        mo = f"{period.month:02d}"
        heatmap.setdefault(yr, {})[mo] = round(float(r) * 100.0, 2)
    return heatmap


def compute_monte_carlo_cone(
    equity_curve: List[Dict[str, Any]],
    horizon_days: int = 126,
    n_paths: int = 1000,
    seed: int = 42,
) -> Dict[str, Any]:
    if len(equity_curve) < 20:
        return {"horizon_days": horizon_days, "percentiles": []}
    df = pd.DataFrame(equity_curve).sort_values("trading_date")
    rets = df["portfolio_value"].astype(float).pct_change().dropna().to_numpy(dtype=np.float64)
    start_nav = float(df["portfolio_value"].iloc[-1])

    rng = np.random.default_rng(seed)
    idx = rng.integers(0, len(rets), size=(n_paths, horizon_days))
    sim_rets = rets[idx]
    paths = start_nav * np.cumprod(1.0 + sim_rets, axis=1)

    p05 = np.percentile(paths, 5, axis=0)
    p25 = np.percentile(paths, 25, axis=0)
    p50 = np.percentile(paths, 50, axis=0)
    p75 = np.percentile(paths, 75, axis=0)
    p95 = np.percentile(paths, 95, axis=0)

    points = [
        {
            "day": int(d + 1),
            "p05": round(float(p05[d]), 2),
            "p25": round(float(p25[d]), 2),
            "p50": round(float(p50[d]), 2),
            "p75": round(float(p75[d]), 2),
            "p95": round(float(p95[d]), 2),
        }
        for d in range(horizon_days)
    ]
    return {"start_nav": round(start_nav, 2), "horizon_days": horizon_days, "n_paths": n_paths, "percentiles": points}
