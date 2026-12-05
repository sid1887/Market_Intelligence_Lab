"""
src/quant/conformal_aci.py
Session-Clustered Adaptive Conformal Inference (ACI) & Non-Crossing Horizon Quantiles.
Eliminates cross-sectional row-flattening bias, survivorship head(200) bias,
and inverted horizon quantiles (enforces Q(5D) <= Q(10D) <= Q(20D) <= Q(60D)).
"""
from __future__ import annotations

from typing import Dict, List
import numpy as np
import pandas as pd


def calibrate_session_clustered_conformal(
    oof_df: pd.DataFrame,
    horizons: List[int] = [5, 10, 20, 60],
    target_coverage_80: float = 0.80,
    target_coverage_95: float = 0.95,
    session_decay_lambda: float = 0.996,
    rolling_sessions_eval: int = 60,
    aci_gamma: float = 0.04,
) -> Dict[str, object]:
    """
    Session-indexed Adaptive Conformal Inference:
      oof_df cols: [trading_date, regime, horizon_days, y_true_adj, y_pred_alpha, vol_daily_garch]
      - Weights decay by DISTINCT session age d_T - d_t (never flat row index).
      - Normalizes residual s = |y_true - y_pred| / max(vol_daily * sqrt(H), 0.005).
      - Evaluates empirical coverage averaged per trading date over trailing 60 distinct sessions.
      - Enforces non-crossing monotonic bounds Q(5D) <= Q(10D) <= Q(20D) <= Q(60D) per regime.
    """
    if oof_df.empty:
        return {"global_drift_status": "CONFORMAL_EMPTY", "drift_cells": [], "cells": {}}

    unique_dates = sorted(oof_df["trading_date"].unique())
    date_to_age = {d: (len(unique_dates) - 1 - i) for i, d in enumerate(unique_dates)}

    cells: Dict[str, Dict[int, Dict[str, float]]] = {}
    drift_alerts: List[str] = []

    for regime, reg_df in oof_df.groupby("regime"):
        cells[str(regime)] = {}
        prev_q80, prev_q95 = 0.0, 0.0

        for h in sorted(horizons):
            sub = reg_df[reg_df["horizon_days"] == h].sort_values("trading_date").copy()
            if sub.empty:
                continue

            denom = np.maximum(sub["vol_daily_garch"].to_numpy(dtype=np.float64) * np.sqrt(h), 0.005)
            sub["score"] = np.abs(sub["y_true_adj"] - sub["y_pred_alpha"]) / denom

            # Session weight divided evenly by cross-sectional count N_t on date t
            sess_counts = sub.groupby("trading_date")["score"].transform("count")
            ages = sub["trading_date"].map(date_to_age).to_numpy(dtype=np.float64)
            raw_w = (session_decay_lambda ** ages) / np.maximum(sess_counts.to_numpy(dtype=np.float64), 1.0)
            weights = raw_w / np.sum(raw_w)

            order = np.argsort(sub["score"].to_numpy(dtype=np.float64))
            sorted_scores = sub["score"].to_numpy(dtype=np.float64)[order]
            cum_w = np.cumsum(weights[order])

            reg_dates = sorted(sub["trading_date"].unique())[-rolling_sessions_eval:]
            eval_sub = sub[sub["trading_date"].isin(reg_dates)]

            q80 = float(sorted_scores[min(len(sorted_scores) - 1, int(np.searchsorted(cum_w, target_coverage_80)))])
            q95 = float(sorted_scores[min(len(sorted_scores) - 1, int(np.searchsorted(cum_w, target_coverage_95)))])

            daily_cov_80 = eval_sub.groupby("trading_date").apply(
                lambda g: float(np.mean(g["score"] <= q80)), include_groups=False
            )
            emp_cov_80 = float(daily_cov_80.mean()) if not daily_cov_80.empty else target_coverage_80

            # Gibbs-Candes ACI online alpha adaptation if empirical coverage < 75%
            if emp_cov_80 < 0.75:
                adj_q_level = min(0.95, target_coverage_80 + aci_gamma * (target_coverage_80 - emp_cov_80) * 10.0)
                q80 = max(q80, float(sorted_scores[min(len(sorted_scores) - 1, int(np.searchsorted(cum_w, adj_q_level)))]))
                emp_cov_80 = float(
                    eval_sub.groupby("trading_date")
                    .apply(lambda g: float(np.mean(g["score"] <= q80)), include_groups=False)
                    .mean()
                )

            # Enforce non-crossing monotonic quantile expansion across horizon & 80% <= 95%
            q80 = max(q80, prev_q80)
            q95 = max(q95, prev_q95, q80 * 1.15)
            prev_q80, prev_q95 = q80, q95

            if emp_cov_80 < 0.72:
                drift_alerts.append(f"{regime}:{h}D coverage={emp_cov_80:.3f}")

            cells[str(regime)][h] = {
                "q_80": round(q80, 4),
                "q_95": round(q95, 4),
                "rolling_60_session_coverage": round(emp_cov_80, 4),
                "n_eval_sessions": len(reg_dates),
            }

    return {
        "global_drift_status": "CONFORMAL_HEALTHY" if not drift_alerts else "CONFORMAL_COVERAGE_DRIFT",
        "drift_cells": drift_alerts,
        "cells": cells,
    }
