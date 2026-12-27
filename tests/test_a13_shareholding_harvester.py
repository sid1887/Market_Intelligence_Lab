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


def test_a13_shareholding_enqueue_worker_storage_end_to_end(tmp_path):
    """A-13 integration: POST /api/v1/jobs -> DurableJobWorker -> TaskDispatcher(SHAREHOLDING_HARVEST) -> shareholding_patterns."""
    from fastapi.testclient import TestClient
    import src.api.utils as api_utils
    from src.api.main import app
    from src.workers.runner import DurableJobWorker

    db_path = str(tmp_path / "a13_e2e.db")
    db = DatabaseManager(db_path)

    # Seed legacy yfinance_pit row to verify NSE_SHAREHOLDING_OFFICIAL precedence
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO shareholding_patterns (
                symbol, period_end_date, eligible_from_date,
                promoter_pct, fii_pct, dii_pct, promoter_pledge_pct,
                source, retrieval_timestamp
            ) VALUES ('INFY', '2026-09-30', '2026-10-21', 14.0, 30.0, 0.0, 0.0, 'yfinance_pit', '2026-10-21T00:00:00Z')
            """
        )

    def _mock_transport_handler(request: httpx.Request) -> httpx.Response:
        if "INFY" in str(request.url):
            return httpx.Response(
                200,
                json=[
                    {
                        "date": "30-Sep-2026",
                        "broadcastDate": "16-Oct-2026",
                        "pr_and_prgrp": "14.85",
                        "fii": "33.40",
                        "dii": "19.10",
                        "pledged_pr": "0.0",
                    }
                ],
            )
        return httpx.Response(503, text="NSE temporarily unavailable")

    def _fake_fetch(self, symbol: str, client=None, require_publication_date: bool = False):
        mock_client = httpx.Client(transport=httpx.MockTransport(_mock_transport_handler))
        try:
            return NSEShareholdingHarvester.fetch_symbol_shareholding.__wrapped__(
                self, symbol, client=mock_client, max_retries=1, require_publication_date=require_publication_date
            ) if hasattr(NSEShareholdingHarvester.fetch_symbol_shareholding, "__wrapped__") else orig_fetch(
                self, symbol, client=mock_client, max_retries=1, require_publication_date=require_publication_date
            )
        finally:
            mock_client.close()

    orig_fetch = NSEShareholdingHarvester.fetch_symbol_shareholding

    with patch.dict("os.environ", {"MIL_DATABASE_PATH": db_path}), \
         patch.object(api_utils, "DATABASE_PATH", db_path), \
         patch("src.data.shareholding_harvester.is_network_allowed", return_value=True), \
         patch.object(NSEShareholdingHarvester, "fetch_symbol_shareholding", _fake_fetch):
        client = TestClient(app)
        # 1. Enqueue SHAREHOLDING_HARVEST job (includes 1 valid + 1 503-failing symbol)
        r1 = client.post(
            "/api/v1/jobs",
            json={
                "job_type": "SHAREHOLDING_HARVEST",
                "idempotency_key": "a13_sh_e2e_1",
                "payload": {"symbols": ["INFY", "FAILCO"]},
            },
        )
        assert r1.status_code in (200, 201, 202)
        job_id = r1.json()["job_id"]

        # 2. Duplicate/idempotent POST returns the same job_id without creating a second row
        r_dup = client.post(
            "/api/v1/jobs",
            json={
                "job_type": "SHAREHOLDING_HARVEST",
                "idempotency_key": "a13_sh_e2e_1",
                "payload": {"symbols": ["INFY", "FAILCO"]},
            },
        )
        assert r_dup.status_code in (200, 201, 202)
        assert r_dup.json()["job_id"] == job_id

        # 3. Worker claims and executes job against disposable DB
        worker = DurableJobWorker(db, worker_id="a13-e2e-worker")
        claimed = worker._claim_next_job()
        assert claimed is not None and claimed["job_id"] == job_id
        worker._execute_job(claimed)

    with db.get_readonly_connection() as conn:
        job_row = dict(conn.execute("SELECT * FROM job_runs WHERE job_id = ?", (job_id,)).fetchone())
        event_rows = [
            dict(r) for r in conn.execute("SELECT * FROM job_events WHERE job_id = ?", (job_id,)).fetchall()
        ]
        sh_row = dict(
            conn.execute(
                "SELECT * FROM shareholding_patterns WHERE symbol = 'INFY' AND period_end_date = '2026-09-30'"
            ).fetchone()
        )
        job_cnt = conn.execute("SELECT COUNT(*) FROM job_runs").fetchone()[0]

    assert job_cnt == 1
    assert job_row["status"] == "SUCCEEDED"
    events_blob = " ".join(str(ev.get("payload_json") or "") for ev in event_rows)
    assert "PARTIAL" in events_blob or '"errors": 1' in events_blob
    assert sh_row["source"] == "NSE_SHAREHOLDING_OFFICIAL"
    assert sh_row["eligible_from_date"] == "2026-10-16"
    assert float(sh_row["fii_pct"]) == 33.40


def test_shareholding_cookie_refresh_retry_batch_and_gap_audit(tmp_path):
    """
    A-13 offline regression:
    - 403 triggers NSE_HOME_URL cookie re-warm before retry and succeeds on retry.
    - harvest_batch reports succeeded, empty_gaps, and failed symbols without aborting.
    - audit_shareholding_coverage reports missing and stale (>120d) symbols accurately.
    """
    db = DatabaseManager(str(tmp_path / "sh_batch.db"))
    db.init_schema()
    with db.write_transaction() as conn:
        for i, sym in enumerate(("RELIANCE", "EMPTYCO", "FAILCO", "STALECO", "MISSCO")):
            conn.execute(
                "INSERT OR REPLACE INTO securities_master "
                "(symbol, company_name, isin, industry, sector, macro_sector, updated_at, is_active) "
                "VALUES (?, ?, ?, 'IT', 'Tech', 'IT', '2026-12-24T00:00:00Z', 1)",
                (sym, sym, f"INE00000090{i}"),
            )
        conn.execute(
            "INSERT INTO shareholding_patterns "
            "(symbol, period_end_date, eligible_from_date, promoter_pct, fii_pct, dii_pct, promoter_pledge_pct, source, retrieval_timestamp) "
            "VALUES ('STALECO', '2026-03-31', '2026-04-20', 50.0, 10.0, 10.0, 0.0, 'NSE_SHAREHOLDING_OFFICIAL', '2026-04-20T00:00:00Z')"
        )

    calls = {"home": 0, "rel_api": 0}

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://www.nseindia.com" or url == "https://www.nseindia.com/":
            calls["home"] += 1
            return httpx.Response(200, text="ok")
        if "symbol=RELIANCE" in url:
            calls["rel_api"] += 1
            if calls["rel_api"] == 1:
                return httpx.Response(403, text="Forbidden")
            return httpx.Response(
                200,
                json=[
                    {
                        "date": "30-Sep-2026",
                        "broadcastDate": "18-Oct-2026",
                        "pr_and_prgrp": "50.30",
                        "fii": "22.10",
                        "dii": "15.20",
                        "pledged_pr": "0.0",
                    }
                ],
            )
        if "symbol=EMPTYCO" in url:
            return httpx.Response(200, json=[])
        if "symbol=FAILCO" in url:
            return httpx.Response(404, text="Not Found")
        return httpx.Response(200, json=[])

    harvester = NSEShareholdingHarvester(db=db)
    orig_client_cls = httpx.Client
    with patch("src.data.shareholding_harvester.is_network_allowed", return_value=True), patch(
        "src.data.shareholding_harvester.time.sleep", return_value=None
    ), patch(
        "src.data.shareholding_harvester.httpx.Client",
        side_effect=lambda *a, **kw: orig_client_cls(transport=httpx.MockTransport(_handler)),
    ):
        batch = harvester.harvest_batch(["RELIANCE", "EMPTYCO", "FAILCO"])

    assert calls["home"] >= 1  # Cookie re-warm triggered on 403
    assert calls["rel_api"] == 2
    assert batch["requested"] == 3
    assert batch["succeeded"] == 1
    assert batch["empty_gaps"] == ["EMPTYCO"]
    assert "FAILCO" in batch["failed"]
    assert batch["total_persisted"] == 1

    audit = harvester.audit_shareholding_coverage(reference_date="2026-12-24")
    assert audit["active_symbols"] == 5
    assert audit["covered_symbols"] == 2  # RELIANCE + STALECO
    assert audit["missing_count"] == 3  # EMPTYCO, FAILCO, MISSCO
    assert audit["stale_count"] == 1
    assert audit["stale_symbols_sample"][0]["symbol"] == "STALECO"
