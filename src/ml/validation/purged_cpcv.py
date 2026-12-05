"""
src/ml/validation/purged_cpcv.py
Purged-Embargoed Combinatorial Purged Cross-Validation (CPCV) Splitter
and Unbiased Block-Averaged Newey-West HAC Deflated Sharpe Ratio (DSR).
"""
from __future__ import annotations

import itertools
import math
from typing import Dict, Iterator, List, Sequence, Tuple

import numpy as np
import pandas as pd
from scipy.stats import norm


def purged_embargoed_cpcv_splits(
    unique_dates: Sequence[str],
    n_groups: int = 6,
    n_test_groups: int = 2,
    horizon_days: int = 20,
    embargo_sessions: int = 5,
) -> Iterator[Tuple[int, np.ndarray, np.ndarray, List[str]]]:
    """
    Yields (path_id, train_date_mask, test_date_mask, test_dates_sorted) over unique sorted trading dates.
    Enforces BOTH label-overlap purge BEFORE each test boundary AND embargo AFTER each test boundary.
    """
    dates = np.asarray(sorted(unique_dates))
    n = len(dates)
    bounds = np.array_split(np.arange(n), n_groups)

    for path_id, test_combo in enumerate(itertools.combinations(range(n_groups), n_test_groups)):
        test_idx = np.concatenate([bounds[g] for g in test_combo])
        test_mask = np.zeros(n, dtype=bool)
        test_mask[test_idx] = True

        # Purge: any train index within [test_start - horizon_days, test_end + embargo_sessions]
        train_mask = ~test_mask
        for g in test_combo:
            g_start = int(bounds[g][0])
            g_end = int(bounds[g][-1])
            purge_lo = max(0, g_start - horizon_days)
            embargo_hi = min(n - 1, g_end + embargo_sessions)
            train_mask[purge_lo : embargo_hi + 1] = False

        yield path_id, train_mask, test_mask, dates[test_mask].tolist()


def compute_newey_west_hac_dsr(
    cpcv_path_daily_returns: List[pd.Series],
    trial_sharpes: Sequence[float],
    n_trials_cumulative: int,
    periods_per_year: int = 252,
) -> Dict[str, float]:
    """
    Computes unbiased Deflated Sharpe Ratio:
      1. Averages OOS daily strategy returns by DISTINCT calendar date across all CPCV paths
         (eliminating C(N-1, k-1) overlapping-block count inflation).
      2. Estimates Sharpe std error with Lo (2002) autocorrelation HAC correction + skewness/kurtosis.
      3. Evaluates PSR against true cumulative multiple-testing hurdle SR* across M_cum trials.
    """
    if not cpcv_path_daily_returns:
        return {"dsr": 0.0, "daily_hac_sharpe": 0.0, "sr_star": 0.0, "t_effective": 0.0}

    combined = pd.concat(cpcv_path_daily_returns, axis=1)
    daily_oos = combined.mean(axis=1).dropna().sort_index()
    T = len(daily_oos)
    if T < 60:
        return {"dsr": 0.0, "daily_hac_sharpe": 0.0, "sr_star": 0.0, "t_effective": float(T)}

    r = daily_oos.to_numpy(dtype=np.float64)
    mu = float(np.mean(r))
    sigma = float(np.std(r, ddof=1))
    if sigma < 1e-12:
        return {"dsr": 0.0, "daily_hac_sharpe": 0.0, "sr_star": 0.0, "t_effective": float(T)}

    sr_daily = mu / sigma
    sr_ann = sr_daily * math.sqrt(periods_per_year)

    z = (r - mu) / sigma
    skew = float(np.mean(z ** 3))
    kurt = float(np.mean(z ** 4))

    max_lag = max(1, int(T ** (1.0 / 3.0)))
    acf_adj = 1.0
    for q in range(1, max_lag + 1):
        rho_q = float(np.corrcoef(r[:-q], r[q:])[0, 1]) if T > q + 2 else 0.0
        if np.isfinite(rho_q):
            acf_adj += 2.0 * (1.0 - q / (max_lag + 1.0)) * rho_q
    acf_adj = max(1.0, acf_adj)

    var_sr_daily = (
        (1.0 + 0.5 * (sr_daily ** 2) - skew * sr_daily + ((kurt - 3.0) / 4.0) * (sr_daily ** 2))
        / float(T - 1)
    ) * acf_adj
    std_sr_ann = math.sqrt(max(var_sr_daily, 1e-12)) * math.sqrt(periods_per_year)

    trials_arr = np.asarray(trial_sharpes, dtype=np.float64)
    v_trials = float(np.var(trials_arr, ddof=1)) if len(trials_arr) > 1 else (std_sr_ann ** 2)
    M = max(2, int(n_trials_cumulative))
    gamma_em = 0.5772156649015329
    sr_star = math.sqrt(max(v_trials, 1e-12)) * (
        (1.0 - gamma_em) * norm.ppf(1.0 - 1.0 / M) + gamma_em * norm.ppf(1.0 - 1.0 / (M * math.e))
    )

    dsr = float(norm.cdf((sr_ann - sr_star) / max(std_sr_ann, 1e-9)))
    return {
        "dsr": round(dsr, 6),
        "daily_hac_sharpe": round(sr_ann, 4),
        "sr_star": round(sr_star, 4),
        "std_sr_ann": round(std_sr_ann, 4),
        "skewness": round(skew, 4),
        "kurtosis": round(kurt, 4),
        "hac_acf_multiplier": round(acf_adj, 4),
        "t_effective": float(T),
    }
