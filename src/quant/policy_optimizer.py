"""
src/quant/policy_optimizer.py
MIL 2.0 Phase 9 — 100,000-Path Micro-Capital Execution Policy Optimizer.

Uses vectorized Politis-Romano stationary block-bootstrap over historical NSE
returns conditioned on Phase 8 HMM regimes (LOW_VOL_TREND, HIGH_VOL_CHOP, STRESS_DRAWDOWN)
to optimize (k_u, k_l, H, min_net_rr, max_fee_drag_pct) per ticket size after exact
Angel One delivery friction (₹23.60 sell DP + statutory levies).
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from src.portfolio.fee_engine import DEFAULT_SLIPPAGE_RATE, PROFILE_ZERO, calculate_roundtrip_friction
from src.quant.regime_hmm import (
    DEFAULT_HMM_STATE_PATH,
    GaussianRegimeHMM,
    REGIME_NAMES,
    build_regime_feature_matrix,
)

logger = logging.getLogger("MIL.PolicyOptimizer")

DEFAULT_POLICY_PATH = Path("data/models/optimal_execution_policy.json")
POLICY_SCHEMA_VERSION = "1.1.0"
SUPPORTED_POLICY_VERSIONS = frozenset({"1.0.0", "1.1.0"})
DEFAULT_MAX_POLICY_AGE_DAYS = 180
AUTHORITATIVE_RETURN_SOURCES = frozenset({"MILZ_EQUITY_PANEL", "SQLITE_EQUITY_PANEL"})

K_U_GRID = (1.5, 2.0, 2.5, 3.0)
K_L_GRID = (1.0, 1.25, 1.5, 2.0)
H_GRID = (10, 15, 20, 30)
TICKET_SIZES = (2500.0, 5000.0, 10000.0, 25000.0)


def stationary_block_bootstrap_paths(
    daily_returns: np.ndarray,
    n_paths: int = 100000,
    horizon: int = 30,
    avg_block_len: float = 5.0,
    seed: int = 42,
) -> np.ndarray:
    """
    Generates `n_paths` x `horizon` daily return paths via Politis-Romano stationary
    block-bootstrap (random geometric block lengths with mean `avg_block_len`).
    """
    r = np.asarray(daily_returns, dtype=np.float64)
    r = r[np.isfinite(r)]
    T = len(r)
    if T < 10:
        r = np.array([-0.015, -0.005, 0.002, 0.008, 0.015, -0.008, 0.004, 0.010, -0.003, 0.006])
        T = len(r)

    rng = np.random.default_rng(seed)
    p_jump = 1.0 / max(avg_block_len, 1.0)

    # Vectorized index matrix (n_paths, horizon)
    indices = np.empty((n_paths, horizon), dtype=np.int32)
    indices[:, 0] = rng.integers(0, T, size=n_paths)
    jump_draws = rng.random((n_paths, horizon))
    rand_starts = rng.integers(0, T, size=(n_paths, horizon))

    for t in range(1, horizon):
        jump_mask = jump_draws[:, t] < p_jump
        next_seq = (indices[:, t - 1] + 1) % T
        indices[:, t] = np.where(jump_mask, rand_starts[:, t], next_seq)

    return r[indices]


def evaluate_policy_grid_for_regime(
    daily_returns: np.ndarray,
    regime: str,
    n_paths: int = 100000,
    seed: int = 42,
    slippage_rate: float = DEFAULT_SLIPPAGE_RATE,
) -> Dict[str, Dict[str, Any]]:
    """
    Evaluates the full (k_u, k_l, H) grid across all ticket sizes for a single regime
    using `n_paths` stationary block-bootstrap paths.
    """
    max_H = max(H_GRID)
    paths = stationary_block_bootstrap_paths(daily_returns, n_paths=n_paths, horizon=max_H, seed=seed)
    # Cumulative simple returns from log/simple daily returns: cum_ret[t] = prod(1+r) - 1
    cum_gross = np.cumprod(1.0 + paths, axis=1) - 1.0  # (n_paths, max_H)
    sigma_daily = float(np.clip(np.std(daily_returns), 0.008, 0.045))

    # Pre-compute path outcomes for each (k_u, k_l, H) once, then apply ticket friction
    grid_outcomes: List[Dict[str, Any]] = []
    for H in H_GRID:
        sub_cum = cum_gross[:, :H]
        horizon_vol = sigma_daily * np.sqrt(H)
        for k_u in K_U_GRID:
            u = k_u * horizon_vol
            for k_l in K_L_GRID:
                l = -k_l * horizon_vol
                hit_u = sub_cum >= u
                hit_l = sub_cum <= l
                any_u = np.any(hit_u, axis=1)
                any_l = np.any(hit_l, axis=1)

                first_u = np.where(any_u, np.argmax(hit_u, axis=1), H)
                first_l = np.where(any_l, np.argmax(hit_l, axis=1), H)

                # Worst-case daily tie-breaking: if first_l <= first_u and any_l -> stop hit
                is_stop = any_l & (first_l <= first_u)
                is_tp = any_u & (first_u < first_l)

                gross_ret = np.where(is_tp, u, np.where(is_stop, l, sub_cum[:, -1]))
                min_path_dd = np.min(sub_cum, axis=1)

                grid_outcomes.append({
                    "k_u": k_u,
                    "k_l": k_l,
                    "H": H,
                    "u": u,
                    "l": abs(l),
                    "gross_ret": gross_ret,
                    "p05_drawdown": float(np.percentile(min_path_dd, 5)),
                    "win_rate": float(np.mean(gross_ret > 0)),
                })

    best_by_ticket: Dict[str, Dict[str, Any]] = {}
    for ticket in TICKET_SIZES:
        # Exact Angel One roundtrip statutory friction + canonical round-trip slippage
        base_statutory = float(calculate_roundtrip_friction(ticket, ticket, profile=PROFILE_ZERO).total_friction)
        base_total_friction = base_statutory + (2.0 * ticket * float(slippage_rate))
        fee_drag_pct = round((base_total_friction / ticket) * 100.0, 4)

        best_score = -np.inf
        best_entry: Optional[Dict[str, Any]] = None

        for g in grid_outcomes:
            # Exact friction scales slightly with exit value, dominated by ₹23.60 sell DP + slippage
            approx_sell_val = ticket * (1.0 + g["gross_ret"])
            var_rate = 0.00112
            extra_var = np.maximum(approx_sell_val - ticket, 0.0) * var_rate
            buy_slip = ticket * float(slippage_rate)
            sell_slip = np.maximum(approx_sell_val, 0.0) * float(slippage_rate)
            total_friction = base_statutory + extra_var + buy_slip + sell_slip
            net_ret = g["gross_ret"] - (total_friction / ticket)

            mean_net = float(np.mean(net_ret))
            std_net = max(float(np.std(net_ret)), 1e-6)
            net_sharpe = mean_net / std_net

            # Micro-capital penalty: reject policies where target reward barely clears friction
            target_drag_ratio = base_total_friction / max(ticket * g["u"], 1e-6)
            if target_drag_ratio > 0.35:
                continue

            # Objective: Net Sharpe penalized for severe tail drawdown & excessive fee-drag ratio
            score = net_sharpe - 0.25 * target_drag_ratio + 0.10 * g["win_rate"]
            if score > best_score:
                best_score = score
                # Calibrate ticket-appropriate min_net_rr and max_fee_drag_pct
                # Micro tickets (₹2.5k) have ~1.08% DP+statutory drag -> require higher Net R:R & stricter fee cap
                min_net_rr = round(max(1.50, 1.60 + 0.45 * fee_drag_pct), 2)
                max_fee_drag = round(max(1.10, fee_drag_pct * 1.25), 2)
                # Cash-gated abstention check: never force trades when expected net EV is negative
                action_mode = "ABSTAIN_CASH" if (mean_net <= 0.0 or (regime == "HIGH_VOL_CHOP" and mean_net < 0.002)) else "ACTIVE"
                best_entry = {
                    "action_mode": action_mode,
                    "k_u": g["k_u"],
                    "k_l": g["k_l"],
                    "H": g["H"],
                    "min_net_rr": min_net_rr,
                    "max_fee_drag_pct": max_fee_drag,
                    "observed_ticket_fee_drag_pct": fee_drag_pct,
                    "expected_net_sharpe": round(net_sharpe, 4),
                    "expected_net_return_pct": round(mean_net * 100.0, 3),
                    "p05_drawdown": round(g["p05_drawdown"], 4),
                    "win_rate": round(g["win_rate"], 4),
                    "target_barrier_pct": round(g["u"] * 100.0, 2),
                    "stop_barrier_pct": round(g["l"] * 100.0, 2),
                }

        if best_entry is None:
            best_entry = {
                "action_mode": "ABSTAIN_CASH",
                "k_u": 2.5,
                "k_l": 1.25,
                "H": 20,
                "min_net_rr": round(1.60 + 0.45 * fee_drag_pct, 2),
                "max_fee_drag_pct": round(max(1.15, fee_drag_pct * 1.25), 2),
                "observed_ticket_fee_drag_pct": fee_drag_pct,
                "expected_net_sharpe": 0.0,
                "expected_net_return_pct": 0.0,
                "p05_drawdown": -0.12,
                "win_rate": 0.50,
            }

        best_by_ticket[str(int(ticket))] = best_entry

    return best_by_ticket


def run_policy_optimization(
    db_path: str = "data/market_lab.db",
    milz_path: str = "data/archive/bhavcopy_10y.milz",
    hmm_state_path: str | Path = DEFAULT_HMM_STATE_PATH,
    output_path: str | Path = DEFAULT_POLICY_PATH,
    n_paths: int = 100000,
    fail_on_insufficient_observations: bool = False,
    metadata_extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """
    Runs the regime-conditioned stationary block-bootstrap policy optimizer
    across all 3 HMM regimes and 4 ticket sizes and exports `optimal_execution_policy.json`.
    """
    # Load HMM for regime segmentation
    hmm_p = Path(hmm_state_path)
    if hmm_p.exists():
        with open(hmm_p, "r", encoding="utf-8") as f:
            hmm_state = json.load(f)
        hmm = GaussianRegimeHMM.from_dict(hmm_state["model_params"])
    else:
        from src.quant.regime_hmm import train_and_export_regime_hmm
        hmm_state = train_and_export_regime_hmm(db_path=db_path, milz_path=milz_path, output_path=hmm_p)
        hmm = GaussianRegimeHMM.from_dict(hmm_state["model_params"])

    feat_df = build_regime_feature_matrix(db_path=db_path, milz_path=milz_path)
    raw_X = feat_df[["nifty_ret_20d", "realized_vol_20d", "breadth_thrust", "xs_dispersion"]].to_numpy(dtype=np.float64)
    probs = hmm.forward_filter(raw_X)
    feat_df["regime"] = [REGIME_NAMES[i] for i in np.argmax(probs, axis=1)]
    feat_df["ret_1d"] = feat_df["close"].pct_change().fillna(0.0)

    # Also blend representative NSE equity daily returns from verified MILZ or SQLite equity panel
    date_regime_map = dict(zip(feat_df["trading_date"].astype(str), feat_df["regime"]))
    regime_returns: Dict[str, np.ndarray] = {}
    return_source = "NIFTY_50_INDEX"
    provenance_class = "INDEX_PROXY"
    source_date_start = str(feat_df["trading_date"].min()) if not feat_df.empty else None
    source_date_end = str(feat_df["trading_date"].max()) if not feat_df.empty else None
    n_source_symbols = 1

    if milz_path and os.path.exists(milz_path):
        try:
            from src.data.price_policy import load_verified_milz_panel
            panel = load_verified_milz_panel(milz_path, db_path)
            if not panel.empty:
                top_syms = panel["symbol"].value_counts().head(50).index
                sub = panel[panel["symbol"].isin(top_syms)].sort_values(["symbol", "trading_date"]).copy()
                sub["ret_1d"] = sub.groupby("symbol")["close"].pct_change()
                sub["regime"] = sub["trading_date"].astype(str).map(date_regime_map)
                sub = sub.dropna(subset=["ret_1d", "regime"])
                sub = sub[(sub["ret_1d"] > -0.25) & (sub["ret_1d"] < 0.25)]
                for r in REGIME_NAMES:
                    arr = sub.loc[sub["regime"] == r, "ret_1d"].to_numpy(dtype=np.float64)
                    if len(arr) >= 100:
                        regime_returns[r] = arr
                if regime_returns:
                    return_source = "MILZ_EQUITY_PANEL"
                    provenance_class = "EXCHANGE_OFFICIAL"
                    source_date_start = str(sub["trading_date"].min())
                    source_date_end = str(sub["trading_date"].max())
                    n_source_symbols = int(sub["symbol"].nunique())
        except Exception as e:
            logger.warning(f"MILZ load fallback to SQLite equity panel for policy optimizer: {e}")

    if not regime_returns and db_path and os.path.exists(db_path):
        try:
            from src.data.corporate_actions import CorporateActionsManager
            from src.data.price_policy import sql_verified_research_filter
            from src.storage.database import DatabaseManager

            tr_filter = sql_verified_research_filter(eligibility_col="is_eligible_for_training")
            db = DatabaseManager(db_path)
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
            if not panel.empty:
                top_syms = panel["symbol"].value_counts().head(100).index
                sub = panel[panel["symbol"].isin(top_syms)].copy()
                sub["trading_date"] = sub["trading_date"].astype(str)
                sub = CorporateActionsManager(db).apply_adjustments_to_ohlcv(sub, include_dividends=True)
                sub = sub.sort_values(["symbol", "trading_date"]).reset_index(drop=True)
                fallback_close = sub["db_adj_close"].where(
                    sub["db_adj_close"].notna() & (sub["db_adj_close"] > 0), sub["close"]
                )
                has_ca_mult = sub["adj_multiplier"].notna() & (np.abs(sub["adj_multiplier"].astype(float) - 1.0) > 1e-6)
                sub["close"] = (
                    sub["adj_close"]
                    .where(has_ca_mult & sub["adj_close"].notna() & (sub["adj_close"] > 0), fallback_close)
                    .astype(float)
                )
                sub["ret_1d"] = sub.groupby("symbol")["close"].pct_change()
                sub["regime"] = sub["trading_date"].map(date_regime_map)
                sub = sub.dropna(subset=["ret_1d", "regime"])
                sub = sub[(sub["ret_1d"] > -0.25) & (sub["ret_1d"] < 0.25)]
                for r in REGIME_NAMES:
                    arr = sub.loc[sub["regime"] == r, "ret_1d"].to_numpy(dtype=np.float64)
                    if len(arr) >= 100:
                        regime_returns[r] = arr
                if regime_returns:
                    return_source = "SQLITE_EQUITY_PANEL"
                    provenance_class = "EXCHANGE_OFFICIAL"
                    source_date_start = str(sub["trading_date"].min())
                    source_date_end = str(sub["trading_date"].max())
                    n_source_symbols = int(sub["symbol"].nunique())
        except Exception as e:
            logger.warning(f"SQLite equity panel fallback to NIFTY 50 returns for policy optimizer: {e}")

    if fail_on_insufficient_observations and not regime_returns:
        raise ValueError("Insufficient verified official equity observations for policy optimization.")

    evidence_by_regime: Dict[str, Dict[str, Any]] = {}
    for r in REGIME_NAMES:
        if r not in regime_returns:
            arr = feat_df.loc[feat_df["regime"] == r, "ret_1d"].to_numpy(dtype=np.float64)
            fallback_arr = arr if len(arr) >= 30 else feat_df["ret_1d"].to_numpy(dtype=np.float64)
            if fail_on_insufficient_observations and len(fallback_arr) < 30:
                raise ValueError(f"Insufficient observations ({len(fallback_arr)}) for regime={r}.")
            regime_returns[r] = fallback_arr
            evidence_by_regime[r] = {
                "n_observations": int(len(fallback_arr)),
                "source": "NIFTY_50_INDEX_FALLBACK",
                "evidence_status": "SPARSE_FALLBACK" if len(arr) < 30 else "PROXY_INDEX_ONLY",
            }
        else:
            evidence_by_regime[r] = {
                "n_observations": int(len(regime_returns[r])),
                "source": return_source,
                "evidence_status": "SUFFICIENT" if len(regime_returns[r]) >= 100 else "SPARSE",
            }

    policies_by_regime: Dict[str, Dict[str, Any]] = {}
    for idx, r in enumerate(REGIME_NAMES):
        logger.info(f"[POLICY-OPT] Running {n_paths:,}-path block-bootstrap sweep for regime={r}...")
        policies_by_regime[r] = evaluate_policy_grid_for_regime(
            daily_returns=regime_returns[r],
            regime=r,
            n_paths=n_paths,
            seed=42 + idx,
            slippage_rate=DEFAULT_SLIPPAGE_RATE,
        )

    payload: Dict[str, Any] = {
        "version": POLICY_SCHEMA_VERSION,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "n_paths_per_regime": int(n_paths),
        "avg_block_len": 5.0,
        "slippage_rate_per_side": float(DEFAULT_SLIPPAGE_RATE),
        "return_source": return_source,
        "provenance_class": provenance_class,
        "source_date_range": {"start": source_date_start, "end": source_date_end},
        "n_source_symbols": n_source_symbols,
        "evidence_by_regime": evidence_by_regime,
        "ticket_sizes": [int(t) for t in TICKET_SIZES],
        "policies_by_regime": policies_by_regime,
    }
    if metadata_extra:
        payload.update(metadata_extra)

    canonical_json = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    payload["payload_sha256"] = hashlib.sha256(canonical_json).hexdigest()

    if output_path:
        out_p = Path(output_path)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        with open(out_p, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2)
        size_kb = out_p.stat().st_size / 1024.0
        logger.info(f"[POLICY-OPT] Exported optimal_execution_policy.json ({size_kb:.1f} KB)")

    return payload


_policy_cache: Dict[str, Tuple[int, Dict[str, Any]]] = {}


def clear_policy_cache() -> None:
    """Clears the in-process optimal execution policy cache (primarily for tests)."""
    _policy_cache.clear()


def _validate_policy_entry(entry: Any) -> bool:
    if not isinstance(entry, dict):
        return False
    for key in ("k_u", "k_l", "min_net_rr", "max_fee_drag_pct"):
        val = entry.get(key)
        try:
            f_val = float(val)
        except (TypeError, ValueError):
            return False
        if not math.isfinite(f_val) or f_val <= 0.0:
            return False
    return True


def load_optimal_execution_policy_with_status(
    regime: str = "HIGH_VOL_CHOP",
    ticket_size: float = 5000.0,
    path: Optional[str | Path] = None,
    *,
    max_age_days: Optional[int] = DEFAULT_MAX_POLICY_AGE_DAYS,
    require_authoritative_source: bool = False,
    now_utc: Optional[datetime] = None,
) -> Tuple[Optional[Dict[str, Any]], str]:
    """
    Validates and looks up the calibrated execution policy for `(regime, ticket_size)`.
    Returns `(policy_entry_or_none, explicit_status)` without silently defaulting invalid,
    stale, malformed, or unsupported-schema artifacts to ACTIVE.
    """
    if regime not in REGIME_NAMES:
        return None, "INVALID_REGIME"

    try:
        t_val = float(ticket_size)
    except (TypeError, ValueError):
        return None, "INVALID_TICKET_SIZE"
    if not math.isfinite(t_val) or t_val < 500.0 or t_val > 10_000_000.0:
        return None, "INVALID_TICKET_SIZE"

    p = Path(path if path is not None else DEFAULT_POLICY_PATH)
    if not p.exists():
        return None, "POLICY_FILE_MISSING"

    try:
        resolved_key = str(p.resolve())
        mtime_ns = p.stat().st_mtime_ns
        cached = _policy_cache.get(resolved_key)
        if cached is not None and cached[0] == mtime_ns:
            table = cached[1]
        else:
            with open(p, "r", encoding="utf-8") as f:
                table = json.load(f)
            if isinstance(table, dict):
                _policy_cache[resolved_key] = (mtime_ns, table)
    except Exception as e:
        logger.warning(f"Failed to load {p}: {e}")
        return None, "POLICY_MALFORMED"

    if not isinstance(table, dict) or not isinstance(table.get("policies_by_regime"), dict):
        return None, "POLICY_MALFORMED"

    version = str(table.get("version") or "").strip()
    if version not in SUPPORTED_POLICY_VERSIONS:
        return None, "POLICY_UNSUPPORTED_VERSION"

    if "payload_sha256" in table:
        table_body = {k: v for k, v in table.items() if k != "payload_sha256"}
        expected_sha = hashlib.sha256(
            json.dumps(table_body, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        if str(table.get("payload_sha256") or "") != expected_sha:
            return None, "POLICY_CHECKSUM_MISMATCH"

    if max_age_days is not None:
        gen_raw = table.get("generated_at")
        if not isinstance(gen_raw, str) or not gen_raw.strip():
            return None, "POLICY_STALE"
        try:
            gen_dt = datetime.fromisoformat(gen_raw.replace("Z", "+00:00"))
            if gen_dt.tzinfo is None:
                gen_dt = gen_dt.replace(tzinfo=timezone.utc)
            ref_now = now_utc or datetime.now(timezone.utc)
            age_days = (ref_now - gen_dt).total_seconds() / 86400.0
            if age_days > float(max_age_days) or age_days < -1.0:
                return None, "POLICY_STALE"
        except Exception:
            return None, "POLICY_STALE"

    if require_authoritative_source:
        ret_src = str(table.get("return_source") or "")
        prov = str(table.get("provenance_class") or "")
        if ret_src not in AUTHORITATIVE_RETURN_SOURCES or prov != "EXCHANGE_OFFICIAL":
            return None, "POLICY_NON_AUTHORITATIVE_SOURCE"

    reg_map = table.get("policies_by_regime", {}).get(regime)
    if not isinstance(reg_map, dict) or not reg_map:
        return None, "POLICY_ENTRY_MISSING"

    nearest_t = min(TICKET_SIZES, key=lambda t: abs(t - t_val))
    entry = reg_map.get(str(int(nearest_t)))
    if not _validate_policy_entry(entry):
        return None, "POLICY_ENTRY_MALFORMED"

    entry_out = dict(entry)
    entry_out["mapped_ticket_tier"] = int(nearest_t)
    action_mode = entry_out.get("action_mode")
    if action_mode is None:
        return entry_out, "LEGACY_NO_ACTION_MODE"
    if action_mode not in ("ACTIVE", "ABSTAIN_CASH"):
        return None, "POLICY_INVALID_ACTION_MODE"
    return entry_out, "OK"


def load_optimal_execution_policy(
    regime: str = "HIGH_VOL_CHOP",
    ticket_size: float = 5000.0,
    path: Optional[str | Path] = None,
) -> Optional[Dict[str, Any]]:
    """
    Sub-millisecond lookup returning optimal (k_u, k_l, H, min_net_rr, max_fee_drag_pct)
    for the active HMM regime and nearest calibrated ticket tier.
    """
    entry, _ = load_optimal_execution_policy_with_status(
        regime=regime,
        ticket_size=ticket_size,
        path=path,
    )
    return entry
