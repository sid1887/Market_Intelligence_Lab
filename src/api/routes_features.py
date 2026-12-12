"""
src/api/routes_features.py
Phase 6 Feature Endpoints:
  - Feature 1: Multi-Metric Watchlist Alert Rules & Transactional Outbox
  - Feature 2: Saved Screener Predicate Presets
  - Feature 3: Indian STCG/LTCG Tax-Loss Harvesting & Portfolio Risk Analytics
  - Feature 4: Backtest Rolling Sharpe/Alpha, Monthly Heatmap & Monte Carlo Cone
  - Feature 5: Sector Peer Quantile Strips
  - Feature 7: Live Alpha Factor IC Decay & TreeSHAP Waterfall
"""
from __future__ import annotations

import json
import os
import uuid
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
from fastapi import APIRouter, Body, Depends, HTTPException, Query

from src.api.security import verify_ui_session_or_api_key
from src.portfolio.fee_engine import calculate_order_charges
from src.portfolio.fifo_tax_compliance import (
    LTCG_FY_EXEMPTION_INR,
    LTCG_HOLDING_DAYS_THRESHOLD,
    indian_fy_label,
)
from src.quant.backtest_analytics import (
    compute_monte_carlo_cone,
    compute_monthly_returns_heatmap,
    compute_rolling_sharpe_alpha,
)
from src.storage.database import DatabaseManager
from src.tasks.alert_evaluator import evaluate_alert_rules

router = APIRouter(prefix="/api/v1", tags=["Features"])


def _get_db() -> DatabaseManager:
    return DatabaseManager(os.getenv("MIL_DATABASE_PATH", "data/market_lab.db"))


# ---------------------------------------------------------------------------
# Feature 1: Alert Rules & Transactional Notification Outbox
# ---------------------------------------------------------------------------

@router.get("/alerts/rules")
async def list_alert_rules() -> Dict[str, Any]:
    db = _get_db()
    with db.get_readonly_connection() as conn:
        rows = conn.execute("SELECT * FROM alert_rules ORDER BY created_at DESC").fetchall()
        return {"rules": [dict(r) for r in rows]}


@router.post("/alerts/rules", dependencies=[Depends(verify_ui_session_or_api_key)])
async def create_alert_rule(payload: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
    db = _get_db()
    rule_id = payload.get("rule_id") or f"rule_{uuid.uuid4().hex[:10]}"
    rule_name = str(payload.get("rule_name") or "Custom Quant Rule").strip()
    symbol = str(payload["symbol"]).strip().upper() if payload.get("symbol") else None
    cond_json = json.dumps(payload.get("condition") or {})
    cooldown = int(payload.get("cooldown_minutes") or 60)
    with db.get_connection() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO alert_rules (rule_id, symbol, rule_name, condition_json, cooldown_minutes, is_active)
            VALUES (?, ?, ?, ?, ?, 1)
            """,
            (rule_id, symbol, rule_name, cond_json, cooldown),
        )
        conn.commit()
    return {"status": "CREATED", "rule_id": rule_id}


@router.post("/alerts/evaluate", dependencies=[Depends(verify_ui_session_or_api_key)])
async def trigger_alert_evaluation() -> Dict[str, Any]:
    db = _get_db()
    with db.get_connection() as conn:
        return evaluate_alert_rules(conn)


@router.get("/alerts/outbox")
async def list_notification_outbox(limit: int = Query(50, ge=1, le=200)) -> Dict[str, Any]:
    db = _get_db()
    with db.get_readonly_connection() as conn:
        rows = conn.execute(
            "SELECT * FROM notification_outbox ORDER BY created_at DESC LIMIT ?", (limit,)
        ).fetchall()
        return {"notifications": [dict(r) for r in rows]}


# ---------------------------------------------------------------------------
# Feature 2: Saved Screener Predicate Presets
# ---------------------------------------------------------------------------

@router.get("/screener/presets")
async def list_screener_presets() -> Dict[str, Any]:
    db = _get_db()
    with db.get_readonly_connection() as conn:
        rows = conn.execute("SELECT * FROM saved_screener_presets ORDER BY updated_at DESC").fetchall()
        return {"presets": [dict(r) for r in rows]}


@router.post("/screener/presets", dependencies=[Depends(verify_ui_session_or_api_key)])
async def save_screener_preset(payload: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
    db = _get_db()
    preset_id = payload.get("preset_id") or f"preset_{uuid.uuid4().hex[:10]}"
    name = str(payload.get("name") or "Custom Screen").strip()
    desc = str(payload.get("description") or "").strip()
    ast_json = json.dumps(payload.get("predicate_ast") or {})
    sorts_json = json.dumps(payload.get("sorts") or [])
    with db.get_connection() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO saved_screener_presets (
                preset_id, name, description, predicate_ast_json, sorts_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, datetime('now'))
            """,
            (preset_id, name, desc, ast_json, sorts_json),
        )
        conn.commit()
    return {"status": "SAVED", "preset_id": preset_id}


# ---------------------------------------------------------------------------
# Feature 3: Indian STCG/LTCG Tax-Loss Harvesting & Portfolio Risk Analytics
# ---------------------------------------------------------------------------

@router.get("/portfolio/tax-harvesting", dependencies=[Depends(verify_ui_session_or_api_key)])
async def get_tax_harvesting_summary() -> Dict[str, Any]:
    db = _get_db()
    today_iso = date.today().isoformat()
    fy_lbl = indian_fy_label(today_iso)

    with db.get_readonly_connection() as conn:
        lots = conn.execute(
            "SELECT * FROM real_tax_lots WHERE remaining_qty > 0 ORDER BY acquired_date ASC"
        ).fetchall()
        realized = conn.execute(
            "SELECT tax_bucket, COALESCE(SUM(net_gain_inr), 0) AS total FROM real_closed_lot_matches WHERE financial_year = ? GROUP BY tax_bucket",
            (fy_lbl,),
        ).fetchall()
        ltcg_realized = sum(float(r["total"]) for r in realized if r["tax_bucket"] == "LTCG")
        stcg_realized = sum(float(r["total"]) for r in realized if r["tax_bucket"] == "STCG")

        candidates: List[Dict[str, Any]] = []
        for lot in lots:
            sym = str(lot["symbol"])
            px_row = conn.execute(
                "SELECT close FROM ohlcv_daily WHERE symbol = ? AND series = 'EQ' ORDER BY trading_date DESC LIMIT 1",
                (sym,),
            ).fetchone()
            if not px_row or not px_row[0]:
                continue
            ltp = float(px_row[0])
            qty = float(lot["remaining_qty"])
            cost = float(lot["cost_per_share_inr"])
            gross_unrealized = (ltp - cost) * qty
            sell_chg = calculate_order_charges("SELL", ltp * qty)
            net_unrealized = gross_unrealized - sell_chg.total_charges
            h_days = (date.today() - date.fromisoformat(str(lot["acquired_date"])[:10])).days
            bucket = "LTCG" if h_days > LTCG_HOLDING_DAYS_THRESHOLD else "STCG"
            candidates.append(
                {
                    "lot_id": lot["lot_id"],
                    "symbol": sym,
                    "acquired_date": lot["acquired_date"],
                    "holding_days": h_days,
                    "tax_bucket": bucket,
                    "qty": qty,
                    "cost_per_share": cost,
                    "ltp": ltp,
                    "exit_charges_inr": sell_chg.total_charges,
                    "net_unrealized_pnl_inr": round(net_unrealized, 2),
                    "harvest_action": "TAX_LOSS_HARVEST" if net_unrealized < -200.0 else (
                        "LTCG_EXEMPTION_HARVEST" if bucket == "LTCG" and net_unrealized > 0 and ltcg_realized < LTCG_FY_EXEMPTION_INR else "HOLD"
                    ),
                }
            )

    return {
        "financial_year": fy_lbl,
        "realized_stcg_inr": round(stcg_realized, 2),
        "realized_ltcg_inr": round(ltcg_realized, 2),
        "ltcg_fy_exemption_limit_inr": LTCG_FY_EXEMPTION_INR,
        "ltcg_exemption_remaining_inr": round(max(0.0, LTCG_FY_EXEMPTION_INR - max(0.0, ltcg_realized)), 2),
        "lots": candidates,
    }


@router.get("/portfolio/risk-analytics", dependencies=[Depends(verify_ui_session_or_api_key)])
async def get_portfolio_risk_analytics() -> Dict[str, Any]:
    db = _get_db()
    with db.get_readonly_connection() as conn:
        holdings = conn.execute(
            """
            SELECT h.symbol, h.qty, COALESCE(h.closing_rate, o.close, h.avg_buy_price) AS ltp,
                   COALESCE(s.sector, 'Unclassified') AS sector,
                   q.beta_60d_nifty, q.vol_20d_annualized
            FROM real_open_holdings h
            LEFT JOIN securities_master s ON h.symbol = s.symbol
            LEFT JOIN ohlcv_daily o ON h.symbol = o.symbol AND o.series = 'EQ'
              AND o.trading_date = (SELECT MAX(trading_date) FROM ohlcv_daily WHERE symbol = h.symbol AND series = 'EQ')
            LEFT JOIN quant_factors_daily q ON h.symbol = q.symbol
              AND q.trading_date = (SELECT MAX(trading_date) FROM quant_factors_daily WHERE symbol = h.symbol)
            WHERE h.qty > 0
            """
        ).fetchall()

    if not holdings:
        return {"total_market_value": 0.0, "hhi_concentration": 0.0, "weighted_beta": 0.0, "sector_weights": {}}

    vals = [float(r["qty"]) * float(r["ltp"] or 0.0) for r in holdings]
    total_val = sum(vals)
    if total_val <= 0:
        return {"total_market_value": 0.0, "hhi_concentration": 0.0, "weighted_beta": 0.0, "sector_weights": {}}

    weights = [v / total_val for v in vals]
    hhi = sum(w * w for w in weights)
    w_beta = sum(w * float(r["beta_60d_nifty"] or 1.0) for w, r in zip(weights, holdings))
    w_vol = sum(w * float(r["vol_20d_annualized"] or 0.25) for w, r in zip(weights, holdings))
    sec_weights: Dict[str, float] = {}
    for w, r in zip(weights, holdings):
        sec = str(r["sector"] or "Unclassified")
        sec_weights[sec] = round(sec_weights.get(sec, 0.0) + w * 100.0, 2)

    return {
        "total_market_value": round(total_val, 2),
        "positions_count": len(holdings),
        "hhi_concentration": round(hhi, 4),
        "weighted_beta": round(w_beta, 3),
        "weighted_annual_vol": round(w_vol, 4),
        "sector_weights": sec_weights,
    }


# ---------------------------------------------------------------------------
# Feature 4: Backtest Extended Analytics
# ---------------------------------------------------------------------------

@router.post("/backtest/analytics", dependencies=[Depends(verify_ui_session_or_api_key)])
async def compute_backtest_extended_analytics(payload: Dict[str, Any] = Body(...)) -> Dict[str, Any]:
    curve = payload.get("equity_curve") or []
    return {
        "rolling_series": compute_rolling_sharpe_alpha(curve),
        "monthly_heatmap": compute_monthly_returns_heatmap(curve),
        "monte_carlo_cone": compute_monte_carlo_cone(curve),
    }


# ---------------------------------------------------------------------------
# Feature 5: Sector Peer Quantile Strips
# ---------------------------------------------------------------------------

@router.get("/stocks/{symbol}/peer-quantiles")
async def get_peer_quantiles(symbol: str) -> Dict[str, Any]:
    sym = symbol.strip().upper()
    db = _get_db()
    with db.get_readonly_connection() as conn:
        sec_row = conn.execute("SELECT sector FROM securities_master WHERE symbol = ?", (sym,)).fetchone()
        if not sec_row or not sec_row["sector"]:
            raise HTTPException(status_code=404, detail=f"Sector not found for {sym}")
        sector = sec_row["sector"]
        latest_dt = conn.execute("SELECT MAX(trading_date) FROM quant_factors_daily").fetchone()[0]
        peers = conn.execute(
            """
            SELECT q.symbol, q.roe_pct, q.opm_pct, q.debt_to_equity, q.ttm_pe, q.ret_20d, q.amihud_illiq_20d
            FROM quant_factors_daily q
            JOIN securities_master s ON q.symbol = s.symbol
            WHERE s.sector = ? AND s.is_active = 1 AND q.trading_date = ?
            """,
            (sector, latest_dt),
        ).fetchall()

    metrics = {}
    target_row = next((dict(r) for r in peers if r["symbol"] == sym), {})
    for col in ("roe_pct", "opm_pct", "debt_to_equity", "ttm_pe", "ret_20d", "amihud_illiq_20d"):
        arr = np.array([float(r[col]) for r in peers if r[col] is not None], dtype=np.float64)
        if len(arr) == 0:
            continue
        t_val = target_row.get(col)
        pct_rank = float(np.mean(arr <= float(t_val)) * 100.0) if t_val is not None else None
        metrics[col] = {
            "min": round(float(np.min(arr)), 4),
            "p25": round(float(np.percentile(arr, 25)), 4),
            "p50": round(float(np.percentile(arr, 50)), 4),
            "p75": round(float(np.percentile(arr, 75)), 4),
            "max": round(float(np.max(arr)), 4),
            "target_value": round(float(t_val), 4) if t_val is not None else None,
            "target_percentile": round(pct_rank, 1) if pct_rank is not None else None,
            "peer_count": int(len(arr)),
        }
    return {"symbol": sym, "sector": sector, "as_of_date": latest_dt, "quantiles": metrics}


# ---------------------------------------------------------------------------
# Feature 7: Factor IC Decay Monitor & TreeSHAP Forecast Drivers
# ---------------------------------------------------------------------------

@router.get("/ml/ic-decay")
async def get_factor_ic_decay() -> Dict[str, Any]:
    db = _get_db()
    with db.get_readonly_connection() as conn:
        champs = conn.execute(
            """
            SELECT model_id, model_name, target_horizon_days, validation_ic, validation_sharpe, created_at
            FROM model_registry WHERE status = 'CHAMPION' ORDER BY target_horizon_days ASC
            """
        ).fetchall()
        runs = conn.execute(
            """
            SELECT run_id, model_family, horizon_days, oos_ic_mean, oos_rank_ic_mean,
                   oos_ic_ir, oos_hit_rate_pct, is_champion, trained_at
            FROM ml_training_runs ORDER BY trained_at DESC LIMIT 20
            """
        ).fetchall()
    return {
        "champions": [dict(r) for r in champs],
        "recent_runs": [dict(r) for r in runs],
    }


@router.get("/ml/forecast/{symbol}/shap")
async def get_symbol_shap_drivers(symbol: str) -> Dict[str, Any]:
    sym = symbol.strip().upper()
    from src.api.utils import DATABASE_PATH, sanitize_for_json
    from src.quant.ml_trainer import WalkForwardMLTrainer
    from src.storage.database import DatabaseManager

    trainer = WalkForwardMLTrainer(DatabaseManager(DATABASE_PATH))
    fc = trainer.predict_for_symbol(sym)
    is_valid = bool(isinstance(fc, dict) and fc.get("valid") is True)
    return sanitize_for_json({
        "symbol": sym,
        "forecast": fc if is_valid else None,
        "valid": is_valid,
        "status": fc.get("status") if isinstance(fc, dict) else "UNAVAILABLE",
        "reason": fc.get("reason") if isinstance(fc, dict) else "UNAVAILABLE",
    })
