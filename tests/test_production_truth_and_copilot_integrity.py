import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pandas as pd
import pytest
from fastapi.testclient import TestClient

from src.api import main as api_main
from src.api import routes_market
from src.copilot.deliberation import MultiAgentDeliberationEngine
from src.copilot.distiller import store_teacher_trace
from src.copilot.llm_client import call_llm_completion, sanitize_assistant_output
from src.copilot.mcp_bridge import QuantMCPBridge
from src.copilot.memory_store import CopilotMemoryStore
from src.storage.database import DatabaseManager


SENTINEL = "PRIVATE_PLANNING_SENTINEL"
SCRATCHPAD_SAMPLE = (
    "We need to produce a direct alpha brief for FINEORG. Follow rules: direct answer first. "
    "Let's craft answer. Breakeven = 6406 + 23.60 = 6429.60? "
    f"{SENTINEL} Let's produce final."
)


def _make_disposable_db(tmp_path: Path) -> DatabaseManager:
    db_path = tmp_path / "truth_copilot.db"
    db = DatabaseManager(str(db_path))
    with db.write_transaction() as conn:
        conn.execute(
            "INSERT INTO securities_master (symbol, company_name, isin, sector, industry, macro_sector, is_active, updated_at, instrument_type) "
            "VALUES ('FINEORG', 'Fine Organic Industries', 'INE686Y01026', 'Chemicals', 'Specialty Chemicals', 'Commodities', 1, '2026-12-11T00:00:00Z', 'EQ')"
        )
        conn.execute(
            "INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume, source, provenance_class, data_status, price_basis, is_synthetic, is_eligible_for_live_analytics) "
            "VALUES ('FINEORG', '2026-12-11', 'EQ', 6400, 6450, 6380, 6406, 6406, 50000, 'nse_bhavcopy', 'EXCHANGE_OFFICIAL', 'final_settled', 'RAW_EXCHANGE', 0, 1)"
        )
        conn.execute(
            "INSERT INTO quant_factors_daily (symbol, trading_date, ret_1d, ret_5d, ret_20d, sma_20, roe_pct, debt_to_equity, ttm_pe, opm_pct, beta_60d_nifty, volatility_annualized, is_orphaned) "
            "VALUES ('FINEORG', '2026-12-11', 0.01, -0.02, NULL, 6350, 24.5, 0.52, 35.7, 22.1, NULL, NULL, 0)"
        )
    return db


def test_sanitize_assistant_output_strips_tags_and_rejects_scratchpad():
    assert sanitize_assistant_output(f"<think>{SENTINEL}</think>**Final answer.**") == "**Final answer.**"
    assert sanitize_assistant_output(f"**Final answer.**<thought>{SENTINEL}") == "**Final answer.**"
    assert sanitize_assistant_output(SCRATCHPAD_SAMPLE) == ""
    assert sanitize_assistant_output("**FINEORG closed at ₹6,406.00 on 2026-12-11.**") == "**FINEORG closed at ₹6,406.00 on 2026-12-11.**"


def test_groq_reasoning_field_and_gemini_thought_parts_never_leak(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "test-groq-key")
    monkeypatch.setenv("GEMINI_API_KEY", "test-gemini-key")

    groq_resp = MagicMock()
    groq_resp.status_code = 200
    groq_resp.headers = {}
    groq_resp.json.return_value = {
        "choices": [{"message": {"content": "", "reasoning": SCRATCHPAD_SAMPLE}}],
        "usage": {"prompt_tokens": 100, "completion_tokens": 200, "total_tokens": 300},
    }

    gemini_resp = MagicMock()
    gemini_resp.status_code = 200
    gemini_resp.headers = {}
    gemini_resp.json.return_value = {
        "candidates": [
            {
                "content": {
                    "parts": [
                        {"thought": True, "text": SENTINEL},
                        {"text": "**FINEORG total liabilities are unavailable; D/E is 0.52x.**"},
                    ]
                }
            }
        ],
        "usageMetadata": {"promptTokenCount": 50, "candidatesTokenCount": 20, "totalTokenCount": 70},
    }

    async def _fake_post(self, url, **kwargs):
        if "groq.com" in str(url):
            return groq_resp
        return gemini_resp

    monkeypatch.setattr("httpx.AsyncClient.post", _fake_post)
    out = asyncio.run(call_llm_completion([{"role": "user", "content": "any liabilities?"}]))
    assert out is not None
    assert SENTINEL not in out
    assert "We need to produce" not in out
    assert "D/E is 0.52x" in out


def test_sentinel_blocked_from_memory_distiller_and_deliberation(tmp_path, monkeypatch):
    db = _make_disposable_db(tmp_path)
    mem = CopilotMemoryStore(db)

    assert mem.record_episode(["FINEORG"], "THESIS", SCRATCHPAD_SAMPLE) == 0
    assert mem.distill_and_record_turn("Direct Alpha Brief for FINEORG", "FINEORG", SCRATCHPAD_SAMPLE) is None
    assert store_teacher_trace(
        db_manager=db,
        intent="DIRECT_QA",
        symbol="FINEORG",
        user_prompt="Direct Alpha Brief for FINEORG",
        teacher_model="groq:openai/gpt-oss-120b",
        teacher_response=SCRATCHPAD_SAMPLE,
    ) is False

    with db.get_connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM copilot_memory_episodes").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM copilot_distillation_corpus").fetchone()[0] == 0

    monkeypatch.setenv("GROQ_API_KEY", "test-key")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(
        "src.copilot.deliberation.call_llm_completion",
        AsyncMock(return_value=SCRATCHPAD_SAMPLE),
    )

    engine = MultiAgentDeliberationEngine(db)
    monkeypatch.setattr(
        engine,
        "_build_grounded_context",
        lambda symbols, context_override=None: {
            "symbol": "FINEORG",
            "primary_symbol": "FINEORG",
            "symbols": ["FINEORG"],
            "company_name": "Fine Organic Industries",
            "current_price": 6406.0,
            "as_of_date": "2026-12-11",
            "fundamentals": {"roe_pct": 24.5, "debt_to_equity": 0.52, "ttm_pe": 35.7, "opm_pct": 22.1},
            "technicals": {"ret_20d_pct": None, "beta_60d_nifty": None},
            "forecast_20d": {},
            "stocks": {
                "FINEORG": {
                    "symbol": "FINEORG",
                    "company_name": "Fine Organic Industries",
                    "current_price": 6406.0,
                    "as_of_date": "2026-12-11",
                    "fundamentals": {"roe_pct": 24.5, "debt_to_equity": 0.52, "ttm_pe": 35.7, "opm_pct": 22.1},
                    "technicals": {"ret_20d_pct": None, "beta_60d_nifty": None},
                    "forecast_20d": {},
                }
            },
        },
    )

    # DIRECT_QA path
    qa_res = asyncio.run(engine.deliberate_json("FINEORG", "Direct Alpha Brief for FINEORG"))
    assert SENTINEL not in json.dumps(qa_res)
    assert qa_res["result"]["target_price"] is None
    assert qa_res["result"]["stop_loss"] is None

    # DEBATE_THESIS path
    debate_res = asyncio.run(engine.deliberate_json("FINEORG", "Debate Bull vs Bear Thesis for FINEORG"))
    serialized = json.dumps(debate_res)
    assert SENTINEL not in serialized
    assert "Let's craft answer" not in serialized
    assert debate_res["result"]["target_price"] is None
    assert debate_res["result"]["stop_loss"] is None


def test_compact_deliberation_context_prevents_token_bloat(tmp_path):
    db = _make_disposable_db(tmp_path)
    engine = MultiAgentDeliberationEngine(db)
    big_ctx = {
        "symbol": "FINEORG",
        "company_name": "Fine Organic Industries",
        "sector": "Chemicals",
        "as_of_date": "2026-12-11",
        "current_price": 6406.0,
        "lookback_bars": [{"date": f"2026-01-{i:02d}", "close": 6000 + i} for i in range(1, 30)] * 4,
        "stocks_data": {"FINEORG": {"raw": "x" * 20000}},
        "news": [{"title": f"News item {i} " + "a" * 300, "source": "NSE", "published_at": "2026-12-11"} for i in range(20)],
        "catalysts": [{"causal_headline": f"Catalyst {i} " + "b" * 300, "triggered_at": "2026-12-11"} for i in range(20)],
        "fundamentals": {"roe_pct": 24.5, "debt_to_equity": 0.52},
        "technicals": {"ret_20d_pct": None, "beta_60d_nifty": None},
        "forecast_20d": {},
    }
    compact = engine._compact_deliberation_context(big_ctx)
    encoded = json.dumps(compact, separators=(",", ":"))
    assert len(encoded) < 2500
    assert len(compact["news"]) == 3
    assert len(compact["catalysts"]) == 3
    assert "lookback_bars" not in compact
    assert "stocks_data" not in compact


def test_mcp_bridge_does_not_fabricate_beta_or_returns(tmp_path):
    db = _make_disposable_db(tmp_path)
    bridge = QuantMCPBridge(db_manager=db)
    info = bridge.get_stock_fundamentals("FINEORG")
    assert info["as_of_date"] == "2026-12-11"
    assert info["price_source"] == "ohlcv_daily_verified"
    assert info["technicals"]["beta_60d_nifty"] is None
    assert info["technicals"]["ret_20d_pct"] is None


def test_sync_backfill_invalidates_screener_cache_and_keeps_ret20d_null(tmp_path, monkeypatch):
    db = _make_disposable_db(tmp_path)
    monkeypatch.setattr(routes_market, "DATABASE_PATH", str(tmp_path / "truth_copilot.db"))
    inv_calls = []
    monkeypatch.setattr(api_main, "invalidate_screener_cache", lambda: inv_calls.append(1))

    dates = pd.bdate_range("2026-12-01", periods=10)
    fake_df = pd.DataFrame(
        {
            "Open": [100.0 + i for i in range(10)],
            "High": [102.0 + i for i in range(10)],
            "Low": [99.0 + i for i in range(10)],
            "Close": [101.0 + i for i in range(10)],
            "Volume": [10000] * 10,
        },
        index=dates,
    )

    class _FakeTicker:
        def __init__(self, sym):
            self.sym = sym

        def history(self, **kwargs):
            return fake_df

    monkeypatch.setattr("yfinance.Ticker", _FakeTicker)
    candles = routes_market.sync_yfinance_history_for_symbol("NEWCO")
    assert candles is not None and len(candles) == 10
    assert all(c["provenance_class"] == "VENDOR_OBSERVED" for c in candles)
    assert len(inv_calls) == 1

    with db.get_connection() as conn:
        row = conn.execute(
            "SELECT ret_20d FROM quant_factors_daily WHERE symbol = 'NEWCO' ORDER BY trading_date DESC LIMIT 1"
        ).fetchone()
        assert row is not None
        assert row["ret_20d"] is None
        ohlcv_row = conn.execute(
            "SELECT provenance_class, data_status FROM ohlcv_daily WHERE symbol = 'NEWCO' ORDER BY trading_date DESC LIMIT 1"
        ).fetchone()
        assert ohlcv_row["provenance_class"] == "VENDOR_OBSERVED"
        assert ohlcv_row["data_status"] != "final_settled"


def test_tournament_endpoint_reports_stale_summary(tmp_path, monkeypatch):
    summary_file = tmp_path / "tournament_summary.json"
    summary_file.write_text(
        json.dumps(
            {
                "run_id": "tourney-2026-11-25",
                "created_at": "2026-11-25T10:00:00+00:00",
                "baseline": {"name": "Deterministic Baseline (Momentum+LowVol+PIT)", "mean_net_sharpe": 0.43},
                "candidates": [],
                "champion": {"promotion_status": "REJECTED_BELOW_BASELINE", "candidate_name": "None"},
                "promotion_verdict": "REJECTED_BELOW_BASELINE",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)
    target = tmp_path / "data" / "models" / "tournament_summary.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(summary_file.read_text(encoding="utf-8"), encoding="utf-8")

    client = TestClient(api_main.app)
    resp = client.get("/api/v1/models/tournament")
    assert resp.status_code == 200
    data = resp.json()
    assert data["active_champion"] == "Deterministic Baseline (Momentum+LowVol+PIT)"
    assert data["is_stale"] is True
    assert data["freshness_status"] == "STALE"
    assert isinstance(data["age_days"], int) and data["age_days"] >= 20
