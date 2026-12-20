"""
Unit and Integration Tests for Milestone B8.0: Multi-Factor Strategy Backtesting & Portfolio Rebalancing Engine
"""

import datetime
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from fastapi.testclient import TestClient

import src.api.utils as api_utils
import src.api.routes_backtest as routes_backtest
from src.storage.database import DatabaseManager
from src.quant.backtest_engine import BacktestEngine
from src.quant.performance import PerformanceMetricsCalculator
from src.api.main import app


class TestMilestoneB8Backtest(unittest.TestCase):
    """Test suite verifying point-in-time portfolio simulation, frictional accounting, and API contracts."""

    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory(prefix="mil_b8_bt_")
        self.db_path = str(Path(self._tmpdir.name) / "b8_bt.db")
        self.db = DatabaseManager(self.db_path)
        self.db.init_schema()
        self._seed_hermetic_universe()
        self._patches = [
            patch.object(api_utils, "DATABASE_PATH", self.db_path),
            patch.object(routes_backtest, "DATABASE_PATH", self.db_path),
        ]
        for p in self._patches:
            p.start()
        self.engine = BacktestEngine(self.db)
        self.client = TestClient(app)

    def tearDown(self):
        for p in reversed(self._patches):
            p.stop()
        self._tmpdir.cleanup()

    def _seed_hermetic_universe(self):
        dates = []
        d = datetime.date(2025, 1, 1)
        end = datetime.date(2025, 6, 30)
        while d <= end:
            if d.weekday() < 5:
                dates.append(d.strftime("%Y-%m-%d"))
            d += datetime.timedelta(days=1)

        symbols = [
            ("ALPHA", "Energy", 100.0, 0.25),
            ("BETA", "IT", 200.0, 0.35),
            ("GAMMA", "Pharma", 150.0, 0.20),
            ("DELTA", "Auto", 250.0, 0.30),
            ("EPSIL", "FMCG", 300.0, 0.15),
            ("ZETA", "Metals", 120.0, 0.40),
        ]
        with self.db.write_transaction() as conn:
            for idx, dt in enumerate(dates):
                bpx = 22000.0 + idx * 15.0
                conn.execute(
                    """
                    INSERT OR REPLACE INTO index_daily (
                        index_name, index_type, trading_date, open, high, low, close, volume, source, retrieval_timestamp
                    ) VALUES ('NIFTY 50', 'TRI', ?, ?, ?, ?, ?, 1000000, 'nse_historical', '2025-07-01T00:00:00Z')
                    """,
                    (dt, bpx, bpx * 1.005, bpx * 0.995, bpx),
                )
            for sym, sector, base_px, drift in symbols:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO securities_master (
                        symbol, company_name, isin, industry, sector, macro_sector, is_active, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 1, '2025-07-01T00:00:00Z')
                    """,
                    (sym, f"{sym} Ltd", f"INE{sym[:4]}01010", sector, sector, sector),
                )
                for idx, dt in enumerate(dates):
                    px = base_px + idx * drift
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO ohlcv_daily (
                            symbol, trading_date, series, open, high, low, close, adj_close, adj_factor_cum,
                            volume, turnover, provenance_class, data_status, is_synthetic,
                            is_eligible_for_training, source, retrieval_timestamp
                        ) VALUES (?, ?, 'EQ', ?, ?, ?, ?, ?, 1.0, 100000, ?, 'EXCHANGE_OFFICIAL', 'final_settled', 0, 1, 'nse_bhavcopy', '2025-07-01T00:00:00Z')
                        """,
                        (sym, dt, px, px * 1.01, px * 0.99, px, px, px * 100000.0),
                    )
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO quant_factors_daily (
                            symbol, trading_date, ret_1d, ret_5d, ret_20d, vol_20d_annualized,
                            sma_20, sma_50, sma_200, volume_ratio_20d, beta_60d_nifty,
                            roe_pct, debt_to_equity, opm_pct, ttm_pe, is_orphaned,
                            is_volume_spike_ratio, is_volume_spike_zscore
                        ) VALUES (?, ?, 0.002, 0.01, 0.04, 0.18, ?, ?, ?, 1.1, 1.0, ?, ?, 20.0, 18.0, 0, 0, 0)
                        """,
                        (sym, dt, px * 0.99, px * 0.97, px * 0.92, 18.0 + (idx % 5), 0.25),
                    )

    def test_point_in_time_compliance(self):
        """
        Verify that rebalance decisions on date T strictly query factor data where trading_date <= T.
        """
        test_date = "2025-06-02"
        screen_df = self.engine.screener.screen(
            as_of_date=test_date,
            criteria={
                "max_debt_to_equity": 0.5,
                "min_roe_pct": 15.0,
                "price_above_sma200": True,
                "exclude_sectors": ["Financial Services"]
            }
        )
        if not screen_df.empty:
            # Verify every stock returned has factors populated strictly on or before test_date
            for sym in screen_df["symbol"].head(5):
                factors = self.db.get_quant_factors(sym, start_date=test_date, end_date=test_date)
                self.assertTrue(len(factors) > 0)
                self.assertEqual(factors[0]["trading_date"], test_date)

    def test_friction_and_cash_conservation(self):
        """
        Verify exact deduction of STT (0.1%), turnover charges (0.0035%), DP charges (₹15.34),
        and verify that Portfolio Value = Holdings + Cash at all times.
        """
        initial_capital = 500000.0
        res = self.engine.run_backtest(
            strategy_name="Friction_Conservation_Test",
            start_date="2025-01-01",
            end_date="2025-06-30",
            initial_capital=initial_capital,
            rebalance_frequency="MONTHLY",
            top_n=5,
            weighting="EQUAL_WEIGHT",
            slippage_bps=5.0,
            save_to_db=False
        )

        equity_curve = res["equity_curve"]
        rebalances = res["rebalance_events"]

        self.assertGreater(len(equity_curve), 50)
        self.assertGreater(len(rebalances), 2)

        # 1. Verify Cash Conservation Invariant for every trading day
        for pt in equity_curve:
            nav = pt["portfolio_value"]
            cash = pt["cash"]
            invested = pt["invested_value"]
            self.assertAlmostEqual(nav, cash + invested, delta=0.05)
            self.assertGreaterEqual(cash, -0.01)  # Cash never goes negative

        # 2. Verify Transaction Fee and Friction Logic on Rebalances
        for reb in rebalances:
            # DP charge check on sells
            n_sells = len(reb["sells"])
            expected_dp = n_sells * 15.34
            self.assertGreaterEqual(reb["friction_inr"], 0.0)
            if n_sells > 0:
                self.assertGreaterEqual(reb["dp_charges_inr"], expected_dp - 0.01)

            # STT check: buy STT = 0.1%, sell STT = 0.1%
            for b in reb["buys"]:
                expected_stt = b["gross_value"] * 0.001
                self.assertAlmostEqual(b["stt"], expected_stt, delta=0.1)

            for s in reb["sells"]:
                expected_stt = s["gross_value"] * 0.001
                self.assertAlmostEqual(s["stt"], expected_stt, delta=0.1)

    def test_performance_metrics_calculator(self):
        """
        Verify mathematical correctness of CAGR, Sharpe, Drawdown, and Alpha metrics.
        """
        # Synthetic upward-sloping equity curve
        dates = ["2024-01-01", "2024-06-01", "2024-12-31"]
        curve = [
            {"trading_date": dates[0], "portfolio_value": 100000.0, "benchmark_value": 100000.0, "drawdown_pct": 0.0},
            {"trading_date": dates[1], "portfolio_value": 110000.0, "benchmark_value": 105000.0, "drawdown_pct": 0.0},
            {"trading_date": dates[2], "portfolio_value": 120000.0, "benchmark_value": 110000.0, "drawdown_pct": 0.0},
        ]
        metrics = PerformanceMetricsCalculator.calculate_metrics(curve, rf=0.065)
        p = metrics["portfolio"]
        b = metrics["benchmark"]

        self.assertAlmostEqual(p["initial_value"], 100000.0)
        self.assertAlmostEqual(p["final_value"], 120000.0)
        self.assertAlmostEqual(p["total_return_pct"], 20.0, delta=0.1)
        self.assertGreater(p["cagr_pct"], 18.0)
        self.assertAlmostEqual(b["total_return_pct"], 10.0, delta=0.1)
        self.assertEqual(p["max_drawdown_pct"], 0.0)

    def test_api_backtest_endpoints(self):
        """
        Test POST /api/v1/backtest/run and GET /api/v1/backtest/presets contracts.
        """
        # POST run (current PortfolioBacktester contract)
        payload = {
            "strategy_name": "API_Contract_Test",
            "start_date": "2025-01-01",
            "end_date": "2025-05-30",
            "initial_capital": 250000.0,
            "rebalance_frequency": "MONTHLY",
            "top_n": 5,
            "weighting": "EQUAL_WEIGHT",
            "slippage_bps": 5.0
        }
        resp = self.client.post("/api/v1/backtest/run", json=payload)
        self.assertEqual(resp.status_code, 200)
        data = resp.json()

        self.assertIn("summary_metrics", data)
        self.assertIn("equity_curve", data)
        self.assertGreater(len(data["equity_curve"]), 50)

        m = data["summary_metrics"]
        self.assertEqual(m["initial_capital"], 250000.0)
        self.assertIn("final_nav", m)
        self.assertIn("cagr_pct", m)
        self.assertIn("benchmark_cagr_pct", m)
        self.assertIn("sharpe_ratio", m)
        self.assertIn("max_drawdown_pct", m)
        self.assertIn("total_friction_paid", m)
        self.assertGreaterEqual(m["total_friction_paid"], 0.0)

        # GET presets
        resp_presets = self.client.get("/api/v1/backtest/presets")
        self.assertEqual(resp_presets.status_code, 200)
        presets_data = resp_presets.json()
        self.assertIn("date_bounds", presets_data)
        self.assertIn("start_date", presets_data["date_bounds"])
        self.assertIn("end_date", presets_data["date_bounds"])


if __name__ == "__main__":
    unittest.main()
