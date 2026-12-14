import datetime
import pytest
import sqlite3
from fastapi.testclient import TestClient
from src.api.main import app
import src.api.utils as api_utils


def test_bse_tearsheet_fundamentals_coalescing():
    db = api_utils.get_database_manager(api_utils.DATABASE_PATH)
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO securities_master (
                symbol, company_name, isin, industry, sector, macro_sector, is_active, is_nifty50, updated_at
            ) VALUES ('BSE', 'BSE Ltd', 'INE118H01025', 'Exchange', 'Financial Services', 'Financials', 1, 0, '2026-11-20T00:00:00Z')
            """
        )
        start = datetime.date(2026, 8, 1)
        dates = []
        d = start
        while len(dates) < 65:
            if d.weekday() < 5:
                dates.append(d.isoformat())
            d += datetime.timedelta(days=1)
        for i, ds in enumerate(dates):
            px = 3800.0 + i * 5.0
            conn.execute(
                """
                INSERT OR IGNORE INTO ohlcv_daily (
                    symbol, trading_date, series, open, high, low, close, volume, source, retrieval_timestamp,
                    data_status, provenance_class, price_basis, is_synthetic, is_eligible_for_live_analytics,
                    is_eligible_for_backtest, is_eligible_for_training
                ) VALUES ('BSE', ?, 'EQ', ?, ?, ?, ?, 100000, 'NSE_BHAVCOPY_ARCHIVE',
                          '2026-11-20T16:00:00Z', 'final_settled', 'EXCHANGE_OFFICIAL', 'RAW_EXCHANGE', 0, 1, 1, 1)
                """,
                (ds, px - 10, px + 20, px - 20, px),
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO index_daily (
                    index_name, trading_date, index_type, close, source, retrieval_timestamp
                ) VALUES ('NIFTY 50', ?, 'PRI', ?, 'NSE_INDICES', '2026-11-20T16:00:00Z')
                """,
                (ds, 24000.0 + i * 20.0),
            )
        last_d = dates[-1]
        conn.execute(
            """
            INSERT OR IGNORE INTO quant_factors_daily (
                symbol, trading_date, ret_1d, ret_5d, ret_20d, sma_20, sma_50, sma_200,
                roe_pct, debt_to_equity, opm_pct, ttm_pe, volatility_annualized, beta_60d_nifty
            ) VALUES ('BSE', ?, 0.01, 0.03, 0.12, 4050.0, 3900.0, 3600.0,
                      28.5, 0.05, 42.0, 34.0, 0.32, 1.15)
            """,
            (last_d,),
        )

    client = TestClient(app)
    response = client.get("/api/v1/stocks/BSE/tearsheet")
    assert response.status_code == 200
    data = response.json()
    assert data["symbol"] == "BSE"

    # Fundamentals should be non-null real numbers, not None
    fundamentals = data.get("fundamentals", {})
    assert fundamentals.get("roe_pct") is not None
    assert fundamentals.get("roe_pct") > 20.0
    assert fundamentals.get("debt_to_equity") is not None
    assert fundamentals.get("ttm_pe") is not None
    assert fundamentals.get("opm_pct") is not None

    # Technicals volatility and beta should be non-null
    technicals = data.get("technicals", {})
    assert technicals.get("volatility_annualized") is not None
    assert technicals.get("beta_60d_nifty") is not None

    # ML Forecast and Catalyst should be attached
    assert "ml_forecast" in data
    assert "catalyst" in data
