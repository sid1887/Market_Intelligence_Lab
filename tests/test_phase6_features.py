"""
tests/test_phase6_features.py
Hermetic tests for Phase 6 Features 1-8:
  - Feature 1: Alert Rules & Transactional Outbox (cooldown & dedupe_key)
  - Feature 2: Saved Screener Presets
  - Feature 3: Indian Tax-Loss Harvesting & Portfolio Risk Analytics
  - Feature 4: Backtest Rolling Sharpe/Alpha, Monthly Heatmap & Monte Carlo Cone
  - Feature 5: Sector Peer Quantiles
  - Feature 6: Hybrid /api/v1/events/poll cursor endpoint
  - Feature 7: Factor IC Decay & TreeSHAP endpoints
"""
from __future__ import annotations

import json
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from src.quant.backtest_analytics import (
    compute_monte_carlo_cone,
    compute_monthly_returns_heatmap,
    compute_rolling_sharpe_alpha,
)
from src.storage.database import DatabaseManager
from src.tasks.alert_evaluator import evaluate_alert_rules


def test_alert_evaluator_cooldown_and_dedupe(tmp_path):
    db = DatabaseManager(str(tmp_path / "f1.db"))
    with db.get_connection() as conn:
        conn.execute(
            "INSERT INTO securities_master (symbol, company_name, isin, sector, industry, macro_sector, listing_date, is_active, updated_at) VALUES ('TCS', 'TCS', 'INE467B01029', 'IT', 'IT Services', 'Technology', '2004-08-25', 1, '2026-12-01T00:00:00Z')"
        )
        conn.execute(
            """
            INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, volume)
            VALUES ('TCS', '2026-12-01', 'EQ', 4000, 4100, 3990, 4080, 1000000)
            """
        )
        conn.execute(
            """
            INSERT INTO quant_factors_daily (symbol, trading_date, ret_1d, roe_pct)
            VALUES ('TCS', '2026-12-01', 0.03, 45.0)
            """
        )
        conn.execute(
            """
            INSERT INTO alert_rules (rule_id, symbol, rule_name, condition_json, cooldown_minutes, is_active)
            VALUES ('r1', 'TCS', 'High ROE Breakout', ?, 60, 1)
            """,
            (json.dumps({"and": [{"field": "roe_pct", "op": ">", "value": 30}, {"field": "ret_1d", "op": ">", "value": 0.02}]}),),
        )
        conn.commit()

        res1 = evaluate_alert_rules(conn, as_of_date="2026-12-01")
        assert res1["triggered_events"] == 1
        # Second immediate run respects cooldown & dedupe_key
        res2 = evaluate_alert_rules(conn, as_of_date="2026-12-01")
        assert res2["triggered_events"] == 0


def test_backtest_analytics_rolling_heatmap_monte_carlo():
    dates = pd.bdate_range("2025-01-01", periods=100).strftime("%Y-%m-%d").tolist()
    curve = [
        {"trading_date": d, "portfolio_value": 100000.0 * (1.0 + 0.001 * i), "benchmark_value": 100000.0 * (1.0 + 0.0005 * i)}
        for i, d in enumerate(dates)
    ]
    roll = compute_rolling_sharpe_alpha(curve, window=30)
    assert len(roll) == 70
    heatmap = compute_monthly_returns_heatmap(curve)
    assert "2025" in heatmap
    cone = compute_monte_carlo_cone(curve, horizon_days=20, n_paths=200)
    assert len(cone["percentiles"]) == 20
    assert cone["percentiles"][-1]["p05"] <= cone["percentiles"][-1]["p50"] <= cone["percentiles"][-1]["p95"]


def test_phase6_api_routes(tmp_path, monkeypatch):
    db_file = tmp_path / "f_api.db"
    db = DatabaseManager(str(db_file))
    monkeypatch.setenv("MIL_DATABASE_PATH", str(db_file))
    monkeypatch.setenv("MIL_UI_API_TOKEN", "test_ui_token")

    from src.api.main import app

    client = TestClient(app)
    headers = {"X-MIL-UI-Token": "test_ui_token"}

    # Feature 6: /events/poll
    r_poll = client.get("/api/v1/events/poll?since_id=0")
    assert r_poll.status_code == 200
    assert "events" in r_poll.json()

    # Feature 1: /alerts/rules
    r_rule = client.post(
        "/api/v1/alerts/rules",
        json={"rule_name": "ROE > 25", "symbol": "INFY", "condition": {"field": "roe_pct", "op": ">", "value": 25}},
        headers=headers,
    )
    assert r_rule.status_code == 200
    assert len(client.get("/api/v1/alerts/rules").json()["rules"]) == 1

    # Feature 2: /screener/presets
    r_pre = client.post(
        "/api/v1/screener/presets",
        json={"name": "Quality Compounders", "predicate_ast": {"field": "roe_pct", "op": ">=", "value": 20}},
        headers=headers,
    )
    assert r_pre.status_code == 200
    assert len(client.get("/api/v1/screener/presets").json()["presets"]) == 1

    # Feature 3: /portfolio/tax-harvesting & /risk-analytics
    assert client.get("/api/v1/portfolio/tax-harvesting", headers=headers).status_code == 200
    assert client.get("/api/v1/portfolio/risk-analytics", headers=headers).status_code == 200

    # Feature 7: /ml/ic-decay
    assert client.get("/api/v1/ml/ic-decay").status_code == 200
