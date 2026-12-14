"""
A-13 local audit regression tests:
- BhavcopyHarvester preserves raw exchange OHLC, delivery_qty, trades_count, and CA-adjusted adj_close
- IndexClient handles numeric/None JSON fields cleanly and keeps TRI OHL strictly NULL
"""

from datetime import date
from unittest.mock import patch

from src.client.index_client import IndexClient
from src.data.bhavcopy_harvester import Bhavcopy10YHarvester
from src.data.corporate_actions import CorporateActionsManager
from src.storage.database import DatabaseManager


def test_a13_bhavcopy_harvester_preserves_delivery_trades_and_adj_close(tmp_path):
    db_path = str(tmp_path / "a13_bhav.db")
    db = DatabaseManager(db_path)

    ca_mgr = CorporateActionsManager(db)
    ca_mgr.record_action(
        symbol="TESTCO",
        ex_date="2026-12-14",
        action_type="SPLIT",
        ratio_from=2.0,
        ratio_to=1.0,
        source="NSE_EXCHANGE_DISCLOSURES",
    )

    harvester = Bhavcopy10YHarvester(
        db=db,
        archive_path=str(tmp_path / "bhav_test.milz"),
        cache_dir=str(tmp_path / "raw_bhav"),
    )

    sample_day = [
        {
            "symbol": "TESTCO",
            "trading_date": "2026-12-11",
            "series": "EQ",
            "open": 200.0,
            "high": 210.0,
            "low": 195.0,
            "close": 204.0,
            "volume": 10000,
            "turnover": 2040000.0,
            "delivery_qty": 4500,
            "delivery_pct": 45.0,
            "trades_count": 321,
            "prev_close": 198.0,
            "source": "NSE_BHAVCOPY_ARCHIVE",
        }
    ]

    with patch("src.quant.calendar.is_trading_session", return_value=(True, "REGULAR")), \
         patch.object(harvester.fetcher, "fetch_and_parse_day", return_value=sample_day):
        res = harvester.harvest_next_batch(
            max_sessions=1,
            target_start_date="2026-12-01",
            sync_to_sqlite_hot_tier=True,
        )

    assert res["records_harvested"] == 1
    with db.get_readonly_connection() as conn:
        row = conn.execute(
            """
            SELECT close, adj_close, delivery_qty, trades_count, provenance_class
            FROM ohlcv_daily
            WHERE symbol = 'TESTCO' AND trading_date = '2026-12-11'
            """
        ).fetchone()
    assert row is not None
    assert float(row["close"]) == 204.0
    assert float(row["adj_close"]) == 102.0
    assert int(row["delivery_qty"]) == 4500
    assert int(row["trades_count"]) == 321
    assert row["provenance_class"] == "EXCHANGE_OFFICIAL"


def test_a13_index_client_handles_numeric_and_null_payloads(tmp_path):
    db = DatabaseManager(str(tmp_path / "a13_idx.db"))
    client = IndexClient(db=db, raw_dir=str(tmp_path / "raw_idx"))

    class _FakeResp:
        def __init__(self, body: str):
            self._body = body.encode("utf-8")

        def read(self):
            return self._body

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    tri_json = '[{"Date": "23 Oct 2026", "TotalReturnsIndex": 35123.45}, {"Date": "24 Oct 2026", "TotalReturnsIndex": null}]'
    pri_json = '[{"HistoricalDate": "23 Oct 2026", "OPEN": 24500, "HIGH": "24,650.50", "LOW": 24400.0, "CLOSE": 24600.25}, {"HistoricalDate": "24 Oct 2026", "OPEN": null}]'

    with patch("src.client.index_client.is_network_allowed", return_value=True), \
         patch("urllib.request.urlopen", side_effect=[_FakeResp(tri_json), _FakeResp(pri_json)]):
        tri_recs, _, tri_raw = client.fetch_historical_tri("Nifty 50", "2026-10-20", "2026-10-25")
        pri_recs, _, pri_raw = client.fetch_historical_pri("Nifty 50", "2026-10-20", "2026-10-25")

    assert tri_raw == 2
    assert len(tri_recs) == 1
    assert tri_recs[0]["open"] is None
    assert tri_recs[0]["high"] is None
    assert tri_recs[0]["low"] is None
    assert tri_recs[0]["close"] == 35123.45

    assert pri_raw == 2
    assert len(pri_recs) == 1
    assert pri_recs[0]["close"] == 24600.25
