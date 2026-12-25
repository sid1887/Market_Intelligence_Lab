"""
tests/test_dynamic_ingestion_api.py

Verifies Phase 1 to Phase 4 endpoints:
1. Universal Dynamic Ingestion route (POST /api/v1/system/ingest).
2. Live News route (GET /api/v1/news/{symbol} and GET /news/{symbol}).
3. Conversational Copilot routing (casual queries return conversational guidance with live metrics; analytical queries trigger multi-agent committee).
"""

import pytest
from unittest.mock import MagicMock, patch
from fastapi.testclient import TestClient

import src.api.utils as api_utils
import src.api.routes_market as routes_market
import src.api.main as api_main
from src.api.main import app
from src.client.news_client import NewsClient
from src.copilot.deliberation import MultiAgentDeliberationEngine
from src.storage.database import DatabaseManager

client = TestClient(app)

SAMPLE_NEWS_RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Google News</title>
    <item>
      <title>Suzlon Energy Secures 300 MW Wind Project - The Economic Times</title>
      <link>https://news.google.com/articles/CAIiEO12345</link>
      <pubDate>Sun, 01 Nov 2026 15:21:00 GMT</pubDate>
      <description>Suzlon Energy Secures 300 MW Wind Project</description>
      <source url="https://economictimes.indiatimes.com">The Economic Times</source>
    </item>
  </channel>
</rss>
"""


@pytest.fixture(autouse=True)
def isolated_ingestion_db(tmp_path):
    db_file = str(tmp_path / "dynamic_ingestion_api.db")
    db = DatabaseManager(db_file)
    db.init_schema()
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO securities_master (
                symbol, company_name, isin, industry, sector, macro_sector, is_active, updated_at
            ) VALUES ('SUZLON', 'Suzlon Energy Ltd', 'INE040H01021', 'Power', 'Energy', 'Utilities', 1, '2026-11-06T00:00:00Z')
            """
        )
    news_client = NewsClient(db)
    with patch.object(news_client.session, "get") as mock_get:
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.content = SAMPLE_NEWS_RSS.encode("utf-8")
        mock_get.return_value = mock_resp
        news_client.fetch_latest_news("SUZLON", limit=5, force_refresh=True)

    with patch.object(api_utils, "DATABASE_PATH", db_file), \
         patch.object(routes_market, "DATABASE_PATH", db_file), \
         patch.object(api_main, "DATABASE_PATH", db_file, create=True):
        yield db_file


def test_system_ingest_endpoint(isolated_ingestion_db):
    """Verify POST /api/v1/system/ingest returns success status and updates settled date without test DB contamination."""
    with patch("src.pipeline.universe_ingestion.UniverseIngestionManager.__init__", lambda self, db_path=None: setattr(self, "db_path", isolated_ingestion_db) or setattr(self, "db", DatabaseManager(isolated_ingestion_db)) or None), \
         patch("src.pipeline.universe_ingestion.UniverseIngestionManager.execute_universe_ingestion") as mock_ingest:
        mock_ingest.return_value = {
            "status": "SUCCESS",
            "settled_date": "2026-11-06",
            "symbols_updated": 181,
            "records_ingested": 181,
            "factors_computed": 181,
            "duration_seconds": 1.2,
            "message": "Successfully ingested live session data."
        }
        res = client.post("/api/v1/system/ingest?background=false")
        assert res.status_code == 200
        data = res.json()
        assert data["status"] == "SUCCESS"
        assert "settled_date" in data
        assert data["symbols_updated"] > 100
        assert data["factors_computed"] > 100


def test_live_news_routes():
    """Verify GET /api/v1/news/{symbol} and GET /news/{symbol} return structured news with impact analysis."""
    for path in ["/api/v1/news/SUZLON", "/news/SUZLON"]:
        res = client.get(path)
        assert res.status_code == 200
        data = res.json()
        assert data["symbol"] == "SUZLON"
        assert "articles" in data
        assert len(data["articles"]) > 0
        art = data["articles"][0]
        assert "title" in art
        assert "impact" in art
        assert "direction" in art["impact"]


@pytest.mark.asyncio
async def test_copilot_conversational_routing(monkeypatch):
    """Verify copilot routes conversational queries to direct conversational guidance with live metrics."""
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    engine = MultiAgentDeliberationEngine()

    stages = []
    conversational_text = ""
    async for event in engine.run_deliberation_stream("SUZLON", user_prompt="hello"):
        if "conversational" in event:
            import json
            data = json.loads(event.replace("data: ", "").strip())
            stages.append(data.get("stage"))
            if data.get("conversational_response"):
                conversational_text = data["conversational_response"]

    assert "conversational" in stages
    assert "suzlon" in conversational_text.lower()
    assert any(term in conversational_text.lower() for term in ["settled price", "trading at", "₹", "price", "38"])


@pytest.mark.asyncio
async def test_copilot_analytical_deliberation(monkeypatch):
    """Verify copilot routes analytical queries to 3-agent committee."""
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    engine = MultiAgentDeliberationEngine()

    stages = []
    async for event in engine.run_deliberation_stream("SUZLON", user_prompt="Debate Bull vs Bear Thesis"):
        if "stage" in event:
            import json
            data = json.loads(event.replace("data: ", "").strip())
            st = data.get("stage")
            if st and st not in stages:
                stages.append(st)

    assert "bull_analyst" in stages
    assert "bear_analyst" in stages
    assert "judge_synthesis" in stages
    assert "complete" in stages
