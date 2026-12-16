"""
A-13 Exchange-Official Shareholding Pattern Harvester & PIT Consumption Tests.
"""

from unittest.mock import patch

import httpx
import pandas as pd
import pytest

from src.data.shareholding_harvester import (
    NSEShareholdingHarvester,
    parse_nse_shareholding_payload,
)
from src.ml.features.institutional_flow import calculate_institutional_flow_features
from src.storage.database import DatabaseManager


def test_parse_nse_shareholding_payload_pit_and_validation():
    raw_payload = [
        {
            # Actual NSE `broadcastDate` field for a late filing (>21d after quarter end)
            "date": "31-Mar-2026",
            "broadcastDate": "15-May-2026",
            "pr_and_prgrp": "50.25%",
            "fii": "22.10",
            "dii": "15.40",
            "pledged_pr": "0.00",
        },
        {
            # Missing broadcastDate -> PIT-safe conservative floor at retrieval_date (never 21d lag)
            "date": "30-Jun-2026",
            "pr_and_prgrp": 50.10,
            "fpi": 21.50,
            "mf": 14.90,
            "encum_per": None,
        },
        {
            # Out-of-range percentage (>100) and missing fields -> rejected
            "date": "31-Dec-2025",
            "pr_and_prgrp": "145.0",
            "fii": "-5.0",
            "dii": None,
        },
        {
            # Invalid date -> rejected
            "date": "not-a-date",
            "pr_and_prgrp": "40.0",
        },
    ]

    parsed = parse_nse_shareholding_payload("RELIANCE", raw_payload, retrieval_timestamp="2026-10-20T00:00:00Z")
    assert len(parsed) == 2

    q1 = parsed[0]
    assert q1["period_end_date"] == "2026-03-31"
    assert q1["eligible_from_date"] == "2026-05-15"  # exact late broadcastDate, not Apr 21
    assert q1["promoter_pct"] == 50.25
    assert q1["fii_pct"] == 22.10
    assert q1["dii_pct"] == 15.40
    assert q1["source"] == "NSE_SHAREHOLDING_OFFICIAL"

    q2 = parsed[1]
    assert q2["period_end_date"] == "2026-06-30"
    assert q2["eligible_from_date"] == "2026-10-20"  # conservative retrieval_date floor, never 2026-07-21
    assert q2["promoter_pct"] == 50.10
    assert q2["fii_pct"] == 21.50
    assert q2["dii_pct"] == 14.90

    # Strict mode rejects undated filings completely
    strict_parsed = parse_nse_shareholding_payload(
        "RELIANCE",
        raw_payload,
        retrieval_timestamp="2026-10-20T00:00:00Z",
        require_publication_date=True,
    )
    assert len(strict_parsed) == 1
    assert strict_parsed[0]["period_end_date"] == "2026-03-31"


def test_shareholding_harvester_offline_guard_and_official_precedence(tmp_path):
    db = DatabaseManager(str(tmp_path / "sh_test.db"))
    harvester = NSEShareholdingHarvester(db=db)

    with patch("src.data.shareholding_harvester.is_network_allowed", return_value=False):
        with pytest.raises(RuntimeError, match="offline_mode"):
            harvester.fetch_symbol_shareholding("TCS")

    # Seed a legacy yfinance_pit row first
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO shareholding_patterns (
                symbol, period_end_date, eligible_from_date,
                promoter_pct, fii_pct, dii_pct, promoter_pledge_pct,
                source, retrieval_timestamp
            ) VALUES ('TCS', '2026-09-30', '2026-10-21', 70.0, 10.0, 0.0, 0.0, 'yfinance_pit', '2026-10-21T00:00:00Z')
            """
        )

    def _handler(request: httpx.Request) -> httpx.Response:
        if "corporate-share-holdings-master" in str(request.url):
            return httpx.Response(
                200,
                json=[
                    {
                        "date": "30-Sep-2026",
                        "submissionDate": "15-Oct-2026",
                        "pr_and_prgrp": "71.77",
                        "fii": "12.45",
                        "dii": "10.80",
                        "pledged_pr": "0.0",
                    }
                ],
            )
        return httpx.Response(200, text="ok")

    client = httpx.Client(transport=httpx.MockTransport(_handler))
    with patch("src.data.shareholding_harvester.is_network_allowed", return_value=True):
        res = harvester.harvest_symbol("TCS", client=client)

    assert res["records_parsed"] == 1
    assert res["records_persisted"] == 1

    with db.get_readonly_connection() as conn:
        row = conn.execute(
            "SELECT * FROM shareholding_patterns WHERE symbol='TCS' AND period_end_date='2026-09-30'"
        ).fetchone()
    assert row["source"] == "NSE_SHAREHOLDING_OFFICIAL"
    assert float(row["promoter_pct"]) == 71.77
    assert float(row["fii_pct"]) == 12.45
    assert float(row["dii_pct"]) == 10.80
    assert row["eligible_from_date"] == "2026-10-15"

    # Verify PIT consumption in institutional_flow: pre-filing date does not see Oct-15 filing
    daily_df = pd.DataFrame(
        [
            {"symbol": "TCS", "trading_date": "2026-10-10", "close": 3800.0, "volume": 100000, "delivery_qty": 60000, "turnover": 3.8e8},
            {"symbol": "TCS", "trading_date": "2026-10-16", "close": 3820.0, "volume": 110000, "delivery_qty": 65000, "turnover": 4.2e8},
        ]
    )
    q2_prior = {
        "symbol": "TCS",
        "period_end_date": "2026-06-30",
        "eligible_from_date": "2026-07-21",
        "promoter_pct": 71.77,
        "fii_pct": 10.00,
        "dii_pct": 10.00,
        "promoter_pledge_pct": 0.0,
    }
    sh_df = pd.DataFrame([q2_prior, dict(row)])
    flow = calculate_institutional_flow_features(daily_df, shareholding_df=sh_df)
    assert len(flow) == 2
    # Before 2026-10-15, QoQ institutional delta is 0.0 (only Q2 is visible); after 2026-10-15, delta is +3.25
    row_pre = flow[flow["trading_date"] == "2026-10-10"].iloc[0]
    row_post = flow[flow["trading_date"] == "2026-10-16"].iloc[0]
    assert float(row_pre["fii_dii_delta_qoq"]) == 0.0
    assert abs(float(row_post["fii_dii_delta_qoq"]) - 3.25) < 1e-6


def test_shareholding_harvester_handles_429_and_malformed_json(tmp_path):
    db = DatabaseManager(str(tmp_path / "sh_chaos.db"))
    harvester = NSEShareholdingHarvester(db=db)

    calls = {"n": 0}

    def _retry_then_bad_json(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(429, text="rate limited")
        return httpx.Response(200, text="<html>not json</html>")

    client = httpx.Client(transport=httpx.MockTransport(_retry_then_bad_json))
    with patch("src.data.shareholding_harvester.is_network_allowed", return_value=True), \
         patch("src.data.shareholding_harvester.time.sleep", return_value=None):
        with pytest.raises(RuntimeError, match="Malformed NSE Shareholding JSON"):
            harvester.fetch_symbol_shareholding("INFY", client=client, max_retries=2)
    assert calls["n"] == 2


def test_shareholding_harvester_worker_dispatcher_path(tmp_path):
    """Verifies TaskDispatcher invokes NSEShareholdingHarvester via SHAREHOLDING_HARVEST job."""
    from unittest.mock import MagicMock
    from src.workers.dispatcher import TaskDispatcher

    db = DatabaseManager(str(tmp_path / "sh_dispatch.db"))
    worker = MagicMock()
    dispatcher = TaskDispatcher(db=db, worker=worker)

    def _mock_harvest(self, symbol: str, client=None, require_publication_date: bool = False):
        self.persist_records([
            {
                "symbol": symbol,
                "period_end_date": "2026-09-30",
                "eligible_from_date": "2026-10-18",
                "promoter_pct": 50.0,
                "fii_pct": 20.0,
                "dii_pct": 15.0,
                "promoter_pledge_pct": 0.0,
                "source": "NSE_SHAREHOLDING_OFFICIAL",
                "retrieval_timestamp": "2026-10-18T12:00:00Z",
            }
        ])
        return {"symbol": symbol, "records_parsed": 1, "records_persisted": 1, "source": "NSE_SHAREHOLDING_OFFICIAL"}

    with patch.object(NSEShareholdingHarvester, "harvest_symbol", _mock_harvest):
        out = dispatcher.dispatch("job_sh_1", "SHAREHOLDING_HARVEST", {"symbols": ["RELIANCE"]})

    assert out["status"] == "COMPLETED"
    assert out["records_persisted"] == 1
    assert worker.emit_progress.called
    with db.get_readonly_connection() as conn:
        row = conn.execute(
            "SELECT source, eligible_from_date FROM shareholding_patterns WHERE symbol='RELIANCE'"
        ).fetchone()
    assert row["source"] == "NSE_SHAREHOLDING_OFFICIAL"
    assert row["eligible_from_date"] == "2026-10-18"


def test_backfill_pit_warehouse_isolates_custom_db_path(tmp_path):
    """Regression: run_warehouse_backfill(db_path=custom) must route NSEShareholdingHarvester strictly to custom DB."""
    from pathlib import Path
    from types import SimpleNamespace
    import sys
    from scripts.backfill_pit_warehouse import run_warehouse_backfill

    repo_manifest_path = Path("data/pit_warehouse_manifest.json")
    manifest_before = repo_manifest_path.read_bytes() if repo_manifest_path.exists() else None
    custom_manifest_path = tmp_path / "pit_warehouse_manifest.json"

    custom_path = tmp_path / "custom_backfill.db"
    decoy_default_path = tmp_path / "decoy_default.db"
    custom_db = DatabaseManager(str(custom_path))
    decoy_db = DatabaseManager(str(decoy_default_path))

    with custom_db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO securities_master (
                symbol, company_name, isin, industry, sector, macro_sector, is_active, is_nifty50, updated_at
            ) VALUES ('CUSTCO', 'Custom Corp', 'INE777A01013', 'Tech', 'IT', 'Tech', 1, 1, '2026-12-11T00:00:00Z')
            """
        )

    fake_yf = SimpleNamespace(
        Ticker=lambda _t: SimpleNamespace(
            quarterly_financials=None,
            quarterly_balance_sheet=None,
            dividends=None,
            splits=None,
            major_holders=None,
        )
    )

    def _fake_fetch(self, symbol: str, client=None, require_publication_date: bool = False):
        return [
            {
                "symbol": symbol,
                "period_end_date": "2026-09-30",
                "eligible_from_date": "2026-10-19",
                "promoter_pct": 55.0,
                "fii_pct": 18.0,
                "dii_pct": 12.0,
                "promoter_pledge_pct": 0.0,
                "source": "NSE_SHAREHOLDING_OFFICIAL",
                "retrieval_timestamp": "2026-10-19T00:00:00Z",
            }
        ]

    def _forbid_default_db(*_args, **_kwargs):
        raise AssertionError("NSEShareholdingHarvester must NOT fall back to default get_database_manager()")

    with patch.dict(sys.modules, {"yfinance": fake_yf}), \
         patch("src.data.shareholding_harvester.DATABASE_PATH", str(decoy_default_path)), \
         patch("src.data.shareholding_harvester.get_database_manager", side_effect=_forbid_default_db), \
         patch.object(NSEShareholdingHarvester, "fetch_symbol_shareholding", _fake_fetch):
        run_warehouse_backfill(
            db_path=str(custom_path),
            universe_limit=5,
            harvest_remote=True,
            upload_azure=False,
            dry_run=False,
            manifest_output_path=str(custom_manifest_path),
        )

    assert custom_manifest_path.exists()
    if manifest_before is not None:
        assert repo_manifest_path.read_bytes() == manifest_before
    else:
        assert not repo_manifest_path.exists()

    with custom_db.get_readonly_connection() as conn:
        custom_rows = conn.execute(
            "SELECT symbol, source, eligible_from_date FROM shareholding_patterns WHERE symbol='CUSTCO'"
        ).fetchall()
    with decoy_db.get_readonly_connection() as conn:
        decoy_cnt = conn.execute("SELECT COUNT(*) FROM shareholding_patterns").fetchone()[0]

    assert len(custom_rows) == 1
    assert custom_rows[0]["source"] == "NSE_SHAREHOLDING_OFFICIAL"
    assert custom_rows[0]["eligible_from_date"] == "2026-10-19"
    assert decoy_cnt == 0
