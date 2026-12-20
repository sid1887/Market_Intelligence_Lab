"""
Market Intelligence Lab — Milestone B6.4.1 Verification Test Suite.
Tests API NaN / Infinity JSON serialization, Route Handling, and Status Polling.

Verifies:
1. sanitize_for_json converts NaN, Infinity, -Infinity, np.nan, and DataFrames to valid JSON nulls.
2. /api/v1/screener with factors containing NaN/Infinity/None returns HTTP 200 with null values.
3. /api/v1/screener?limit=54 on disposable seeded database returns HTTP 200 with clean JSON (no ValueError: nan).
4. GET /api/v1/stocks/TATAPOWER/status returns HTTP 200 with status READY (not 404).
5. GET /api/v1/stocks/UNKNOWN_XYZ/status returns HTTP 200 with status NOT_STARTED (not 404).
6. GET /stocks/TATAPOWER/status (route without /api/v1) returns HTTP 200.
7. DynamicIngestionManager._active_jobs status retrieval during active jobs.
"""

import datetime
import json
import math
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import numpy as np
import pandas as pd
from fastapi.testclient import TestClient

import src.api.main as api_main
import src.api.routes_market as routes_market
import src.api.utils as api_utils
from src.api.main import app, invalidate_screener_cache
from src.api.utils import sanitize_for_json
from src.pipeline.dynamic_ingestion import DynamicIngestionManager
from src.storage.database import DatabaseManager


def _seed_screener_and_status_db(db_path: str, *, two_stock_nan_mode: bool = False) -> None:
    db = DatabaseManager(db_path)
    db.init_schema()
    dates = []
    d = datetime.date(2025, 1, 1)
    while len(dates) < 65:
        if d.weekday() < 5:
            dates.append(d.strftime("%Y-%m-%d"))
        d += datetime.timedelta(days=1)
    latest_d = dates[-1]

    with db.write_transaction() as conn:
        if two_stock_nan_mode:
            for sym, cname, sec, close_px, sma200, de, roe, opm, ret20, score in [
                ("MOCK_NAN", "Mock NaN Corp", "Technology", 100.0, float("inf"), float("-inf"), None, None, None, None),
                ("MOCK_CLEAN", "Mock Clean Corp", "Energy", 150.0, 140.0, 0.25, 18.5, 22.0, 0.05, 85.0),
            ]:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO securities_master (
                        symbol, company_name, isin, industry, sector, macro_sector, is_active, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 1, '2025-04-01T00:00:00Z')
                    """,
                    (sym, cname, f"INE{sym[:6]}01", sec, sec, sec),
                )
                conn.execute(
                    """
                    INSERT OR REPLACE INTO ohlcv_daily (
                        symbol, trading_date, series, open, high, low, close, adj_close, adj_factor_cum,
                        volume, turnover, provenance_class, data_status, is_synthetic,
                        is_eligible_for_live_analytics, is_eligible_for_backtest, is_eligible_for_training,
                        source, retrieval_timestamp
                    ) VALUES (?, ?, 'EQ', ?, ?, ?, ?, ?, 1.0, 50000, ?, 'EXCHANGE_OFFICIAL', 'final_settled', 0, 1, 1, 1, 'nse_bhavcopy', '2025-04-01T00:00:00Z')
                    """,
                    (sym, latest_d, close_px, close_px * 1.01, close_px * 0.99, close_px, close_px, close_px * 50000.0),
                )
                conn.execute(
                    """
                    INSERT OR REPLACE INTO quant_factors_daily (
                        symbol, trading_date, ret_1d, ret_5d, ret_20d, vol_20d_annualized,
                        sma_20, sma_50, sma_200, volume_ratio_20d, beta_60d_nifty,
                        roe_pct, debt_to_equity, opm_pct, ttm_pe, is_orphaned,
                        is_volume_spike_ratio, is_volume_spike_zscore
                    ) VALUES (?, ?, 0.01, 0.02, ?, 0.18, ?, ?, ?, 1.1, 1.0, ?, ?, ?, 18.0, 0, 0, 0)
                    """,
                    (sym, latest_d, ret20, close_px, close_px, sma200, roe, de, opm),
                )
            return

        symbols = ["TATAPOWER", "IDEA"] + [f"EQ_{i:03d}" for i in range(58)]
        for idx, sym in enumerate(symbols):
            conn.execute(
                """
                INSERT OR REPLACE INTO securities_master (
                    symbol, company_name, isin, industry, sector, macro_sector, is_active, updated_at
                ) VALUES (?, ?, ?, 'Energy', 'Energy', 'Energy', 1, '2025-04-01T00:00:00Z')
                """,
                (sym, f"{sym} Ltd", f"INE{idx:09d}"),
            )
            px = 120.0 + idx
            # Seed 65 verified bars for TATAPOWER so /status is READY; 1 latest bar for the rest
            sym_dates = dates if sym == "TATAPOWER" else [latest_d]
            for dt in sym_dates:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO ohlcv_daily (
                        symbol, trading_date, series, open, high, low, close, adj_close, adj_factor_cum,
                        volume, turnover, provenance_class, data_status, is_synthetic,
                        is_eligible_for_live_analytics, is_eligible_for_backtest, is_eligible_for_training,
                        source, retrieval_timestamp
                    ) VALUES (?, ?, 'EQ', ?, ?, ?, ?, ?, 1.0, 50000, ?, 'EXCHANGE_OFFICIAL', 'final_settled', 0, 1, 1, 1, 'nse_bhavcopy', '2025-04-01T00:00:00Z')
                    """,
                    (sym, dt, px, px * 1.01, px * 0.99, px, px, px * 50000.0),
                )
            roe_val = None if sym == "IDEA" else 16.5 + (idx % 10)
            de_val = None if sym == "IDEA" else 0.30
            conn.execute(
                """
                INSERT OR REPLACE INTO quant_factors_daily (
                    symbol, trading_date, ret_1d, ret_5d, ret_20d, vol_20d_annualized,
                    sma_20, sma_50, sma_200, volume_ratio_20d, beta_60d_nifty,
                    roe_pct, debt_to_equity, opm_pct, ttm_pe, is_orphaned,
                    is_volume_spike_ratio, is_volume_spike_zscore
                ) VALUES (?, ?, 0.01, 0.02, 0.04, 0.18, ?, ?, ?, 1.1, 1.0, ?, ?, 20.0, 18.0, 0, 0, 0)
                """,
                (sym, latest_d, px * 0.99, px * 0.97, px * 0.94, roe_val, de_val),
            )


class TestApiNanHandlingAndRoutes(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls._tmpdir = tempfile.TemporaryDirectory(prefix="mil_b641_nan_")
        cls.db_path = str(Path(cls._tmpdir.name) / "api_nan_main.db")
        cls.nan_db_path = str(Path(cls._tmpdir.name) / "api_nan_two.db")
        _seed_screener_and_status_db(cls.db_path, two_stock_nan_mode=False)
        _seed_screener_and_status_db(cls.nan_db_path, two_stock_nan_mode=True)
        cls._patches = [
            patch.object(api_utils, "DATABASE_PATH", cls.db_path),
            patch.object(routes_market, "DATABASE_PATH", cls.db_path),
            patch.object(api_main, "DATABASE_PATH", cls.db_path, create=True),
        ]
        for p in cls._patches:
            p.start()
        cls.client = TestClient(app)

    @classmethod
    def tearDownClass(cls):
        for p in reversed(cls._patches):
            p.stop()
        cls._tmpdir.cleanup()

    def setUp(self):
        invalidate_screener_cache()

    def test_01_sanitize_for_json_unit(self):
        """Verify sanitize_for_json recursively converts NaN, Inf, and DataFrames to None."""
        raw_payload = {
            "normal_float": 12.34,
            "nan_val": float("nan"),
            "inf_val": float("inf"),
            "neg_inf_val": float("-inf"),
            "np_nan": np.nan,
            "nested_dict": {
                "inner_nan": float("nan"),
                "inner_list": [1.0, float("inf"), np.nan, 4.0]
            },
            "dataframe": pd.DataFrame({
                "col_a": [1.0, np.nan, float("inf")],
                "col_b": ["x", None, "z"]
            })
        }

        sanitized = sanitize_for_json(raw_payload)

        # Standard json.dumps must not raise ValueError
        encoded = json.dumps(sanitized)
        decoded = json.loads(encoded)

        self.assertEqual(decoded["normal_float"], 12.34)
        self.assertIsNone(decoded["nan_val"])
        self.assertIsNone(decoded["inf_val"])
        self.assertIsNone(decoded["neg_inf_val"])
        self.assertIsNone(decoded["np_nan"])
        self.assertIsNone(decoded["nested_dict"]["inner_nan"])
        self.assertIsNone(decoded["nested_dict"]["inner_list"][1])
        self.assertIsNone(decoded["nested_dict"]["inner_list"][2])
        self.assertEqual(decoded["nested_dict"]["inner_list"][0], 1.0)

        df_records = decoded["dataframe"]
        self.assertIsNone(df_records[1]["col_a"])
        self.assertIsNone(df_records[2]["col_a"])
        self.assertIsNone(df_records[1]["col_b"])

    def test_02_screener_mocked_nan_and_infinity(self):
        """Verify calling /api/v1/screener with factors containing NaN/Inf returns HTTP 200 with null values."""
        with patch.object(api_utils, "DATABASE_PATH", self.nan_db_path), \
             patch.object(routes_market, "DATABASE_PATH", self.nan_db_path), \
             patch.object(api_main, "DATABASE_PATH", self.nan_db_path, create=True):
            invalidate_screener_cache()
            resp = self.client.get("/api/v1/screener?limit=10")
            self.assertEqual(resp.status_code, 200)

            data = resp.json()
            self.assertEqual(data["returned_count"], 2)

            nan_stock = next(r for r in data["results"] if r["symbol"] == "MOCK_NAN")
            self.assertIsNone(nan_stock["sma_200"])
            self.assertIsNone(nan_stock["debt_to_equity"])
            self.assertIsNone(nan_stock["roe_pct"])
            self.assertIsNone(nan_stock["opm_pct"])
            self.assertIsNone(nan_stock["excess_ret_20d"])
            self.assertIsNone(nan_stock["composite_score"])

            clean_stock = next(r for r in data["results"] if r["symbol"] == "MOCK_CLEAN")
            self.assertEqual(clean_stock["close"], 150.0)
            self.assertEqual(clean_stock["roe_pct"], 18.5)

    def test_03_screener_real_database_limit_54(self):
        """Verify calling /api/v1/screener?limit=54 on disposable database returns HTTP 200 without NaN crash."""
        resp = self.client.get("/api/v1/screener?limit=54")
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertGreaterEqual(data["returned_count"], 50)
        self.assertIn("results", data)

        for item in data["results"]:
            self.assertIsInstance(item["symbol"], str)
            for k, v in item.items():
                if isinstance(v, float):
                    self.assertFalse(math.isnan(v), f"Unsanitized NaN in {item['symbol']} -> {k}")
                    self.assertFalse(math.isinf(v), f"Unsanitized Inf in {item['symbol']} -> {k}")

    def test_04_tatapower_status_returns_200(self):
        """Verify GET /api/v1/stocks/TATAPOWER/status returns HTTP 200 with status READY (not 404)."""
        resp = self.client.get("/api/v1/stocks/TATAPOWER/status")
        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertEqual(payload["status"], "READY")
        self.assertEqual(payload["symbol"], "TATAPOWER")
        self.assertEqual(payload["progress_pct"], 100)
        self.assertIn("detail", payload)

    def test_05_unknown_status_returns_200_not_started(self):
        """Verify GET /api/v1/stocks/UNKNOWN_XYZ/status returns HTTP 200 with NOT_STARTED (never 404)."""
        resp = self.client.get("/api/v1/stocks/UNKNOWN_XYZ/status")
        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertEqual(payload["status"], "NOT_STARTED")
        self.assertEqual(payload["symbol"], "UNKNOWN_XYZ")
        self.assertEqual(payload["progress_pct"], 0)

    def test_06_route_without_prefix_returns_200(self):
        """Verify GET /stocks/{symbol}/status (without /api/v1) returns HTTP 200."""
        resp = self.client.get("/stocks/TATAPOWER/status")
        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertEqual(payload["status"], "READY")

    def test_07_active_ingestion_job_status(self):
        """Verify that when an ingestion job is active in _active_jobs, its progress dict is returned."""
        test_sym = "MOCK_INGEST_SYM"
        DynamicIngestionManager.update_ingestion_status(
            test_sym,
            status="INGESTING",
            progress_pct=45,
            step="BACKFILLING_OHLCV",
            detail="Mock backfill in progress..."
        )

        try:
            resp = self.client.get(f"/api/v1/stocks/{test_sym}/status")
            self.assertEqual(resp.status_code, 200)
            data = resp.json()
            self.assertEqual(data["status"], "INGESTING")
            self.assertEqual(data["progress_pct"], 45)
            self.assertEqual(data["step"], "BACKFILLING_OHLCV")
        finally:
            DynamicIngestionManager._active_jobs.pop(test_sym, None)


if __name__ == "__main__":
    unittest.main()
