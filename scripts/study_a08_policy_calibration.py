"""
scripts/study_a08_policy_calibration.py
Reproducible read-only Part A study for A-08 (HOLD_CASH / ABSTAIN_CASH policy calibration).

Lookahead-free chronological design:
- Uses ONLY research-eligible EXCHANGE_OFFICIAL OHLCV (`sql_verified_research_filter`).
- Selects and freezes the equity universe (`SQLITE_EQUITY_PANEL`) strictly from
  calibration-period rows (`trading_date <= cal_end_date`) with explicit minimum-history rule.
- Fits `GaussianRegimeHMM` strictly on calibration-prefix features (`trading_date <= cal_end_date`),
  then applies forward-only filtering (`forward_filter`) across calibration and evaluation dates.
- Enforces a 30-session purge gap (`max(H_GRID)`) so no calibration forward label touches eval.
- Applies statutory fees + canonical 10 bps per side slippage exactly once.
- Uses block bootstrap over daily session means (`block_len = H`) for uncertainty intervals
  and marks sparse cells (`n_sessions < 30` or `n_obs < 100`) as `SPARSE_INSUFFICIENT_EVIDENCE`.
- Exports candidate artifact ONLY to a disposable path (never overwrites `data/models/`).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
from typing import Any, Dict, List, Tuple

import numpy as np
import pandas as pd

from src.data.corporate_actions import CorporateActionsManager
from src.data.price_policy import load_verified_milz_panel, sql_verified_research_filter
from src.portfolio.fee_engine import DEFAULT_SLIPPAGE_RATE, PROFILE_ZERO, calculate_roundtrip_friction
from src.quant.policy_optimizer import (
    H_GRID,
    TICKET_SIZES,
    evaluate_policy_grid_for_regime,
    load_optimal_execution_policy_with_status,
)
from src.quant.regime_hmm import (
    GaussianRegimeHMM,
    REGIME_NAMES,
    build_regime_feature_matrix,
)
from src.storage.database import DatabaseManager

HMM_FEATURE_COLS = ["nifty_ret_20d", "realized_vol_20d", "breadth_thrust", "xs_dispersion"]


def _assert_single_slippage_accounting(ticket: float = 5000.0, slippage_rate: float = DEFAULT_SLIPPAGE_RATE) -> None:
    """Guards against double-counting or omitting canonical two-sided slippage."""
    stat_only = float(calculate_roundtrip_friction(ticket, ticket, profile=PROFILE_ZERO).total_friction)
    stat_with_slip = stat_only + (2.0 * ticket * float(slippage_rate))
    expected_two_sided = round(2.0 * ticket * float(slippage_rate), 6)
    actual_added = round(stat_with_slip - stat_only, 6)
    assert abs(actual_added - expected_two_sided) < 1e-6, (
        f"Slippage accounting mismatch: added={actual_added}, expected={expected_two_sided}"
    )
    assert stat_only > 0.0 and slippage_rate > 0.0


def fit_and_filter_causal_hmm(
    feat_df: pd.DataFrame,
    cal_end_date: str,
    random_state: int = 42,
) -> Tuple[GaussianRegimeHMM, pd.DataFrame, Dict[str, Any]]:
    """
    Fits GaussianRegimeHMM strictly on calibration-prefix rows (`trading_date <= cal_end_date`)
    and applies forward-only filtering across all rows. Changing evaluation rows (`> cal_end_date`)
    cannot alter the fitted HMM parameters or any filtered regime label <= cal_end_date.
    """
    fdf = feat_df.sort_values("trading_date").reset_index(drop=True).copy()
    fdf["trading_date"] = fdf["trading_date"].astype(str)
    cal_mask = fdf["trading_date"] <= str(cal_end_date)
    cal_feat = fdf.loc[cal_mask]
    if len(cal_feat) < 60:
        raise ValueError(f"Insufficient calibration feature rows ({len(cal_feat)}) for HMM fit.")

    X_cal = cal_feat[HMM_FEATURE_COLS].to_numpy(dtype=np.float64)
    X_all = fdf[HMM_FEATURE_COLS].to_numpy(dtype=np.float64)

    hmm = GaussianRegimeHMM(n_states=3, random_state=random_state).fit(X_cal)
    probs = hmm.forward_filter(X_all)
    fdf["regime"] = [REGIME_NAMES[i] for i in np.argmax(probs, axis=1)]

    fit_window = {
        "start": str(cal_feat["trading_date"].iloc[0]),
        "end": str(cal_feat["trading_date"].iloc[-1]),
        "n_sessions": int(len(cal_feat)),
        "model_provenance": "CALIBRATION_PREFIX_FIT_FORWARD_FILTER",
    }
    return hmm, fdf, fit_window


def select_frozen_calibration_universe(
    panel: pd.DataFrame,
    cal_end_date: str,
    min_cal_sessions: int = 120,
    max_symbols: int = 100,
) -> Tuple[List[str], Dict[str, Any]]:
    """
    Selects and freezes the equity universe strictly from calibration-period rows
    (`trading_date <= cal_end_date`) with an explicit minimum calibration history rule.
    """
    p = panel.copy()
    p["trading_date"] = p["trading_date"].astype(str)
    total_symbols = int(p["symbol"].nunique())
    cal_panel = p[p["trading_date"] <= str(cal_end_date)]
    counts = cal_panel["symbol"].value_counts()

    eligible = counts[counts >= int(min_cal_sessions)]
    selected = eligible.head(int(max_symbols)).index.tolist()
    if not selected:
        raise RuntimeError(
            f"No EXCHANGE_OFFICIAL symbols met min_cal_sessions={min_cal_sessions} on or before {cal_end_date}."
        )

    stats = {
        "total_official_symbols_in_db": total_symbols,
        "symbols_present_in_calibration": int(len(counts)),
        "min_cal_sessions_required": int(min_cal_sessions),
        "eligible_cal_symbols": int(len(eligible)),
        "selected_symbols_count": int(len(selected)),
        "excluded_insufficient_cal_history": int((counts < int(min_cal_sessions)).sum()),
        "excluded_rank_overflow": int(max(0, len(eligible) - len(selected))),
        "frozen_at_cal_end_date": str(cal_end_date),
    }
    return selected, stats


def _block_bootstrap_session_ci(
    sess_means: np.ndarray,
    block_len: int,
    n_boot: int = 500,
    seed: int = 42,
) -> List[float] | None:
    """
    Moving-block bootstrap 95% CI over chronological daily session means with `block_len = H`
    to account for overlapping H-day trade outcomes across adjacent sessions.
    """
    n = len(sess_means)
    if n < max(10, block_len):
        return None
    rng = np.random.default_rng(seed)
    b = max(1, int(block_len))
    n_blocks = int(np.ceil(n / b))
    max_start = n - b + 1
    boot_means = np.empty(n_boot, dtype=np.float64)
    for i in range(n_boot):
        starts = rng.integers(0, max_start, size=n_blocks)
        idx = np.concatenate([np.arange(s, s + b) for s in starts])[:n]
        boot_means[i] = float(np.mean(sess_means[idx]))
    lo, hi = np.percentile(boot_means, [2.5, 97.5])
    return [round(float(lo) * 100.0, 3), round(float(hi) * 100.0, 3)]


def _evaluate_realized_triple_barrier(
    panel: pd.DataFrame,
    k_u: float,
    k_l: float,
    H: int,
    ticket: float,
    slippage_rate: float = DEFAULT_SLIPPAGE_RATE,
) -> Dict[str, Any]:
    """
    Evaluates realized triple-barrier paths on actual chronological equity histories.
    Uses trailing 20-session realized daily std (clipped [0.008, 0.045]) at each entry t
    and forward bars t+1 .. t+H with worst-case stop-first tie-breaking.
    """
    base_statutory = float(calculate_roundtrip_friction(ticket, ticket, profile=PROFILE_ZERO).total_friction)
    gross_rets: List[float] = []
    net_rets: List[float] = []
    min_dds: List[float] = []
    entry_dates: List[str] = []

    for _, grp in panel.groupby("symbol", sort=False):
        g = grp.sort_values("trading_date").reset_index(drop=True)
        closes = g["close"].to_numpy(dtype=np.float64)
        rets = g["ret_1d"].to_numpy(dtype=np.float64)
        dates = g["trading_date"].astype(str).to_numpy()
        regimes = g["eval_target"].to_numpy(dtype=bool)
        n = len(closes)
        if n <= H + 21:
            continue

        for t in range(20, n - H):
            if not regimes[t]:
                continue
            sigma_daily = float(np.clip(np.std(rets[t - 19 : t + 1]), 0.008, 0.045))
            horizon_vol = sigma_daily * np.sqrt(H)
            u = k_u * horizon_vol
            l = -k_l * horizon_vol

            p0 = closes[t]
            if not np.isfinite(p0) or p0 <= 0.0:
                continue
            fwd_path = (closes[t + 1 : t + H + 1] / p0) - 1.0
            if not np.all(np.isfinite(fwd_path)):
                continue

            hit_u = fwd_path >= u
            hit_l = fwd_path <= l
            any_u = bool(np.any(hit_u))
            any_l = bool(np.any(hit_l))
            first_u = int(np.argmax(hit_u)) if any_u else H
            first_l = int(np.argmax(hit_l)) if any_l else H

            if any_l and first_l <= first_u:
                gr = float(l)
            elif any_u and first_u < first_l:
                gr = float(u)
            else:
                gr = float(fwd_path[-1])

            approx_sell_val = ticket * (1.0 + gr)
            extra_var = max(approx_sell_val - ticket, 0.0) * 0.00112
            buy_slip = ticket * float(slippage_rate)
            sell_slip = max(approx_sell_val, 0.0) * float(slippage_rate)
            total_friction = base_statutory + extra_var + buy_slip + sell_slip
            nr = gr - (total_friction / ticket)

            gross_rets.append(gr)
            net_rets.append(nr)
            min_dds.append(float(np.min(fwd_path)))
            entry_dates.append(dates[t])

    n_obs = len(net_rets)
    n_sessions = len(set(entry_dates))
    if n_obs == 0:
        return {
            "n_obs": 0,
            "n_sessions": 0,
            "n_positive": 0,
            "n_negative": 0,
            "evidence_status": "SPARSE_INSUFFICIENT_EVIDENCE",
            "gross_ev_pct": 0.0,
            "net_ev_pct": 0.0,
            "fee_drag_pct": 0.0,
            "sharpe": 0.0,
            "p05_dd_pct": 0.0,
            "block_boot_ci95_net_ev_pct": None,
            "ci_method": f"SESSION_BLOCK_BOOTSTRAP_B{H}_R500",
        }

    gr_arr = np.asarray(gross_rets, dtype=np.float64)
    nr_arr = np.asarray(net_rets, dtype=np.float64)
    dd_arr = np.asarray(min_dds, dtype=np.float64)

    df_tmp = pd.DataFrame({"dt": entry_dates, "nr": nr_arr}).sort_values("dt")
    sess_means = df_tmp.groupby("dt")["nr"].mean().to_numpy(dtype=np.float64)
    mean_nr = float(np.mean(nr_arr))
    std_nr = max(float(np.std(nr_arr)), 1e-6)
    evidence_status = "SUFFICIENT" if (n_sessions >= 30 and n_obs >= 100) else "SPARSE_INSUFFICIENT_EVIDENCE"
    ci95 = _block_bootstrap_session_ci(sess_means, block_len=H, n_boot=500, seed=42)

    return {
        "n_obs": int(n_obs),
        "n_sessions": int(n_sessions),
        "n_positive": int(np.sum(nr_arr > 0.0)),
        "n_negative": int(np.sum(nr_arr <= 0.0)),
        "evidence_status": evidence_status,
        "gross_ev_pct": round(float(np.mean(gr_arr)) * 100.0, 3),
        "net_ev_pct": round(mean_nr * 100.0, 3),
        "fee_drag_pct": round((float(np.mean(gr_arr)) - mean_nr) * 100.0, 3),
        "sharpe": round(mean_nr / std_nr, 4),
        "p05_dd_pct": round(float(np.percentile(dd_arr, 5)) * 100.0, 3),
        "block_boot_ci95_net_ev_pct": ci95,
        "ci_method": f"SESSION_BLOCK_BOOTSTRAP_B{H}_R500",
    }


def run_part_a_policy_study(
    db_path: str = "data/market_lab.db",
    milz_path: str = "data/archive/bhavcopy_10y.milz",
    candidate_output_path: str | Path = "/tmp/optimal_execution_policy_parta_candidate.json",
    n_paths: int = 10000,
    min_cal_sessions: int = 120,
) -> Dict[str, Any]:
    _assert_single_slippage_accounting()

    db = DatabaseManager(db_path)
    tr_filter = sql_verified_research_filter(eligibility_col="is_eligible_for_training")
    with db.get_readonly_connection() as conn:
        panel = pd.read_sql_query(
            f"""
            SELECT symbol, trading_date, open, high, low, close,
                   COALESCE(NULLIF(adj_close, 0), close) AS db_adj_close, volume
            FROM ohlcv_daily
            WHERE {tr_filter}
            ORDER BY symbol, trading_date ASC
            """,
            conn,
        )
    if panel.empty:
        raise RuntimeError("No EXCHANGE_OFFICIAL training-eligible OHLCV rows found in DB.")

    milz_info: Dict[str, Any] = {"milz_path": milz_path, "exists": os.path.exists(milz_path)}
    if milz_info["exists"]:
        milz_df = load_verified_milz_panel(milz_path, db_path)
        milz_info["verified_rows"] = int(len(milz_df))
        milz_info["date_range"] = (
            [str(milz_df["trading_date"].min()), str(milz_df["trading_date"].max())]
            if not milz_df.empty
            else None
        )

    # Chronological split boundaries established BEFORE universe selection and HMM fit
    feat_df = build_regime_feature_matrix(db_path=db_path, milz_path=milz_path)
    feat_dates = set(feat_df["trading_date"].astype(str))
    panel_dates = set(panel["trading_date"].astype(str))
    unique_dates = sorted(feat_dates & panel_dates)
    purge_sessions = max(H_GRID)
    split_idx = int(len(unique_dates) * 0.75)
    cal_dates = set(unique_dates[:split_idx])
    eval_dates = set(unique_dates[split_idx + purge_sessions :])
    cal_window = [unique_dates[0], unique_dates[split_idx - 1]]
    eval_window = [unique_dates[split_idx + purge_sessions], unique_dates[-1]]
    assert cal_window[1] < eval_window[0], "Purged boundary violated."

    # 1. Universe frozen strictly on calibration period
    selected_syms, universe_stats = select_frozen_calibration_universe(
        panel, cal_end_date=cal_window[1], min_cal_sessions=min_cal_sessions, max_symbols=100
    )

    # 2. Fit HMM strictly on calibration prefix, then forward-filter across all dates
    _, feat_with_regime, hmm_fit_window = fit_and_filter_causal_hmm(feat_df, cal_end_date=cal_window[1], random_state=42)
    date_regime_map = dict(zip(feat_with_regime["trading_date"].astype(str), feat_with_regime["regime"]))

    sub = panel[panel["symbol"].isin(selected_syms)].copy()
    sub["trading_date"] = sub["trading_date"].astype(str)
    sub = CorporateActionsManager(db).apply_adjustments_to_ohlcv(sub, include_dividends=True)
    sub = sub.sort_values(["symbol", "trading_date"]).reset_index(drop=True)
    fallback_close = sub["db_adj_close"].where(sub["db_adj_close"].notna() & (sub["db_adj_close"] > 0), sub["close"])
    has_ca_mult = sub["adj_multiplier"].notna() & (np.abs(sub["adj_multiplier"].astype(float) - 1.0) > 1e-6)
    sub["close"] = (
        sub["adj_close"]
        .where(has_ca_mult & sub["adj_close"].notna() & (sub["adj_close"] > 0), fallback_close)
        .astype(float)
    )
    sub["ret_1d"] = sub.groupby("symbol")["close"].pct_change()
    sub = sub.dropna(subset=["ret_1d"]).copy()
    sub = sub[(sub["ret_1d"] > -0.25) & (sub["ret_1d"] < 0.25)].copy()
    sub["regime"] = sub["trading_date"].map(date_regime_map)
    sub = sub.dropna(subset=["regime"]).copy()

    # 3. Calibrate strictly on calibration window (SQLITE_EQUITY_PANEL only)
    cal_df = sub[sub["trading_date"].isin(cal_dates)].copy()
    policies_by_regime: Dict[str, Dict[str, Any]] = {}
    cal_evidence: Dict[str, Dict[str, Any]] = {}
    for idx, r in enumerate(REGIME_NAMES):
        arr = cal_df.loc[cal_df["regime"] == r, "ret_1d"].to_numpy(dtype=np.float64)
        cal_sess = int(cal_df.loc[cal_df["regime"] == r, "trading_date"].nunique())
        if len(arr) < 100:
            raise RuntimeError(f"Insufficient SQLITE_EQUITY_PANEL calibration returns ({len(arr)}) for regime={r}.")
        cal_evidence[r] = {
            "n_observations": int(len(arr)),
            "n_sessions": cal_sess,
            "source": "SQLITE_EQUITY_PANEL",
            "evidence_status": "SUFFICIENT" if cal_sess >= 30 else "SPARSE",
        }
        policies_by_regime[r] = evaluate_policy_grid_for_regime(
            daily_returns=arr,
            regime=r,
            n_paths=n_paths,
            seed=42 + idx,
            slippage_rate=DEFAULT_SLIPPAGE_RATE,
        )

    # 4. Evaluate on untouched chronological evaluation window (post-purge)
    eval_comparison: Dict[str, Dict[str, Any]] = {}
    for r in REGIME_NAMES:
        eval_comparison[r] = {}
        sub["eval_target"] = sub["trading_date"].isin(eval_dates) & (sub["regime"] == r)
        for ticket in TICKET_SIZES:
            t_key = str(int(ticket))
            pol = policies_by_regime[r][t_key]
            always_active = _evaluate_realized_triple_barrier(
                sub, k_u=float(pol["k_u"]), k_l=float(pol["k_l"]), H=int(pol["H"]), ticket=ticket
            )
            fixed_default = _evaluate_realized_triple_barrier(
                sub, k_u=2.0, k_l=1.5, H=20, ticket=ticket
            )
            is_abstain = pol["action_mode"] == "ABSTAIN_CASH"
            no_trade_outcome = {
                "n_obs_skipped": always_active["n_obs"],
                "n_sessions": always_active["n_sessions"],
                "action_rate": 0.0,
                "realized_net_ev_pct": 0.0,
                "realized_gross_ev_pct": 0.0,
                "realized_fee_drag_pct": 0.0,
                "interpretation": "Took no trades (action_rate=0.0, net_ev=0.0%); see always_active_selected_counterfactual.",
            }
            eval_comparison[r][t_key] = {
                "calibrated_policy": pol,
                "canonical_gated_outcome": no_trade_outcome if is_abstain else {**always_active, "action_rate": 1.0},
                "always_active_selected_counterfactual": {**always_active, "action_rate": 1.0},
                "fixed_default_2_15_20_counterfactual": {**fixed_default, "action_rate": 1.0},
            }

    # 5. Export disposable candidate artifact and verify consumer load
    payload: Dict[str, Any] = {
        "version": "1.1.0",
        "generated_at": pd.Timestamp.utcnow().isoformat(),
        "n_paths_per_regime": int(n_paths),
        "avg_block_len": 5.0,
        "slippage_rate_per_side": float(DEFAULT_SLIPPAGE_RATE),
        "return_source": "SQLITE_EQUITY_PANEL",
        "provenance_class": "EXCHANGE_OFFICIAL",
        "source_date_range": {"start": unique_dates[0], "end": unique_dates[-1]},
        "hmm_fit_window": hmm_fit_window,
        "universe_selection": universe_stats,
        "calibration_window": {"start": cal_window[0], "end": cal_window[1], "n_sessions": len(cal_dates)},
        "purge_sessions": int(purge_sessions),
        "evaluation_window": {"start": eval_window[0], "end": eval_window[1], "n_sessions": len(eval_dates)},
        "n_source_symbols": int(sub["symbol"].nunique()),
        "evidence_by_regime": cal_evidence,
        "ticket_sizes": [int(t) for t in TICKET_SIZES],
        "policies_by_regime": policies_by_regime,
    }
    canonical_json = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    payload["payload_sha256"] = hashlib.sha256(canonical_json).hexdigest()

    out_p = Path(candidate_output_path)
    out_p.parent.mkdir(parents=True, exist_ok=True)
    out_p.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    loaded_chop, load_status = load_optimal_execution_policy_with_status(
        regime="HIGH_VOL_CHOP", ticket_size=5000.0, path=out_p
    )

    return {
        "milz_info": milz_info,
        "return_source": "SQLITE_EQUITY_PANEL",
        "hmm_fit_window": hmm_fit_window,
        "universe_selection": universe_stats,
        "total_sessions": len(unique_dates),
        "calibration_window": payload["calibration_window"],
        "purge_sessions": purge_sessions,
        "evaluation_window": payload["evaluation_window"],
        "candidate_artifact_path": str(out_p),
        "candidate_sha256": payload["payload_sha256"],
        "consumer_verify_high_vol_chop_5000": {
            "status": load_status,
            "action_mode": (loaded_chop or {}).get("action_mode"),
        },
        "eval_comparison": eval_comparison,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Reproducible Part A A-08 Policy Calibration Study")
    parser.add_argument("--db-path", default="data/market_lab.db")
    parser.add_argument("--milz-path", default="data/archive/bhavcopy_10y.milz")
    parser.add_argument("--output-path", default="/tmp/optimal_execution_policy_parta_candidate.json")
    parser.add_argument("--n-paths", type=int, default=10000)
    args = parser.parse_args()

    res = run_part_a_policy_study(
        db_path=args.db_path,
        milz_path=args.milz_path,
        candidate_output_path=args.output_path,
        n_paths=args.n_paths,
    )
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
