"""
tests/test_phase3_quant_and_tax.py
Hermetic tests for Phase 3 Quant Mathematics, Session-Clustered ACI Conformal,
Fee Engine (post-Oct 2024 0.00297% NSE TXN), FIFO STCG/LTCG Tax & Once-Per-ISIN-Day DP,
Single-Basis TTMBuilder, Corwin-Schultz Spread, and Sortino Denominator.
"""
from __future__ import annotations

import sqlite3
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest

from src.fundamentals.ttm_builder import compute_strict_single_basis_ttm
from src.portfolio.fee_engine import NSE_TXN_RATE
from src.portfolio.fifo_tax_compliance import (
    TaxLot,
    allocate_cdsl_dp_charges,
    apply_corporate_action_to_lots,
    compute_fy_tax_summary,
    compute_xirr,
    match_fifo_lots_with_tax,
)
from src.quant.conformal_aci import calibrate_session_clustered_conformal
from src.quant.microstructure import estimate_corwin_schultz_spread
from src.quant.performance import PerformanceMetricsCalculator


def test_fee_engine_post_oct_2024_nse_txn_rate():
    assert NSE_TXN_RATE == pytest.approx(0.0000297, abs=1e-9)


def test_fifo_single_dp_charge_across_multiple_lots():
    lots = [
        TaxLot("L1", "INFY", "INE009A01021", "2024-01-10", 10.0, 1400.0),
        TaxLot("L2", "INFY", "INE009A01021", "2024-06-15", 15.0, 1500.0),
        TaxLot("L3", "INFY", "INE009A01021", "2025-11-20", 25.0, 1600.0),
    ]
    matches, unmatched = match_fifo_lots_with_tax(
        lots=lots,
        sell_exec_id="SELL-1",
        sell_date="2026-02-10",
        sell_qty=50.0,
        sell_price_inr=1800.0,
        total_leg_charges_inr=100.0,
        is_first_sell_of_isin_today=True,
    )
    assert unmatched == 0.0
    assert len(matches) == 3
    # Sum of DP across all 3 matched lots MUST equal Rs 23.60 ONCE, never 3 * 23.60!
    assert sum(m.dp_charge_inr for m in matches) == pytest.approx(23.60, abs=1e-6)
    assert matches[0].tax_bucket == "LTCG"
    assert matches[1].tax_bucket == "LTCG"
    assert matches[2].tax_bucket == "STCG"

    fy = compute_fy_tax_summary(matches)
    assert "FY2025-26" in fy
    assert fy["FY2025-26"]["total_dp_charges_inr"] == pytest.approx(23.60, abs=1e-6)
    assert fy["FY2025-26"]["stcg_tax_inr"] > 0.0


def test_allocate_cdsl_dp_charges_dedup_per_account_date_isin():
    debits = allocate_cdsl_dp_charges(
        [
            {"account_id": "A1", "sell_date": "2026-02-10", "isin": "INE009A01021", "qty": 10},
            {"account_id": "A1", "sell_date": "2026-02-10", "isin": "INE009A01021", "qty": 15},
            {"account_id": "A1", "sell_date": "2026-02-11", "isin": "INE009A01021", "qty": 5},
        ]
    )
    assert len(debits) == 2
    assert sum(debits.values()) == pytest.approx(47.20, abs=1e-6)


def test_corporate_action_lots_split_and_bonus():
    lots = [TaxLot("L1", "KOTAKBANK", "INE237A01028", "2025-01-01", 10.0, 2000.0)]
    apply_corporate_action_to_lots(lots, "SPLIT", "2026-01-14", 5.0)
    assert lots[0].remaining_qty == pytest.approx(50.0)
    assert lots[0].cost_per_share_inr == pytest.approx(400.0)
    assert lots[0].acquired_date == "2025-01-01"

    apply_corporate_action_to_lots(lots, "BONUS", "2026-06-01", 1.0)
    assert len(lots) == 2
    assert lots[1].acquired_date == "2026-06-01"
    assert lots[1].cost_per_share_inr == 0.0
    assert lots[1].remaining_qty == pytest.approx(50.0)


def test_compute_xirr():
    # -10000 -> +11200 after exactly 1 year = 12.0% XIRR
    xirr = compute_xirr([("2025-01-01", -10000.0), ("2026-01-01", 11200.0)])
    assert xirr == pytest.approx(12.0, abs=0.1)


def test_tradebook_symbol_no_tata_substring_collision():
    from src.portfolio.tradebook_engine import EncryptedTradebookEngine

    eng = EncryptedTradebookEngine.__new__(EncryptedTradebookEngine)
    assert eng._extract_symbol_from_scrip("TATA STEEL LIMITED", {}) == "TATASTEEL"
    assert eng._extract_symbol_from_scrip("TATA POWER CO LTD", {}) == "TATAPOWER"
    assert eng._extract_symbol_from_scrip("TATA MOTORS LTD", {}) == "TATAMOTORS"


def test_strict_single_basis_ttm_no_mixing_and_net_debt():
    conn = sqlite3.connect(":memory:")
    conn.executescript(
        """
        CREATE TABLE financial_statements_quarterly (
            symbol TEXT, period_end_date TEXT, filing_date TEXT, reporting_basis TEXT,
            revenue REAL, ebitda REAL, ebit REAL, net_profit REAL,
            total_debt REAL, total_equity REAL, cash_and_equivalents REAL,
            is_sector_imputed INTEGER DEFAULT 0, is_carry_forward_duplicate INTEGER DEFAULT 0
        );
        INSERT INTO financial_statements_quarterly VALUES
            ('TCS', '2026-03-31', '2026-04-15', 'CONSOLIDATED', 60000, 16000, 14500, 12000, 8000, 90000, 45000, 0, 0),
            ('TCS', '2025-12-31', '2026-01-15', 'CONSOLIDATED', 59000, 15500, 14000, 11500, 8000, 88000, 42000, 0, 0),
            ('TCS', '2025-09-30', '2025-10-15', 'CONSOLIDATED', 58000, 15000, 13500, 11000, 8000, 86000, 40000, 0, 0),
            ('TCS', '2025-06-30', '2025-07-15', 'CONSOLIDATED', 57000, 14500, 13000, 10500, 8000, 84000, 38000, 0, 0),
            ('TCS', '2026-03-31', '2026-04-15', 'STANDALONE',   50000, 13000, 12000, 10000, 5000, 80000, 30000, 0, 0);
        """
    )
    res = compute_strict_single_basis_ttm(conn, "TCS", "2026-05-01")
    assert res is not None
    assert res["reporting_basis"] == "CONSOLIDATED"
    assert res["ttm_revenue_cr"] == pytest.approx(234000.0)
    assert res["ttm_ebit_cr"] == pytest.approx(55000.0)
    assert res["ebit_estimated"] is False
    assert res["net_debt_cr"] == pytest.approx(-37000.0)


def test_corwin_schultz_positive_on_wider_intraday_spread():
    n = 30
    narrow_s = estimate_corwin_schultz_spread(pd.Series([100.2] * n), pd.Series([99.8] * n))
    wide_s = estimate_corwin_schultz_spread(pd.Series([103.0] * n), pd.Series([97.0] * n))
    assert float(wide_s.iloc[-1]) > float(narrow_s.iloc[-1])


def test_sortino_uses_full_session_denominator():
    # 99 positive +1% days, 1 negative -5% day -> downside dev uses N=100, NOT N=1!
    dates = pd.bdate_range("2025-01-01", periods=101).strftime("%Y-%m-%d").tolist()
    nav = [100.0]
    for i in range(100):
        r = -0.05 if i == 50 else 0.005
        nav.append(nav[-1] * (1.0 + r))
    curve = [{"trading_date": d, "portfolio_value": v, "benchmark_value": v} for d, v in zip(dates, nav)]
    metrics = PerformanceMetricsCalculator.calculate_metrics(curve, rf=0.0)
    assert metrics["portfolio"]["sortino_ratio"] > 5.0


def test_conformal_aci_monotonic_horizons():
    rng = np.random.default_rng(7)
    rows = []
    dates = [f"2026-01-{d:02d}" for d in range(1, 21)]
    for dt in dates:
        for h in (5, 10, 20):
            for _ in range(10):
                vol = 0.015
                err = abs(rng.normal(0.0, vol * np.sqrt(h)))
                rows.append(
                    {
                        "trading_date": dt,
                        "regime": "LOW_VOL_TREND",
                        "horizon_days": h,
                        "y_true_adj": err,
                        "y_pred_alpha": 0.0,
                        "vol_daily_garch": vol,
                    }
                )
    out = calibrate_session_clustered_conformal(pd.DataFrame(rows), horizons=[5, 10, 20], rolling_sessions_eval=20)
    cells = out["cells"]["LOW_VOL_TREND"]
    assert cells[5]["q_80"] <= cells[10]["q_80"] <= cells[20]["q_80"]
    assert out["global_drift_status"] == "CONFORMAL_HEALTHY"
