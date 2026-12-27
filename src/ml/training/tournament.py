"""
Market Intelligence Lab — Walk-Forward Model Tournament (Stage A3).
Trains and benchmarks multiple ML architectures under strict purged/embargoed walk-forward cross validation.
Includes Zero-Return Baseline, Ridge, and HistGradientBoosting (native NaN handling).
"""

import os
import json
import uuid
import hashlib
import pickle
import math
import logging
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional, Tuple, Callable
import pandas as pd
import numpy as np
from scipy.stats import spearmanr

from sklearn.linear_model import Ridge
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.impute import SimpleImputer
from sklearn.pipeline import Pipeline
from sklearn.compose import ColumnTransformer

from src.storage.database import DatabaseManager
from src.ml.features.builder import PITFeatureExtractor, FEATURE_COLUMNS
from src.ml.labels.builder import MaturedForwardLabelBuilder
from src.ml.registry.manager import ModelRegistryManager
from src.ml.validation.purged_cpcv import compute_newey_west_hac_dsr
from src.portfolio.fee_engine import calculate_order_charges

logger = logging.getLogger(__name__)

MIN_OOS_SAMPLES = 100
MIN_OOS_DATES = 20
MIN_DSR_EVAL_DAYS = 60
MIN_HAC_DSR = 0.50
DEFAULT_SLIPPAGE_RATE = 0.0010  # 10 bps ADR-0009


def _ensure_trial_ledger(conn) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS ml_trial_ledger (
            trial_id TEXT PRIMARY KEY,
            runner TEXT NOT NULL,
            candidate_name TEXT NOT NULL,
            horizon_days INTEGER NOT NULL,
            status TEXT NOT NULL,
            created_at TEXT NOT NULL
        )
        """
    )


def _get_cumulative_trial_count(db_manager: DatabaseManager, current_trials: int = 1) -> int:
    """
    Returns cumulative multiple-testing trial count across all evaluated candidates,
    including unsuccessful/unregistered runs recorded in ml_trial_ledger.
    """
    ledger_count = 0
    registry_count = 0
    try:
        with db_manager.get_connection() as conn:
            _ensure_trial_ledger(conn)
            row_l = conn.execute("SELECT COUNT(*) FROM ml_trial_ledger").fetchone()
            if row_l and row_l[0] is not None:
                ledger_count = int(row_l[0])
            row_r = conn.execute("SELECT COUNT(*) FROM model_registry").fetchone()
            if row_r and row_r[0] is not None:
                registry_count = int(row_r[0])
    except Exception:
        pass
    prior = max(ledger_count, registry_count)
    return max(1, prior + max(1, int(current_trials)))


def _record_trial_attempts(
    db_manager: DatabaseManager,
    runner: str,
    candidate_names: List[str],
    horizon_days: int,
    status: str = "EVALUATED",
    raise_on_error: bool = False,
) -> int:
    """
    Records every evaluated candidate/configuration/horizon (including failed/unpromoted runs)
    into ml_trial_ledger and returns the updated cumulative trial count.
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    try:
        with db_manager.write_transaction() as conn:
            _ensure_trial_ledger(conn)
            for cname in candidate_names:
                conn.execute(
                    """
                    INSERT INTO ml_trial_ledger (trial_id, runner, candidate_name, horizon_days, status, created_at)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (uuid.uuid4().hex, runner, str(cname), int(horizon_days), str(status), now_iso),
                )
            row_l = conn.execute("SELECT COUNT(*) FROM ml_trial_ledger").fetchone()
            row_r = conn.execute("SELECT COUNT(*) FROM model_registry").fetchone()
            try:
                from src.storage.durable_state import mark_state_dirty
                mark_state_dirty()
            except Exception:
                pass
            return max(1, int(row_l[0] or 0), int(row_r[0] or 0))
    except Exception:
        if raise_on_error:
            raise
        return max(1, len(candidate_names))


def load_executable_market_data(db_manager: DatabaseManager) -> Optional[Dict[str, Any]]:
    """
    Loads and corporate-action-adjusts research-eligible OHLCV, NIFTY 50 TRI,
    and delisting metadata once so repeated portfolio evaluations avoid
    re-querying and re-adjusting 650k+ rows.
    """
    from src.data.price_policy import sql_verified_research_filter
    from src.data.corporate_actions import CorporateActionsManager

    tr_filter = sql_verified_research_filter(eligibility_col="is_eligible_for_training")
    with db_manager.get_readonly_connection() as conn:
        ohlcv_rows = conn.execute(
            f"""
            SELECT symbol, trading_date, open, high, low, close, volume, adj_close
            FROM ohlcv_daily
            WHERE {tr_filter}
            ORDER BY symbol ASC, trading_date ASC
            """
        ).fetchall()
        tri_rows = conn.execute(
            """
            SELECT trading_date, close FROM index_daily
            WHERE (index_name = 'NIFTY 50' AND index_type = 'TRI') OR index_name = 'NIFTY 50 TRI'
            ORDER BY trading_date ASC
            """
        ).fetchall()
        sm_rows = conn.execute(
            "SELECT symbol, delisting_date, is_active FROM securities_master"
        ).fetchall()

    if not ohlcv_rows:
        return None
    if not tri_rows:
        return {"missing_tri": True}

    delisting_map: Dict[str, Optional[str]] = {}
    for r in sm_rows:
        d_dt = str(r["delisting_date"]).strip() if r["delisting_date"] else ""
        delisting_map[str(r["symbol"])] = d_dt or None

    px_df = pd.DataFrame([dict(r) for r in ohlcv_rows])
    px_df = CorporateActionsManager(db_manager).apply_adjustments_to_ohlcv(px_df, include_dividends=True)
    eval_open = px_df["adj_open"].where(px_df["adj_open"].notna() & (px_df["adj_open"] > 0), px_df["open"]).to_numpy(dtype=float)
    eval_close = px_df["adj_close"].where(px_df["adj_close"].notna() & (px_df["adj_close"] > 0), px_df["close"]).to_numpy(dtype=float)
    syms = px_df["symbol"].astype(str).tolist()
    dts = px_df["trading_date"].astype(str).tolist()

    calendar = sorted(set(dts))
    date_to_idx = {d: i for i, d in enumerate(calendar)}

    open_map: Dict[Tuple[str, str], float] = {}
    close_map: Dict[Tuple[str, str], float] = {}
    for sym_s, dt_s, eo, ec in zip(syms, dts, eval_open, eval_close):
        key = (sym_s, dt_s)
        if np.isfinite(eo) and eo > 0:
            open_map[key] = float(eo)
        if np.isfinite(ec) and ec > 0:
            close_map[key] = float(ec)

    bench_map = {str(r["trading_date"]): float(r["close"]) for r in tri_rows if r["close"] and r["close"] > 0}
    return {
        "missing_tri": False,
        "delisting_map": delisting_map,
        "calendar": calendar,
        "date_to_idx": date_to_idx,
        "open_map": open_map,
        "close_map": close_map,
        "bench_map": bench_map,
        "bench_id": "NIFTY 50 TRI",
    }


def evaluate_executable_portfolio(
    db_manager: DatabaseManager,
    signals_df: pd.DataFrame,
    horizon_days: int = 20,
    initial_capital: float = 1_000_000.0,
    max_positions_per_tranche: int = 20,
    n_trials: int = 1,
    fold_windows: Optional[List[Dict[str, Any]]] = None,
    preloaded_market_data: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Computes executable out-of-sample portfolio daily returns using ADR-0009
    (signal at t close -> entry at t+1 adj_open -> exit at t+h adj_close),
    capital-constrained 1/h overlapping tranches, statutory Indian delivery fees,
    10 bps slippage, and NIFTY 50 TRI daily benchmark subtraction.
    Annualizes strictly via sqrt(252) on the daily excess return series.
    """
    empty_res = {
        "portfolio_sharpe": 0.0,
        "hac_dsr": 0.0,
        "sr_star": 0.0,
        "n_trials": max(1, int(n_trials)),
        "dsr_valid": False,
        "evaluation_valid": False,
        "total_return_pct": 0.0,
        "gross_return_pct": 0.0,
        "max_drawdown_pct": 0.0,
        "total_fees_paid": 0.0,
        "total_buy_fees": 0.0,
        "total_sell_fees": 0.0,
        "total_slippage_cost": 0.0,
        "total_turnover_notional": 0.0,
        "annualized_turnover_x": 0.0,
        "n_trades": 0,
        "n_resolved_trades": 0,
        "n_early_exited_trades": 0,
        "n_unresolved_trades": 0,
        "unique_traded_symbols": 0,
        "avg_positions_per_tranche": 0.0,
        "max_single_symbol_notional_share_pct": 0.0,
        "unresolved_trade_samples": [],
        "per_fold_portfolio": [],
        "n_skipped_incomplete_horizon": 0,
        "n_signal_dates": 0,
        "n_eval_days": 0,
        "n_excess_days": 0,
        "n_missing_benchmark_days": 0,
        "invalid_reason": None,
        "benchmark_identity": "UNAVAILABLE",
        "daily_excess_returns": [],
    }
    if signals_df is None or signals_df.empty:
        return empty_res
    required = {"symbol", "trading_date", "pred"}
    if not required.issubset(signals_df.columns):
        return empty_res

    mkt = preloaded_market_data if preloaded_market_data is not None else load_executable_market_data(db_manager)
    if not mkt:
        return empty_res
    if mkt.get("missing_tri"):
        empty_res["invalid_reason"] = "MISSING_NIFTY_50_TRI_BENCHMARK"
        return empty_res

    delisting_map = mkt["delisting_map"]
    calendar = mkt["calendar"]
    date_to_idx = mkt["date_to_idx"]
    open_map = mkt["open_map"]
    close_map = mkt["close_map"]
    bench_map = mkt["bench_map"]
    bench_id = mkt["bench_id"]

    # Build scheduled tranches: signal at t close -> enter at t+1 open -> hold to t+h close
    sig_clean = signals_df.copy()
    sig_clean["trading_date"] = sig_clean["trading_date"].astype(str)
    grouped_sigs = {str(k): grp for k, grp in sig_clean.groupby("trading_date", sort=False)}
    sig_dates = sorted(grouped_sigs.keys())
    h_int = max(1, int(horizon_days))
    tranche_cap = initial_capital / float(h_int)
    sym_buy_notional: Dict[str, float] = {}

    daily_pnl: Dict[str, float] = {}
    sig_pnl: Dict[str, float] = {}
    sig_buy_fees: Dict[str, float] = {}
    sig_sell_fees: Dict[str, float] = {}
    sig_slippage: Dict[str, float] = {}
    sig_turnover: Dict[str, float] = {}
    sig_trades: Dict[str, int] = {}
    sig_unresolved: Dict[str, int] = {}
    unresolved_trade_samples: List[Dict[str, Any]] = []
    total_fees = 0.0
    total_buy_fees = 0.0
    total_sell_fees = 0.0
    total_slippage = 0.0
    total_turnover = 0.0
    n_trades = 0
    n_resolved_trades = 0
    n_early_exited_trades = 0
    n_unresolved_trades = 0
    n_skipped_incomplete_horizon = 0
    used_signal_dates = 0
    min_entry_idx: Optional[int] = None
    max_exit_idx: Optional[int] = None

    for td in sig_dates:
        idx = date_to_idx.get(td)
        if idx is None or idx + 1 >= len(calendar):
            n_skipped_incomplete_horizon += 1
            continue
        if idx + h_int >= len(calendar):
            # Skip trades that lack a full horizon because the dataset ends
            n_skipped_incomplete_horizon += 1
            continue
        entry_idx = idx + 1
        exit_idx = idx + h_int
        entry_date = calendar[entry_idx]

        # Full OOS evaluation window spans from first eligible OOS signal's t+1 entry
        # through last fully evaluable OOS signal's t+h exit, regardless of trade selection.
        if min_entry_idx is None or entry_idx < min_entry_idx:
            min_entry_idx = entry_idx
        if max_exit_idx is None or exit_idx > max_exit_idx:
            max_exit_idx = exit_idx

        grp = grouped_sigs[td]
        if len(grp) >= 5 and grp["pred"].std() > 1e-8:
            q80 = grp["pred"].quantile(0.8)
            sel = grp[grp["pred"] >= q80].sort_values("pred", ascending=False).head(max_positions_per_tranche)
        elif len(grp) > 0 and grp["pred"].max() > 0:
            sel = grp.sort_values("pred", ascending=False).head(1)
        else:
            continue

        # Filter to symbols with executable t+1 open
        tradable = []
        for _, sr in sel.iterrows():
            sym = str(sr["symbol"])
            ep = open_map.get((sym, entry_date))
            if ep is not None and ep > 0:
                tradable.append((sym, ep))
        if not tradable:
            continue

        used_signal_dates += 1
        per_pos_cap = tranche_cap / float(len(tradable))
        for sym, ep in tradable:
            bars = [(d_i, close_map.get((sym, calendar[d_i]))) for d_i in range(entry_idx, exit_idx + 1)]
            if all(c is not None for _, c in bars):
                outcome = "resolved"
                actual_exit_idx = exit_idx
            elif bars[0][1] is None:
                # Missing verified close on entry day -> unresolved, exclude from PnL/metrics
                n_unresolved_trades += 1
                sig_unresolved[td] = sig_unresolved.get(td, 0) + 1
                if len(unresolved_trade_samples) < 20:
                    unresolved_trade_samples.append({
                        "symbol": sym,
                        "signal_date": td,
                        "entry_date": entry_date,
                        "expected_exit_date": calendar[exit_idx],
                        "missing_dates": [calendar[d_i] for d_i, c in bars if c is None][:10],
                    })
                continue
            else:
                first_miss = next(pos for pos, (_, c) in enumerate(bars) if c is None)
                last_valid_d_i = bars[first_miss - 1][0]
                last_valid_date = calendar[last_valid_d_i]
                all_missing_after = all(c is None for _, c in bars[first_miss:])
                delisted_at = delisting_map.get(sym)
                has_explicit_delisting = bool(
                    delisted_at and last_valid_date <= delisted_at <= calendar[exit_idx]
                )
                if all_missing_after and has_explicit_delisting:
                    # Explicitly delisted position: documented last-verified-session exit
                    outcome = "early_exited"
                    actual_exit_idx = last_valid_d_i
                else:
                    # Missing bar(s) without explicit delisting evidence -> unresolved (blocks promotion)
                    n_unresolved_trades += 1
                    sig_unresolved[td] = sig_unresolved.get(td, 0) + 1
                    if len(unresolved_trade_samples) < 20:
                        unresolved_trade_samples.append({
                            "symbol": sym,
                            "signal_date": td,
                            "entry_date": entry_date,
                            "expected_exit_date": calendar[exit_idx],
                            "missing_dates": [calendar[d_i] for d_i, c in bars if c is None][:10],
                        })
                    continue

            qty = per_pos_cap / ep
            buy_notional = qty * ep
            sym_buy_notional[sym] = sym_buy_notional.get(sym, 0.0) + buy_notional
            buy_stat_fee = float(calculate_order_charges("BUY", buy_notional).total_charges)
            buy_slip = buy_notional * DEFAULT_SLIPPAGE_RATE
            buy_fee = buy_stat_fee + buy_slip
            total_fees += buy_fee
            total_buy_fees += buy_stat_fee
            total_slippage += buy_slip
            total_turnover += buy_notional
            sig_buy_fees[td] = sig_buy_fees.get(td, 0.0) + buy_stat_fee
            sig_slippage[td] = sig_slippage.get(td, 0.0) + buy_slip
            sig_turnover[td] = sig_turnover.get(td, 0.0) + buy_notional
            sig_trades[td] = sig_trades.get(td, 0) + 1
            n_trades += 1
            if outcome == "resolved":
                n_resolved_trades += 1
            else:
                n_early_exited_trades += 1

            prev_px = ep
            trade_net_pnl = 0.0
            for d_i in range(entry_idx, actual_exit_idx + 1):
                cur_d = calendar[d_i]
                cur_c = close_map[(sym, cur_d)]
                pnl = qty * (cur_c - prev_px)
                if d_i == entry_idx:
                    pnl -= buy_fee
                if d_i == actual_exit_idx:
                    sell_notional = qty * cur_c
                    sell_stat_fee = float(calculate_order_charges("SELL", sell_notional).total_charges)
                    sell_slip = sell_notional * DEFAULT_SLIPPAGE_RATE
                    sell_fee = sell_stat_fee + sell_slip
                    total_fees += sell_fee
                    total_sell_fees += sell_stat_fee
                    total_slippage += sell_slip
                    total_turnover += sell_notional
                    sig_sell_fees[td] = sig_sell_fees.get(td, 0.0) + sell_stat_fee
                    sig_slippage[td] = sig_slippage.get(td, 0.0) + sell_slip
                    sig_turnover[td] = sig_turnover.get(td, 0.0) + sell_notional
                    pnl -= sell_fee
                daily_pnl[cur_d] = daily_pnl.get(cur_d, 0.0) + pnl
                trade_net_pnl += pnl
                prev_px = cur_c
            sig_pnl[td] = sig_pnl.get(td, 0.0) + trade_net_pnl

    if not daily_pnl or min_entry_idx is None or max_exit_idx is None:
        return {
            **empty_res,
            "evaluation_valid": False,
            "n_resolved_trades": n_resolved_trades,
            "n_early_exited_trades": n_early_exited_trades,
            "n_unresolved_trades": n_unresolved_trades,
            "n_skipped_incomplete_horizon": n_skipped_incomplete_horizon,
            "n_signal_dates": used_signal_dates,
            "benchmark_identity": bench_id,
        }

    # Build daily return series over the full OOS trading calendar (including zero-exposure days)
    eval_dates = [calendar[i] for i in range(min_entry_idx, max_exit_idx + 1)]
    nav = initial_capital
    peak_nav = initial_capital
    max_dd = 0.0
    excess_rets: List[float] = []
    excess_dates: List[str] = []
    n_missing_benchmark_days = 0

    for d_str in eval_dates:
        pnl = daily_pnl.get(d_str, 0.0)
        port_ret = pnl / max(nav, 1.0)
        nav = max(nav + pnl, 1.0)
        if nav > peak_nav:
            peak_nav = nav
        dd = ((nav - peak_nav) / peak_nav) * 100.0
        if dd < max_dd:
            max_dd = dd

        # Strict single-session benchmark return: require valid closes on both d_str and calendar[idx_e - 1].
        # Never carry a stale benchmark close across missing sessions.
        idx_e = date_to_idx.get(d_str, 0)
        prev_cal_date = calendar[idx_e - 1] if idx_e > 0 else None
        b_px = bench_map.get(d_str)
        prev_b_px = bench_map.get(prev_cal_date) if prev_cal_date else None
        if b_px is not None and prev_b_px is not None and prev_b_px > 0:
            b_ret = (b_px / prev_b_px) - 1.0
            excess_rets.append(port_ret - b_ret)
            excess_dates.append(d_str)
        else:
            n_missing_benchmark_days += 1

    invalid_reasons: List[str] = []
    if n_unresolved_trades > 0:
        invalid_reasons.append(f"UNRESOLVED_TRADES: n_unresolved_trades={n_unresolved_trades}")
    if n_missing_benchmark_days > 0:
        invalid_reasons.append(
            f"MISSING_BENCHMARK_DAYS: missing={n_missing_benchmark_days} of {len(eval_dates)} eval_dates"
        )
    evaluation_valid = len(invalid_reasons) == 0
    invalid_reason = "; ".join(invalid_reasons) if invalid_reasons else None

    if len(excess_rets) < 2:
        return {
            **empty_res,
            "evaluation_valid": False,
            "invalid_reason": invalid_reason or f"INSUFFICIENT_EXCESS_DAYS: excess_days={len(excess_rets)}",
            "total_return_pct": round(((nav - initial_capital) / initial_capital) * 100.0, 4),
            "max_drawdown_pct": round(abs(max_dd), 4),
            "total_fees_paid": round(total_fees, 2),
            "n_trades": n_trades,
            "n_resolved_trades": n_resolved_trades,
            "n_early_exited_trades": n_early_exited_trades,
            "n_unresolved_trades": n_unresolved_trades,
            "n_skipped_incomplete_horizon": n_skipped_incomplete_horizon,
            "n_signal_dates": used_signal_dates,
            "n_eval_days": len(eval_dates),
            "n_excess_days": len(excess_rets),
            "n_missing_benchmark_days": n_missing_benchmark_days,
            "benchmark_identity": bench_id,
        }

    ex_arr = np.asarray(excess_rets, dtype=float)
    std_ex = float(np.std(ex_arr, ddof=1))
    sharpe = float((np.mean(ex_arr) / std_ex) * np.sqrt(252.0)) if std_ex > 1e-12 else 0.0
    if not math.isfinite(sharpe):
        sharpe = 0.0
    dsr_valid = evaluation_valid and (len(excess_rets) >= MIN_DSR_EVAL_DAYS)
    dsr_res = compute_newey_west_hac_dsr(
        [pd.Series(ex_arr, index=excess_dates)],
        trial_sharpes=[sharpe],
        n_trials_cumulative=max(1, n_trials),
        periods_per_year=252,
    )
    hac_dsr = float(dsr_res.get("dsr", 0.0)) if dsr_valid else 0.0

    per_fold_portfolio: List[Dict[str, Any]] = []
    if fold_windows:
        for fw in fold_windows:
            f_start = str(fw.get("test_start") or "")
            f_end = str(fw.get("test_end") or "")
            f_pnl = sum(v for d, v in sig_pnl.items() if f_start <= d <= f_end)
            f_bf = sum(v for d, v in sig_buy_fees.items() if f_start <= d <= f_end)
            f_sf = sum(v for d, v in sig_sell_fees.items() if f_start <= d <= f_end)
            f_sl = sum(v for d, v in sig_slippage.items() if f_start <= d <= f_end)
            f_to = sum(v for d, v in sig_turnover.items() if f_start <= d <= f_end)
            f_tr = sum(v for d, v in sig_trades.items() if f_start <= d <= f_end)
            f_unr = sum(v for d, v in sig_unresolved.items() if f_start <= d <= f_end)
            f_tot_fee = f_bf + f_sf + f_sl
            per_fold_portfolio.append({
                "fold": fw.get("fold"),
                "attribution_rule": "signal_date_trade_cohort",
                "test_start": f_start,
                "test_end": f_end,
                "net_return_pct": round((f_pnl / initial_capital) * 100.0, 4),
                "gross_return_pct": round(((f_pnl + f_tot_fee) / initial_capital) * 100.0, 4),
                "buy_fees": round(f_bf, 2),
                "sell_fees": round(f_sf, 2),
                "slippage_cost": round(f_sl, 2),
                "total_fees": round(f_tot_fee, 2),
                "turnover_notional": round(f_to, 2),
                "n_trades": int(f_tr),
                "n_unresolved_trades": int(f_unr),
            })

    ann_turnover_x = round((total_turnover / initial_capital) * (252.0 / max(1, len(eval_dates))), 2)
    gross_ret_pct = round(((nav - initial_capital + total_fees) / initial_capital) * 100.0, 4)
    total_buy_notional = sum(sym_buy_notional.values())
    max_sym_share_pct = (
        round((max(sym_buy_notional.values()) / total_buy_notional) * 100.0, 2)
        if total_buy_notional > 0 and sym_buy_notional
        else 0.0
    )
    avg_pos_tranche = round(n_trades / float(used_signal_dates), 2) if used_signal_dates > 0 else 0.0

    return {
        "portfolio_sharpe": round(sharpe, 4),
        "hac_dsr": round(float(hac_dsr), 4),
        "sr_star": round(float(dsr_res.get("sr_star", 0.0)), 4),
        "n_trials": max(1, int(n_trials)),
        "dsr_valid": dsr_valid,
        "evaluation_valid": evaluation_valid,
        "invalid_reason": invalid_reason,
        "total_return_pct": round(((nav - initial_capital) / initial_capital) * 100.0, 4),
        "gross_return_pct": gross_ret_pct,
        "max_drawdown_pct": round(abs(max_dd), 4),
        "total_fees_paid": round(total_fees, 2),
        "total_buy_fees": round(total_buy_fees, 2),
        "total_sell_fees": round(total_sell_fees, 2),
        "total_slippage_cost": round(total_slippage, 2),
        "total_turnover_notional": round(total_turnover, 2),
        "annualized_turnover_x": ann_turnover_x,
        "n_trades": n_trades,
        "n_resolved_trades": n_resolved_trades,
        "n_early_exited_trades": n_early_exited_trades,
        "n_unresolved_trades": n_unresolved_trades,
        "unique_traded_symbols": len(sym_buy_notional),
        "avg_positions_per_tranche": avg_pos_tranche,
        "max_single_symbol_notional_share_pct": max_sym_share_pct,
        "unresolved_trade_samples": unresolved_trade_samples,
        "per_fold_portfolio": per_fold_portfolio,
        "n_skipped_incomplete_horizon": n_skipped_incomplete_horizon,
        "n_signal_dates": used_signal_dates,
        "n_eval_days": len(eval_dates),
        "n_excess_days": len(excess_rets),
        "n_missing_benchmark_days": n_missing_benchmark_days,
        "benchmark_identity": bench_id,
        "daily_excess_returns": [round(float(x), 8) for x in ex_arr],
    }


class ZeroReturnBaseline:
    """Deterministic zero-alpha baseline. Always predicts 0.0 excess return."""
    def fit(self, X, y):
        return self

    def predict(self, X):
        return np.zeros(len(X))


class ModelTournament:
    """Executes purged walk-forward model evaluation and tournament competition."""

    def __init__(self, db: DatabaseManager, artifact_dir: str = "models/registry", horizon_sessions: int = 20):
        self.db = db
        self.artifact_dir = artifact_dir
        self.horizon_sessions = int(horizon_sessions)
        os.makedirs(self.artifact_dir, exist_ok=True)
        self.feature_extractor = PITFeatureExtractor(db)
        self.label_builder = MaturedForwardLabelBuilder(db, horizon_sessions=self.horizon_sessions)
        self.registry = ModelRegistryManager(db, artifact_dir=self.artifact_dir)

    def prepare_dataset(
        self,
        start_date: str,
        end_date: str,
        symbols: Optional[List[str]] = None,
        horizon_sessions: Optional[int] = None
    ) -> pd.DataFrame:
        """Extracts aligned feature-label dataset with matured labels only."""
        feats = self.feature_extractor.extract_panel(start_date, end_date, symbols)
        if feats.empty:
            return pd.DataFrame()

        labels = self.label_builder.build_labels(symbols, as_of_cutoff=end_date, horizon_sessions=horizon_sessions)
        if labels.empty:
            return pd.DataFrame()

        # Merge on (symbol, trading_date)
        merged = pd.merge(feats, labels, on=["symbol", "trading_date"], how="inner")
        # Keep only matured records with valid continuous label
        matured = merged[merged["matured"] & merged["label_excess_ret_net"].notna()].copy()
        return matured.sort_values(by="trading_date").reset_index(drop=True)

    def evaluate_model(
        self,
        model_name: str,
        model,
        X_train: np.ndarray,
        y_train: np.ndarray,
        X_test: np.ndarray,
        y_test: np.ndarray,
        test_dates: Optional[np.ndarray] = None,
        horizon_days: int = 20,
    ) -> Dict[str, Any]:
        """Fits model on training split and computes out-of-sample metrics (non-overlapping fallback if no portfolio simulator)."""
        model.fit(X_train, y_train)
        preds = model.predict(X_test)

        # 1. Information Coefficient (Spearman Rank Correlation)
        is_constant_prediction = bool(np.all(preds == 0) or np.std(preds) == 0)
        if is_constant_prediction or np.std(y_test) == 0:
            ic = 0.0
            sharpe = 0.0
        else:
            res, _ = spearmanr(preds, y_test)
            ic = float(res) if (not np.isnan(res) and math.isfinite(res)) else 0.0

            # 2. Non-overlapping period Sharpe fallback (step = horizon_days so overlapping labels never inflate Sharpe)
            if test_dates is not None and len(test_dates) == len(preds):
                unique_dates = np.unique(test_dates)[::max(1, int(horizon_days))]
                period_returns = []
                for td in unique_dates:
                    mask_td = (test_dates == td)
                    preds_td = preds[mask_td]
                    y_td = y_test[mask_td]
                    if len(preds_td) >= 5 and np.std(preds_td) > 1e-8:
                        q80 = np.quantile(preds_td, 0.8)
                        top_m = preds_td >= q80
                        if np.sum(top_m) > 0:
                            period_returns.append(float(np.mean(y_td[top_m])))
                    elif len(preds_td) > 0 and np.std(preds_td) > 1e-8:
                        period_returns.append(float(np.mean(y_td)))

                if len(period_returns) > 1 and np.std(period_returns, ddof=1) > 1e-8:
                    mean_ret = float(np.mean(period_returns))
                    std_ret = float(np.std(period_returns, ddof=1))
                    calc_sharpe = (mean_ret / std_ret) * np.sqrt(252.0 / max(1, int(horizon_days)))
                    sharpe = float(calc_sharpe) if math.isfinite(calc_sharpe) else 0.0
                else:
                    sharpe = 0.0
            else:
                sharpe = 0.0

        # 3. Directional Accuracy
        direction_pred = preds > 0
        direction_true = y_test > 0
        acc = float(np.mean(direction_pred == direction_true) * 100.0)
        if not math.isfinite(acc):
            acc = 0.0

        # 4. Error metrics
        mae = float(np.mean(np.abs(preds - y_test)))
        rmse = float(np.sqrt(np.mean((preds - y_test) ** 2)))
        if not math.isfinite(mae):
            mae = 0.0
        if not math.isfinite(rmse):
            rmse = 0.0

        return {
            "model_name": model_name,
            "validation_ic": round(ic, 4),
            "validation_sharpe": round(sharpe, 4),
            "directional_accuracy_pct": round(acc, 2),
            "mae": round(mae, 6),
            "rmse": round(rmse, 6),
            "model_obj": model,
            "preds": preds,
        }

    def run_tournament(
        self,
        start_date: str = "2024-01-01",
        end_date: str = "2026-10-28",
        train_ratio: float = 0.75,
        embargo_sessions: int = 20,
        n_splits: int = 3,
        symbols: Optional[List[str]] = None
    ) -> Dict[str, Any]:
        """
        Executes purged walk-forward cross-validation tournament.
        Candidates:
        1. ZeroReturnBaseline
        2. RidgeRegressor_alpha10 (fold-isolated median imputer + Ridge)
        3. HistGradientBoostingRegressor (native NaN handling)
        """
        df = self.prepare_dataset(start_date, end_date, symbols=symbols)
        if len(df) < 100:
            return {
                "status": "NOT_PROMOTED",
                "promoted": False,
                "promotion_reason": f"INSUFFICIENT_COVERAGE: dataset_samples={len(df)} (min 100)",
                "message": f"Dataset contains {len(df)} samples, minimum 100 required.",
                "winner": None
            }

        dates = sorted(df["trading_date"].unique())
        if len(dates) < 40:
            return {
                "status": "NOT_PROMOTED",
                "promoted": False,
                "promotion_reason": f"INSUFFICIENT_COVERAGE: unique_dates={len(dates)} (min 40)",
                "message": f"Only {len(dates)} unique dates available, minimum 40 required.",
                "winner": None
            }

        def build_candidates():
            return [
                ("ZeroReturnBaseline", ZeroReturnBaseline()),
                (
                    "RidgeRegressor_alpha10",
                    Pipeline([
                        ("imputer", SimpleImputer(strategy="median")),
                        ("regressor", Ridge(alpha=10.0))
                    ])
                ),
                (
                    "HistGradientBoostingRegressor",
                    HistGradientBoostingRegressor(
                        max_iter=100,
                        learning_rate=0.05,
                        max_leaf_nodes=15,
                        min_samples_leaf=20,
                        random_state=42
                    )
                ),
            ]

        # Multi-fold walk-forward purged cross-validation splits
        folds: List[Tuple[pd.DataFrame, pd.DataFrame]] = []
        if len(dates) >= 90 and n_splits > 1:
            min_train_dates = int(len(dates) * 0.5)
            eval_dates = dates[min_train_dates:]
            fold_size = max(10, len(eval_dates) // n_splits)
            for i in range(n_splits):
                start_i = i * fold_size
                end_i = (i + 1) * fold_size if i < n_splits - 1 else len(eval_dates)
                fold_test_dates = eval_dates[start_i:end_i]
                if not fold_test_dates:
                    continue
                test_start = fold_test_dates[0]
                test_start_idx = dates.index(test_start)
                train_cutoff_idx = max(0, test_start_idx - embargo_sessions)
                train_cutoff = dates[train_cutoff_idx]
                f_train = df[(df["trading_date"] <= train_cutoff) & (df["target_date"] < test_start)].copy()
                f_test = df[df["trading_date"].isin(fold_test_dates)].copy()
                if len(f_train) >= 30 and len(f_test) >= 10:
                    folds.append((f_train, f_test))

        if not folds:
            # Fallback to single purged/embargoed split
            split_idx = int(len(dates) * train_ratio)
            test_start = dates[split_idx]
            train_end_idx = max(0, split_idx - embargo_sessions)
            train_cutoff = dates[train_end_idx]
            train_df = df[(df["trading_date"] <= train_cutoff) & (df["target_date"] < test_start)].copy()
            test_df = df[df["trading_date"] >= test_start].copy()
            if len(train_df) < 50 or len(test_df) < 20:
                return {
                    "status": "NOT_PROMOTED",
                    "promoted": False,
                    "promotion_reason": (
                        f"INSUFFICIENT_COVERAGE: train_samples={len(train_df)} (min 50), "
                        f"test_samples={len(test_df)} (min 20)"
                    ),
                    "train_samples": len(train_df),
                    "test_samples": len(test_df),
                    "winner": None
                }
            folds.append((train_df, test_df))

        # Evaluate candidate architectures across folds and record every trial attempt (including failed/unregistered)
        candidate_specs = build_candidates()
        cumulative_trials = _record_trial_attempts(
            self.db, "ModelTournament", [name for name, _ in candidate_specs], self.horizon_sessions
        )
        model_fold_metrics: Dict[str, List[Dict[str, Any]]] = {name: [] for name, _ in candidate_specs}
        model_oos_frames: Dict[str, List[pd.DataFrame]] = {name: [] for name, _ in candidate_specs}

        for fold_idx, (f_train, f_test) in enumerate(folds):
            X_tr = f_train[FEATURE_COLUMNS].values
            y_tr = f_train["label_excess_ret_net"].values
            X_te = f_test[FEATURE_COLUMNS].values
            y_te = f_test["label_excess_ret_net"].values
            t_dates = f_test["trading_date"].values

            for name, model_template in build_candidates():
                try:
                    res = self.evaluate_model(
                        name, model_template, X_tr, y_tr, X_te, y_te,
                        test_dates=t_dates, horizon_days=self.horizon_sessions,
                    )
                    oos_part = f_test[["symbol", "trading_date"]].copy()
                    oos_part["pred"] = res["preds"]
                    model_oos_frames[name].append(oos_part)
                    # Replace per-fold Sharpe with executable portfolio Sharpe when DB has prices
                    fold_port = evaluate_executable_portfolio(
                        self.db, oos_part, horizon_days=self.horizon_sessions, n_trials=cumulative_trials
                    )
                    if fold_port["n_eval_days"] >= 2:
                        res["validation_sharpe"] = fold_port["portfolio_sharpe"]
                    model_fold_metrics[name].append(res)
                except Exception as e:
                    logger.warning(f"Model {name} failed fold {fold_idx}: {e}")

        leaderboard = []
        for name, _ in candidate_specs:
            f_results = model_fold_metrics.get(name, [])
            if not f_results:
                continue
            oos_all = pd.concat(model_oos_frames[name], ignore_index=True) if model_oos_frames[name] else pd.DataFrame()
            port_eval = evaluate_executable_portfolio(
                self.db, oos_all, horizon_days=self.horizon_sessions, n_trials=cumulative_trials
            )
            avg_sharpe = port_eval["portfolio_sharpe"] if port_eval["n_eval_days"] >= 2 else float(np.mean([r["validation_sharpe"] for r in f_results]))
            avg_ic = float(np.mean([r["validation_ic"] for r in f_results]))
            avg_acc = float(np.mean([r["directional_accuracy_pct"] for r in f_results]))
            avg_mae = float(np.mean([r["mae"] for r in f_results]))
            avg_rmse = float(np.mean([r["rmse"] for r in f_results]))

            leaderboard.append({
                "model_name": name,
                "validation_sharpe": round(avg_sharpe, 4),
                "executable_portfolio_sharpe": round(port_eval["portfolio_sharpe"], 4),
                "hac_dsr": port_eval["hac_dsr"],
                "sr_star": port_eval["sr_star"],
                "n_trials": port_eval["n_trials"],
                "dsr_valid": port_eval["dsr_valid"],
                "evaluation_valid": port_eval["evaluation_valid"],
                "invalid_reason": port_eval["invalid_reason"],
                "n_excess_days": port_eval["n_excess_days"],
                "n_missing_benchmark_days": port_eval["n_missing_benchmark_days"],
                "n_resolved_trades": port_eval["n_resolved_trades"],
                "n_early_exited_trades": port_eval["n_early_exited_trades"],
                "n_unresolved_trades": port_eval["n_unresolved_trades"],
                "n_skipped_incomplete_horizon": port_eval["n_skipped_incomplete_horizon"],
                "total_return_pct": port_eval["total_return_pct"],
                "max_drawdown_pct": port_eval["max_drawdown_pct"],
                "total_fees_paid": port_eval["total_fees_paid"],
                "benchmark_identity": port_eval["benchmark_identity"],
                "validation_ic": round(avg_ic, 4),
                "directional_accuracy_pct": round(avg_acc, 2),
                "mae": round(avg_mae, 6),
                "rmse": round(avg_rmse, 6),
                "n_folds_evaluated": len(f_results),
                "fold_sharpes": [round(float(r["validation_sharpe"]), 4) for r in f_results],
                "fold_ics": [round(float(r["validation_ic"]), 4) for r in f_results],
            })

        if not leaderboard:
            return {"status": "EVALUATION_FAILED", "winner": None}

        # Sort by Validation Sharpe then IC descending
        leaderboard.sort(key=lambda x: (x["validation_sharpe"], x["validation_ic"]), reverse=True)
        winner = leaderboard[0]

        # Train winning model on full training set up to final train cutoff
        last_train_df = folds[-1][0]
        X_final_train = last_train_df[FEATURE_COLUMNS].values
        y_final_train = last_train_df["label_excess_ret_net"].values

        winner_candidates = dict(build_candidates())
        winner_model_obj = winner_candidates[winner["model_name"]]
        winner_model_obj.fit(X_final_train, y_final_train)

        is_baseline = "Baseline" in winner["model_name"]
        model_id = f"model_{winner['model_name']}_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"

        # Serialize model artifact
        artifact_filename = f"{model_id}.pkl"
        artifact_path = os.path.join(self.artifact_dir, artifact_filename)
        with open(artifact_path, "wb") as f:
            pickle.dump(winner_model_obj, f)

        with open(artifact_path, "rb") as f:
            checksum = hashlib.sha256(f.read()).hexdigest()

        metrics_dict = {
            "validation_sharpe": winner["validation_sharpe"],
            "validation_ic": winner["validation_ic"],
            "directional_accuracy_pct": winner["directional_accuracy_pct"],
            "mae": winner["mae"],
            "rmse": winner["rmse"],
            "n_folds_evaluated": winner["n_folds_evaluated"]
        }

        # Status: Baseline models are saved as BASELINE; Candidates are saved as CANDIDATE
        initial_status = "BASELINE" if is_baseline else "CANDIDATE"

        with self.db.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO model_registry (
                    model_id, model_name, model_version, task_type,
                    status, artifact_path, artifact_hash,
                    train_start, train_end, metrics_json,
                    approved_by, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    model_id,
                    winner["model_name"],
                    "v1_tournament",
                    "REGRESSION",
                    initial_status,
                    artifact_path,
                    checksum,
                    str(dates[0]),
                    str(last_train_df["trading_date"].max()),
                    json.dumps(metrics_dict),
                    "AUTOMATED_SUPERVISOR_TOURNAMENT",
                    datetime.now(timezone.utc).isoformat()
                )
            )

        total_train_samples = sum(len(f[0]) for f in folds)
        total_test_samples = sum(len(f[1]) for f in folds)
        n_oos_dates = len(set().union(*[set(f[1]["trading_date"].astype(str)) for f in folds]))
        baseline_row = next((x for x in leaderboard if "Baseline" in x["model_name"]), None)
        baseline_sharpe = baseline_row["validation_sharpe"] if baseline_row else 0.0

        # Unified promotion gate: minimum coverage, baseline superiority, IC & executable Sharpe hurdles
        promoted = False
        promotion_reason = "PROMOTED"
        if is_baseline:
            promotion_reason = "BASELINE_NOT_PROMOTABLE"
        elif winner.get("n_missing_benchmark_days", 0) > 0:
            promotion_reason = (
                winner.get("invalid_reason")
                or f"MISSING_BENCHMARK_DAYS: missing={winner.get('n_missing_benchmark_days', 0)}"
            )
        elif winner.get("n_unresolved_trades", 0) > 0 or not winner.get("evaluation_valid", False):
            promotion_reason = (
                winner.get("invalid_reason")
                or f"UNRESOLVED_TRADES: n_unresolved_trades={winner.get('n_unresolved_trades', 0)}"
            )
        elif total_test_samples < MIN_OOS_SAMPLES or n_oos_dates < MIN_OOS_DATES:
            promotion_reason = (
                f"INSUFFICIENT_COVERAGE: oos_samples={total_test_samples} (min {MIN_OOS_SAMPLES}), "
                f"oos_dates={n_oos_dates} (min {MIN_OOS_DATES})"
            )
        elif not winner.get("dsr_valid", False) or winner.get("n_excess_days", 0) < MIN_DSR_EVAL_DAYS:
            promotion_reason = (
                f"INSUFFICIENT_DSR_OBSERVATIONS: excess_days={winner.get('n_excess_days', 0)} "
                f"(min {MIN_DSR_EVAL_DAYS})"
            )
        elif winner.get("hac_dsr", 0.0) < MIN_HAC_DSR:
            promotion_reason = (
                f"BELOW_HAC_DSR_HURDLE: hac_dsr={winner.get('hac_dsr', 0.0):.4f} (min {MIN_HAC_DSR})"
            )
        elif winner["validation_ic"] <= 0.02 or winner["validation_sharpe"] <= 0.0:
            promotion_reason = (
                f"BELOW_HURDLE: ic={winner['validation_ic']:.4f} (min 0.02), "
                f"sharpe={winner['validation_sharpe']:.4f} (min 0.0)"
            )
        elif winner["validation_sharpe"] <= baseline_sharpe:
            promotion_reason = (
                f"BELOW_BASELINE: candidate_sharpe={winner['validation_sharpe']:.4f} <= "
                f"baseline_sharpe={baseline_sharpe:.4f}"
            )
        else:
            promoted = self.registry.promote_model(model_id)
            if not promoted:
                promotion_reason = "REGISTRY_GATE_REJECTED"

        final_status = "COMPLETED" if promoted else "NOT_PROMOTED"
        return {
            "status": final_status,
            "promoted": promoted,
            "promotion_reason": promotion_reason,
            "winner_model_id": model_id,
            "architecture": winner["model_name"],
            "validation_sharpe": winner["validation_sharpe"],
            "executable_portfolio_sharpe": winner["executable_portfolio_sharpe"],
            "hac_dsr": winner["hac_dsr"],
            "validation_ic": winner["validation_ic"],
            "directional_accuracy_pct": winner["directional_accuracy_pct"],
            "n_train_samples": total_train_samples,
            "n_test_samples": total_test_samples,
            "n_oos_dates": n_oos_dates,
            "benchmark_identity": winner["benchmark_identity"],
            "n_folds": len(folds),
            "leaderboard": leaderboard,
        }


def load_clean_training_panel(
    db_manager: DatabaseManager,
    start_date: str = "2024-10-21",
    end_date: str = "2026-10-28",
    horizon_days: int = 20
) -> pd.DataFrame:
    """
    Loads authentic point-in-time factor features aligned with forward relative return labels.
    Strict Invariants enforced:
    - series = 'EQ'
    - is_orphaned = 0
    - is_synthetic = 0
    - is_eligible_for_training = 1
    """
    tourney = ModelTournament(db_manager)
    df = tourney.prepare_dataset(start_date=start_date, end_date=end_date, horizon_sessions=horizon_days)
    if df.empty:
        return df

    # Prefix factor columns to match tournament convention
    for c in FEATURE_COLUMNS:
        if c in df.columns:
            df[f"factor_{c}"] = df[c]

    # Canonical target column
    target_col = f"forward_relative_return_{horizon_days}d"
    if "label_excess_ret_net" in df.columns:
        df[target_col] = df["label_excess_ret_net"]
        if target_col != "forward_relative_return_20d" and "forward_relative_return_20d" not in df.columns:
            df["forward_relative_return_20d"] = df["label_excess_ret_net"]

    return df


def generate_walk_forward_folds(
    df: pd.DataFrame,
    n_folds: int = 5,
    horizon_days: int = 20,
    embargo_days: int = 5
) -> List[Tuple[np.ndarray, np.ndarray]]:
    """
    Constructs expanding-window walk-forward folds with strict purge of overlapping
    forward return periods and embargo buffers.
    Returns list of (train_idx, val_idx) numpy integer row indices for df.iloc[...].
    """
    if "trading_date" not in df.columns or len(df) == 0:
        return []

    dates = sorted(df["trading_date"].unique())
    if len(dates) < 30:
        return []

    min_train_dates = int(len(dates) * 0.4)
    eval_dates = dates[min_train_dates:]
    fold_size = max(10, len(eval_dates) // n_folds)

    folds: List[Tuple[np.ndarray, np.ndarray]] = []
    for fold_idx in range(n_folds):
        start_i = fold_idx * fold_size
        end_i = (fold_idx + 1) * fold_size if fold_idx < n_folds - 1 else len(eval_dates)
        fold_test_dates = eval_dates[start_i:end_i]
        if not fold_test_dates:
            continue

        test_start = fold_test_dates[0]
        test_start_idx = dates.index(test_start)
        train_cutoff_idx = max(0, test_start_idx - embargo_days)
        train_cutoff = dates[train_cutoff_idx]

        if "target_date" in df.columns:
            train_mask = (df["trading_date"] <= train_cutoff) & (df["target_date"] < test_start)
        else:
            purge_cutoff_idx = max(0, test_start_idx - horizon_days - embargo_days)
            train_mask = df["trading_date"] <= dates[purge_cutoff_idx]

        test_mask = df["trading_date"].isin(fold_test_dates)

        train_indices = np.where(train_mask.values)[0]
        val_indices = np.where(test_mask.values)[0]

        if len(train_indices) >= 50 and len(val_indices) >= 10:
            folds.append((train_indices, val_indices))

    return folds


def run_purged_walk_forward_tournament(
    db_manager: DatabaseManager,
    registry_manager: Optional[ModelRegistryManager] = None,
    progress_callback: Optional[Callable[[int, int, Dict[str, Any]], None]] = None,
    n_trials: Optional[int] = None,
) -> Optional[str]:
    """
    Executes a 5-fold purged walk-forward cross-validation tournament.
    Enforces out-of-sample IC > 0.02 and Sharpe > 0 hurdles before promoting to CHAMPION.
    """
    logger.info("Executing Stage 4 Model Tournament with Purged Walk-Forward CV...")

    # 1. Fetch training data (Strict Invariants: is_orphaned = 0, is_synthetic = 0, series = 'EQ')
    df = load_clean_training_panel(db_manager)
    if len(df) < 5000:
        logger.error(f"Insufficient training observations: {len(df)} rows.")
        return None

    features = [c for c in df.columns if c.startswith("factor_")]
    target_col = "forward_relative_return_20d"
    if not features or target_col not in df.columns:
        logger.error("Required features or target column missing from clean panel.")
        return None

    # 2. Build 5 Expanding Window Folds with 20-Day Target Purge & Embargo
    folds = generate_walk_forward_folds(df, n_folds=5, horizon_days=20, embargo_days=5)
    if not folds:
        logger.error("Failed to construct walk-forward cross validation folds.")
        return None

    # Retain ALL verified factor features (never drop 11/13 features!)
    selector = ColumnTransformer(
        transformers=[("select", "passthrough", list(range(len(features))))],
        remainder="drop"
    )

    candidate_pipeline = Pipeline([
        ("selector", selector),
        ("imputer", SimpleImputer(strategy="median")),
        ("regressor", HistGradientBoostingRegressor(
            max_iter=80,
            learning_rate=0.03,
            max_depth=3,
            min_samples_leaf=100,
            l2_regularization=10.0,
            random_state=42
        ))
    ])

    fold_ics = []
    fold_sharpes = []
    oos_frames: List[pd.DataFrame] = []
    cumulative_trials = (
        max(1, int(n_trials))
        if n_trials is not None
        else _record_trial_attempts(db_manager, "PurgedWalkForward", ["HistGradientBoosting_Alpha5D"], 20)
    )

    for fold_idx, (train_idx, val_idx) in enumerate(folds):
        X_train, y_train = df.iloc[train_idx][features], df.iloc[train_idx][target_col]
        X_val, y_val = df.iloc[val_idx][features], df.iloc[val_idx][target_col]

        # Fit pipeline hermetically on training fold only
        candidate_pipeline.fit(X_train, y_train)

        # Predict on out-of-sample validation fold
        val_preds = candidate_pipeline.predict(X_val)

        # Calculate cross-sectional Spearman Rank IC and top quintile Sharpe
        val_df = df.iloc[val_idx].copy()
        val_df["pred"] = val_preds
        oos_frames.append(val_df[["symbol", "trading_date", "pred"]])

        daily_ics = []
        for date, group in val_df.groupby("trading_date"):
            if len(group) >= 10 and group["pred"].std() > 1e-8:
                ic, _ = spearmanr(group["pred"], group[target_col])
                if not np.isnan(ic):
                    daily_ics.append(ic)

        mean_fold_ic = float(np.mean(daily_ics)) if daily_ics else 0.0
        fold_ics.append(mean_fold_ic)
        port_fold = evaluate_executable_portfolio(
            db_manager, val_df[["symbol", "trading_date", "pred"]], horizon_days=20, n_trials=cumulative_trials
        )
        fold_sh = float(port_fold["portfolio_sharpe"])
        fold_sharpes.append(fold_sh)
        logger.info(f"Fold {fold_idx + 1}/5 Out-of-Sample IC: {mean_fold_ic:.4f}, Executable Sharpe: {fold_sh:.4f}")

        if progress_callback:
            try:
                progress_callback(fold_idx + 1, len(folds), {
                    "fold": fold_idx + 1,
                    "validation_ic": round(mean_fold_ic, 4),
                    "validation_sharpe": round(fold_sh, 4)
                })
            except Exception as cb_err:
                logger.warning(f"Progress callback error in fold {fold_idx + 1}: {cb_err}")

    aggregate_ic = float(np.mean(fold_ics))
    aggregate_sharpe = float(np.mean(fold_sharpes))
    logger.info(f"Aggregate Walk-Forward Out-of-Sample IC: {aggregate_ic:.4f}, Sharpe: {aggregate_sharpe:.4f}")

    total_oos_samples = sum(len(v_i) for _, v_i in folds)
    oos_dates_count = len(set().union(*[set(df.iloc[v_i]["trading_date"].astype(str)) for _, v_i in folds])) if folds else 0

    # 3. Governance Gate Evaluation
    oos_combined = pd.concat(oos_frames, ignore_index=True) if oos_frames else pd.DataFrame()
    port_all = evaluate_executable_portfolio(db_manager, oos_combined, horizon_days=20, n_trials=cumulative_trials)
    if port_all.get("n_unresolved_trades", 0) > 0 or not port_all.get("evaluation_valid", False):
        logger.warning(
            f"Candidate NOT_PROMOTED: UNRESOLVED_TRADES (n_unresolved_trades={port_all.get('n_unresolved_trades', 0)})."
        )
        return None
    if total_oos_samples < MIN_OOS_SAMPLES or oos_dates_count < MIN_OOS_DATES:
        logger.warning(
            f"Candidate NOT_PROMOTED: INSUFFICIENT_COVERAGE (oos_samples={total_oos_samples}, oos_dates={oos_dates_count})."
        )
        return None
    if not port_all.get("dsr_valid", False) or port_all.get("n_excess_days", 0) < MIN_DSR_EVAL_DAYS:
        logger.warning(
            f"Candidate NOT_PROMOTED: INSUFFICIENT_DSR_OBSERVATIONS (excess_days={port_all.get('n_excess_days', 0)} < {MIN_DSR_EVAL_DAYS})."
        )
        return None
    if port_all.get("hac_dsr", 0.0) < MIN_HAC_DSR:
        logger.warning(
            f"Candidate NOT_PROMOTED: BELOW_HAC_DSR_HURDLE (hac_dsr={port_all.get('hac_dsr', 0.0):.4f} < {MIN_HAC_DSR})."
        )
        return None
    if aggregate_ic <= 0.02 or aggregate_sharpe <= 0.0:
        logger.warning(
            f"Candidate NOT_PROMOTED: Aggregate IC ({aggregate_ic:.4f}) or Executable Sharpe ({aggregate_sharpe:.4f}) "
            f"did not clear hurdle (IC > 0.02, Sharpe > 0.0)."
        )
        return None

    # Fit final champion model on full history up to evaluation cutoff
    final_pipeline = candidate_pipeline.fit(df[features], df[target_col])

    metrics = {
        "walk_forward_folds": len(folds),
        "validation_ic": round(aggregate_ic, 4),
        "validation_sharpe": round(aggregate_sharpe, 4),
        "aggregate_val_ic": round(aggregate_ic, 4),
        "aggregate_val_sharpe": round(aggregate_sharpe, 4),
        "fold_ics": [round(x, 4) for x in fold_ics],
        "fold_sharpes": [round(x, 4) for x in fold_sharpes],
        "algorithm": "HistGradientBoostingRegressor",
        "pipeline": "ColumnTransformer+SimpleImputer+HistGradientBoostingRegressor"
    }

    if registry_manager is None:
        registry_manager = ModelRegistryManager(db_manager)

    # 4. Register and Atomically Promote
    model_id = registry_manager.register_model(
        model_name="HistGradientBoosting_Alpha5D",
        model_version="3.0.0",
        task_type="REGRESSION",
        artifact_pipeline=final_pipeline,
        metrics=metrics,
        status="CANDIDATE"
    )

    promotion_success = registry_manager.promote_model(
        model_id=model_id,
        approved_by="STAGE_4_WALK_FORWARD_TOURNAMENT",
        min_ic_hurdle=0.02
    )

    if promotion_success:
        logger.info(f"Successfully promoted model '{model_id}' to active CHAMPION.")
        return model_id
    else:
        logger.error(f"Promotion failed at registry manager for '{model_id}'.")
        return None


def run_multi_horizon_tournament(
    db_manager: DatabaseManager,
    registry_manager: Optional[ModelRegistryManager] = None,
    horizon_days: int = 20,
    progress_callback: Optional[Callable[[int, int, Dict[str, Any]], None]] = None,
    n_trials: Optional[int] = None,
) -> Optional[str]:
    """
    Executes a 5-fold purged walk-forward cross-validation tournament for arbitrary horizon H in {5, 20, 60}.
    - For H=5: Purge window = 5 days, Embargo = 2 days
    - For H=20: Purge window = 20 days, Embargo = 5 days
    - For H=60: Purge window = 60 days, Embargo = 10 days
    """
    cumulative_multi_trials = (
        max(3, int(n_trials))
        if n_trials is not None
        else _record_trial_attempts(
            db_manager, "MultiHorizonTournament", [f"MultiHorizon_{horizon_days}D"], horizon_days
        )
    )
    if horizon_days == 20:
        return run_purged_walk_forward_tournament(
            db_manager=db_manager,
            registry_manager=registry_manager,
            progress_callback=progress_callback,
            n_trials=cumulative_multi_trials,
        )

    logger.info(f"Executing Multi-Horizon ({horizon_days}D) Walk-Forward Tournament...")

    df = load_clean_training_panel(db_manager, horizon_days=horizon_days)
    if len(df) < 5000:
        logger.error(f"Insufficient training observations for {horizon_days}D: {len(df)} rows.")
        return None

    features = [c for c in df.columns if c.startswith("factor_")]
    target_col = f"forward_relative_return_{horizon_days}d"
    if not features or target_col not in df.columns:
        logger.error(f"Required features or target column {target_col} missing from clean panel.")
        return None

    embargo_days = 2 if horizon_days == 5 else (10 if horizon_days == 60 else 5)
    folds = generate_walk_forward_folds(df, n_folds=5, horizon_days=horizon_days, embargo_days=embargo_days)
    if not folds:
        logger.error(f"Failed to construct walk-forward folds for {horizon_days}D.")
        return None

    annualization = np.sqrt(252 / horizon_days)

    # Candidate pipelines
    if horizon_days == 5:
        # Swing: short-term signals with L2 regularization
        candidate_pipeline = Pipeline([
            ("imputer", SimpleImputer(strategy="median")),
            ("regressor", Ridge(alpha=100.0))
        ])
        candidate_name = "Ridge_Alpha5D_5D"
        min_ic_hurdle = 0.015
        min_sharpe_hurdle = 0.70
    elif horizon_days == 60:
        # Long-horizon trend & drift
        candidate_pipeline = Pipeline([
            ("imputer", SimpleImputer(strategy="median")),
            ("regressor", HistGradientBoostingRegressor(
                max_iter=80,
                learning_rate=0.03,
                max_depth=3,
                min_samples_leaf=100,
                l2_regularization=10.0,
                random_state=42
            ))
        ])
        candidate_name = "HistGradientBoosting_Alpha5D_60D"
        min_ic_hurdle = 0.010
        min_sharpe_hurdle = 0.70
    else:
        raise ValueError(f"Unsupported horizon: {horizon_days}")

    fold_ics = []
    fold_sharpes = []
    oos_frames: List[pd.DataFrame] = []
    cumulative_trials = cumulative_multi_trials

    for fold_idx, (train_idx, val_idx) in enumerate(folds):
        X_train, y_train = df.iloc[train_idx][features], df.iloc[train_idx][target_col]
        X_val, y_val = df.iloc[val_idx][features], df.iloc[val_idx][target_col]

        candidate_pipeline.fit(X_train, y_train)
        val_preds = candidate_pipeline.predict(X_val)

        val_df = df.iloc[val_idx].copy()
        val_df["pred"] = val_preds
        oos_frames.append(val_df[["symbol", "trading_date", "pred"]])

        daily_ics = []
        for date, group in val_df.groupby("trading_date"):
            if len(group) >= 10 and group["pred"].std() > 1e-8:
                ic, _ = spearmanr(group["pred"], group[target_col])
                if not np.isnan(ic):
                    daily_ics.append(ic)

        mean_fold_ic = float(np.mean(daily_ics)) if daily_ics else 0.0
        fold_ics.append(mean_fold_ic)
        port_fold = evaluate_executable_portfolio(
            db_manager, val_df[["symbol", "trading_date", "pred"]], horizon_days=horizon_days, n_trials=cumulative_trials
        )
        fold_sh = float(port_fold["portfolio_sharpe"])
        fold_sharpes.append(fold_sh)
        logger.info(f"Horizon {horizon_days}D Fold {fold_idx + 1}/5: IC={mean_fold_ic:.4f}, Executable Sharpe={fold_sh:.4f}")

        if progress_callback:
            try:
                progress_callback(fold_idx + 1, len(folds), {
                    "horizon_days": horizon_days,
                    "fold": fold_idx + 1,
                    "validation_ic": round(mean_fold_ic, 4),
                    "validation_sharpe": round(fold_sh, 4)
                })
            except Exception as cb_err:
                logger.warning(f"Progress callback error: {cb_err}")

    aggregate_ic = float(np.mean(fold_ics))
    aggregate_sharpe = float(np.mean(fold_sharpes))
    logger.info(f"Horizon {horizon_days}D Aggregate Out-of-Sample IC: {aggregate_ic:.4f}, Sharpe: {aggregate_sharpe:.4f}")

    total_oos_samples = sum(len(v_i) for _, v_i in folds)
    oos_dates_count = len(set().union(*[set(df.iloc[v_i]["trading_date"].astype(str)) for _, v_i in folds])) if folds else 0

    oos_combined = pd.concat(oos_frames, ignore_index=True) if oos_frames else pd.DataFrame()
    port_all = evaluate_executable_portfolio(db_manager, oos_combined, horizon_days=horizon_days, n_trials=cumulative_trials)
    if port_all.get("n_unresolved_trades", 0) > 0 or not port_all.get("evaluation_valid", False):
        logger.warning(
            f"{horizon_days}D Candidate NOT_PROMOTED: UNRESOLVED_TRADES (n_unresolved_trades={port_all.get('n_unresolved_trades', 0)})."
        )
        return None
    if total_oos_samples < MIN_OOS_SAMPLES or oos_dates_count < MIN_OOS_DATES:
        logger.warning(
            f"{horizon_days}D Candidate NOT_PROMOTED: INSUFFICIENT_COVERAGE (oos_samples={total_oos_samples}, oos_dates={oos_dates_count})."
        )
        return None
    if not port_all.get("dsr_valid", False) or port_all.get("n_excess_days", 0) < MIN_DSR_EVAL_DAYS:
        logger.warning(
            f"{horizon_days}D Candidate NOT_PROMOTED: INSUFFICIENT_DSR_OBSERVATIONS (excess_days={port_all.get('n_excess_days', 0)} < {MIN_DSR_EVAL_DAYS})."
        )
        return None
    if port_all.get("hac_dsr", 0.0) < MIN_HAC_DSR:
        logger.warning(
            f"{horizon_days}D Candidate NOT_PROMOTED: BELOW_HAC_DSR_HURDLE (hac_dsr={port_all.get('hac_dsr', 0.0):.4f} < {MIN_HAC_DSR})."
        )
        return None
    if aggregate_ic < min_ic_hurdle or aggregate_sharpe < min_sharpe_hurdle:
        logger.warning(
            f"{horizon_days}D Candidate NOT_PROMOTED: Aggregate IC ({aggregate_ic:.4f}) or Executable Sharpe ({aggregate_sharpe:.4f}) "
            f"below hurdle (IC > {min_ic_hurdle}, Sharpe > {min_sharpe_hurdle})."
        )
        return None

    # Fit final champion on full panel
    final_pipeline = candidate_pipeline.fit(df[features], df[target_col])

    metrics = {
        "target_horizon_days": horizon_days,
        "walk_forward_folds": len(folds),
        "validation_ic": round(aggregate_ic, 4),
        "validation_sharpe": round(aggregate_sharpe, 4),
        "aggregate_val_ic": round(aggregate_ic, 4),
        "aggregate_val_sharpe": round(aggregate_sharpe, 4),
        "fold_ics": [round(x, 4) for x in fold_ics],
        "fold_sharpes": [round(x, 4) for x in fold_sharpes],
        "algorithm": candidate_name,
        "pipeline": str(candidate_pipeline)
    }

    if registry_manager is None:
        registry_manager = ModelRegistryManager(db_manager)

    model_id = registry_manager.register_model(
        model_name=candidate_name,
        model_version="1.0.0",
        task_type="REGRESSION",
        artifact_pipeline=final_pipeline,
        metrics=metrics,
        status="CANDIDATE",
        target_horizon_days=horizon_days
    )

    promotion_success = registry_manager.promote_model(
        model_id=model_id,
        approved_by=f"MULTI_HORIZON_TOURNAMENT_{horizon_days}D",
        min_ic_hurdle=min_ic_hurdle
    )

    if promotion_success:
        logger.info(f"Successfully promoted {horizon_days}D champion model '{model_id}'.")
        return model_id
    else:
        logger.error(f"Promotion failed for {horizon_days}D model '{model_id}'.")
        return None
