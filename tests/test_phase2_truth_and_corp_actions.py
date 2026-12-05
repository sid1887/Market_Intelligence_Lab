"""
tests/test_phase2_truth_and_corp_actions.py
Hermetic tests for Phase 2 standalone data acquisition, corporate-action parser,
basis-safe total return, index_client tuple returns, network governance,
and post-EOD truth auditor.
"""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from src.config import is_network_allowed
from src.data.corp_action_parser import (
    compute_basis_safe_total_return,
    parse_nse_purpose_string,
)
from src.data.nse_archive_fetcher import NSEArchiveFetcher
from src.quant.calendar import NSE_HOLIDAYS
from src.quant.eod_truth_auditor import run_comprehensive_eod_audit


def test_parse_nse_purpose_kotakbank_split():
    parsed = parse_nse_purpose_string("Face Value Split (Sub-Division) - From Rs 5/- To Re 1/-")
    assert parsed is not None
    assert parsed.action_category == "CAPITAL_ACTION"
    assert parsed.action_type == "SPLIT"
    assert parsed.price_multiplier == pytest.approx(0.2, abs=1e-6)
    assert parsed.share_multiplier == pytest.approx(5.0, abs=1e-6)


def test_parse_nse_purpose_bonus_and_dividend():
    bonus = parse_nse_purpose_string("Bonus 1:1")
    assert bonus is not None
    assert bonus.action_type == "BONUS"
    assert bonus.price_multiplier == pytest.approx(0.5, abs=1e-6)
    assert bonus.share_multiplier == pytest.approx(2.0, abs=1e-6)

    div = parse_nse_purpose_string("Annual Dividend - Rs 10/- Per Share", pre_ex_close=1000.0)
    assert div is not None
    assert div.action_category == "DIVIDEND"
    assert div.price_multiplier == pytest.approx(0.99, abs=1e-6)


def test_compute_basis_safe_total_return_prevents_double_adjustment():
    bars = pd.DataFrame(
        [
            {"trading_date": "2024-01-01", "close": 2000.0, "price_basis": "RAW_EXCHANGE"},
            {"trading_date": "2024-01-02", "close": 405.0, "price_basis": "SPLIT_ADJUSTED"},
            {"trading_date": "2024-01-03", "close": 410.0, "price_basis": "RAW_EXCHANGE"},
        ]
    )
    actions = pd.DataFrame(
        [
            {
                "ex_date": "2024-01-03",
                "action_category": "CAPITAL_ACTION",
                "action_type": "SPLIT",
                "adjustment_factor": 0.2,
            }
        ]
    )
    out = compute_basis_safe_total_return(bars, actions).set_index("trading_date")
    # 2024-01-01 RAW_EXCHANGE gets 0.2x -> 400.0
    assert out.loc["2024-01-01", "adj_close"] == pytest.approx(400.0, abs=1e-4)
    # 2024-01-02 SPLIT_ADJUSTED must NOT be double-multiplied!
    assert out.loc["2024-01-02", "adj_close"] == pytest.approx(405.0, abs=1e-4)
    # 2024-01-03 on/after ex_date stays 1.0x -> 410.0
    assert out.loc["2024-01-03", "adj_close"] == pytest.approx(410.0, abs=1e-4)


def test_is_network_allowed_offline_test_mode(monkeypatch):
    monkeypatch.setenv("MIL_OFFLINE_TEST_MODE", "1")
    monkeypatch.setenv("MIL_ALLOW_LIVE_INGEST", "1")
    assert is_network_allowed() is False

    monkeypatch.setenv("MIL_OFFLINE_TEST_MODE", "0")
    assert is_network_allowed() is True


def test_nse_archive_fetcher_returns_trades_count(tmp_path):
    fetcher = NSEArchiveFetcher()
    csv_path = tmp_path / "cm01NOV2024bhav.csv"
    csv_path.write_text(
        "SYMBOL,SERIES,OPEN,HIGH,LOW,CLOSE,LAST,PREVCLOSE,TOTTRDQTY,TOTTRDVAL,TIMESTAMP,TOTALTRADES,ISIN\n"
        "RELIANCE,EQ,2500,2520,2490,2510,2510,2500,1000000,2510000000,01-NOV-2024,42000,INE002A01018\n",
        encoding="utf-8",
    )
    rows = fetcher.parse_bhavcopy(csv_path, {"RELIANCE"})
    assert len(rows) == 1
    assert rows[0]["trades_count"] == 42000


def test_index_client_fetch_tuple_unpack(tmp_path, monkeypatch):
    from src.client.index_client import IndexClient

    monkeypatch.setenv("MIL_OFFLINE_TEST_MODE", "0")
    monkeypatch.setenv("MIL_ALLOW_LIVE_INGEST", "1")
    monkeypatch.setattr("src.client.index_client.is_network_allowed", lambda: True)

    tri_payload = json.dumps([{"Date": "01 Nov 2024", "TotalReturnsIndex": "35000.50"}]).encode("utf-8")
    pri_payload = json.dumps(
        [{"HistoricalDate": "01 Nov 2024", "OPEN": "24000", "HIGH": "24200", "LOW": "23900", "CLOSE": "24100"}]
    ).encode("utf-8")

    class _FakeResp:
        def __init__(self, data: bytes):
            self._data = data

        def read(self):
            return self._data

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def _fake_urlopen(req, context=None, timeout=15):
        if "totalreturn" in req.full_url.lower():
            return _FakeResp(tri_payload)
        return _FakeResp(pri_payload)

    with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
        client = IndexClient(db=MagicMock(), raw_dir=str(tmp_path))
        tri_recs, tri_path, tri_raw_count = client.fetch_historical_tri("Nifty 50", "2024-11-01", "2024-11-01")
        pri_recs, pri_path, pri_raw_count = client.fetch_historical_pri("Nifty 50", "2024-11-01", "2024-11-01")

    assert len(tri_recs) == 1 and tri_raw_count == 1
    assert len(pri_recs) == 1 and pri_raw_count == 1


def test_calendar_has_2011_to_2024_holidays():
    for yr in range(2011, 2025):
        assert any(d.startswith(f"{yr}-") for d in NSE_HOLIDAYS), f"Missing NSE holidays for {yr}"


def test_eod_truth_auditor_catches_and_passes():
    conn = sqlite3.connect(":memory:")
    conn.executescript(
        """
        CREATE TABLE securities_master (symbol TEXT PRIMARY KEY, is_active INTEGER, instrument_type TEXT);
        CREATE TABLE ohlcv_daily (symbol TEXT, trading_date TEXT, series TEXT, close REAL, adj_close REAL);
        CREATE TABLE quant_factors_daily (
            symbol TEXT, trading_date TEXT, ret_1d REAL,
            vol_20d_annualized REAL, volatility_annualized REAL,
            adj_close_cache REAL, roe_pct REAL, debt_to_equity REAL, opm_pct REAL,
            is_orphaned INTEGER
        );
        CREATE TABLE screener_latest_mv (symbol TEXT, as_of_date TEXT, is_sector_imputed INTEGER, market_cap_cr REAL);
        CREATE TABLE corporate_action_adjustments (
            symbol TEXT, ex_date TEXT, action_category TEXT, action_type TEXT, split_multiplier REAL
        );
        CREATE TABLE index_daily (index_name TEXT, index_type TEXT, trading_date TEXT);

        INSERT INTO securities_master VALUES ('RELIANCE', 1, 'EQ');
        INSERT INTO ohlcv_daily VALUES ('RELIANCE', '2026-12-01', 'EQ', 1300.0, 1300.0);
        INSERT INTO quant_factors_daily VALUES ('RELIANCE', '2026-12-01', 0.01, 0.20, 0.20, 1300.0, 14.0, 0.3, 18.0, 0);
        INSERT INTO screener_latest_mv VALUES ('RELIANCE', '2026-12-01', 0, 1800000.0);
        INSERT INTO index_daily VALUES ('NIFTY 50', 'TRI', '2026-12-01');
        """
    )
    ok_report = run_comprehensive_eod_audit(conn)
    assert ok_report.status == "PASS"

    # Inject >65% jump and verify FAIL_GATE
    conn.execute(
        "INSERT INTO quant_factors_daily VALUES ('RELIANCE', '2026-11-30', 1.25, 2.50, 2.50, 1300.0, 14.0, 0.3, 18.0, 0)"
    )
    bad_report = run_comprehensive_eod_audit(conn)
    assert bad_report.status == "FAIL_GATE"
    assert bad_report.checks["tr_abs_ret_gt_65pct"] == 1
    assert bad_report.checks["vol_20d_gt_200pct"] == 1
