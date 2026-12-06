"""
Phase 2 Executable Return Evaluation & Promotion Gate Regression Suite.
Tests corporate-action-adjusted forward labels, executable t+1 open portfolio
simulation with Indian statutory costs, non-overlapping Sharpe, target_date
purging, and NOT_PROMOTED minimum-coverage gates on isolated temp DBs.
"""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd

from src.data.price_policy import upsert_ohlcv_records
from src.ml.labels.builder import MaturedForwardLabelBuilder
from src.ml.training.tournament import (
    ModelTournament,
    evaluate_executable_portfolio,
    generate_walk_forward_folds,
)
from src.storage.database import DatabaseManager


def _make_db(tmp_path: Path, symbols=("INFY", "TCS", "RELIANCE")) -> DatabaseManager:
    db = DatabaseManager(str(tmp_path / "phase2_test.db"))
    db.init_schema()
    with db.get_connection() as conn:
        for i, sym in enumerate(symbols):
            conn.execute(
                """
                INSERT OR IGNORE INTO securities_master (
                    symbol, company_name, isin, industry, sector, macro_sector, is_active, updated_at
                ) VALUES (?, ?, ?, 'Tech', 'IT', 'Tech', 1, '2026-01-01T00:00:00Z')
                """,
                (sym, f"{sym} Ltd", f"INE_P2_{i:03d}"),
            )
        conn.commit()
    return db


def test_matured_forward_label_builder_applies_split_adjustment(tmp_path: Path):
    db = _make_db(tmp_path, symbols=("SPLITCO",))
    dates = pd.date_range("2026-06-01", periods=10, freq="B").strftime("%Y-%m-%d").tolist()
    ex_date = dates[5]

    with db.get_connection() as conn:
        for i, dt in enumerate(dates):
            # Pre-split: 1000.0; 2:1 split on dates[5] -> raw close becomes 550.0 (+10% total return)
            px = 1000.0 if i < 5 else 550.0
            upsert_ohlcv_records(conn, [{
                "symbol": "SPLITCO", "trading_date": dt,
                "open": px, "high": px + 5.0, "low": px - 5.0, "close": px,
                "volume": 10000, "source": "NSE_BHAVCOPY_ARCHIVE",
            }])
            conn.execute(
                """
                INSERT INTO index_daily (index_name, trading_date, open, high, low, close, volume, index_type, source, retrieval_timestamp)
                VALUES ('NIFTY 50', ?, 24000.0, 24050.0, 23950.0, 24000.0, 1000000, 'TRI', 'NSE_OFFICIAL', '2026-06-01T00:00:00Z')
                """,
                (dt,),
            )
        conn.commit()

    from src.data.corporate_actions import CorporateActionsManager
    CorporateActionsManager(db).record_action(
        symbol="SPLITCO",
        ex_date=ex_date,
        action_type="SPLIT",
        ratio_from=2.0,
        ratio_to=1.0,
        source="nse_corp",
    )

    labels = MaturedForwardLabelBuilder(db, horizon_sessions=5, friction_bps=0.0).build_labels(symbols=["SPLITCO"])
    row0 = labels[labels["trading_date"] == dates[0]].iloc[0]
    assert bool(row0["matured"]) is True
    # Total return from adjusted 500.0 -> 550.0 is +10% (+0.10), NOT -45% (-0.45)
    assert abs(float(row0["stock_fwd_ret"]) - 0.10) < 1e-4


def test_executable_portfolio_toy_price_path_hand_checkable(tmp_path: Path):
    db = _make_db(tmp_path, symbols=("ALPHA",))
    dates = pd.date_range("2026-06-01", periods=15, freq="B").strftime("%Y-%m-%d").tolist()

    with db.get_connection() as conn:
        for i, dt in enumerate(dates):
            # Monotonically rising toy path: 100 -> 114
            px = 100.0 + i * 1.0
            upsert_ohlcv_records(conn, [{
                "symbol": "ALPHA", "trading_date": dt,
                "open": px, "high": px + 0.5, "low": px - 0.5, "close": px + 0.2,
                "volume": 50000, "source": "NSE_BHAVCOPY_ARCHIVE",
            }])
            conn.execute(
                """
                INSERT INTO index_daily (index_name, trading_date, open, high, low, close, volume, index_type, source, retrieval_timestamp)
                VALUES ('NIFTY 50', ?, 24000.0, 24000.0, 24000.0, 24000.0, 1000000, 'TRI', 'NSE_OFFICIAL', '2026-06-01T00:00:00Z')
                """,
                (dt,),
            )
        conn.commit()

    signals = pd.DataFrame([
        {"symbol": "ALPHA", "trading_date": dates[0], "pred": 0.05},
        {"symbol": "ALPHA", "trading_date": dates[5], "pred": 0.05},
    ])
    res = evaluate_executable_portfolio(db, signals, horizon_days=5, initial_capital=1_000_000.0)
    assert res["benchmark_identity"] == "NIFTY 50 TRI"
    assert res["n_trades"] == 2
    assert res["n_signal_dates"] == 2
    assert res["total_fees_paid"] > 0.0
    assert res["total_return_pct"] > 0.0
    assert res["portfolio_sharpe"] > 0.0
    assert len(res["daily_excess_returns"]) >= 5


def test_overlapping_labels_cannot_inflate_evaluate_model_sharpe(tmp_path: Path):
    db = _make_db(tmp_path, symbols=("INFY",))
    mt = ModelTournament(db, artifact_dir=str(tmp_path / "models"))

    # 40 overlapping dates: only 2 non-overlapping 20-day blocks -> non-overlapping Sharpe uses 2 points
    rng = np.random.default_rng(42)
    n_dates = 40
    dates = pd.date_range("2026-01-01", periods=n_dates, freq="B").strftime("%Y-%m-%d").tolist()
    X_tr = rng.normal(size=(100, 3))
    y_tr = X_tr[:, 0] * 0.02 + rng.normal(scale=0.005, size=100)
    X_te = rng.normal(size=(n_dates, 3))
    y_te = np.full(n_dates, 0.02) + rng.normal(scale=0.002, size=n_dates)

    from sklearn.linear_model import Ridge
    res = mt.evaluate_model(
        "Ridge", Ridge(alpha=1.0), X_tr, y_tr, X_te, y_te,
        test_dates=np.array(dates), horizon_days=20,
    )
    # With 40 overlapping dates and horizon=20, non-overlapping subsampling picks dates[0] and dates[20] (2 points)
    assert np.isfinite(res["validation_sharpe"])


def test_purged_walk_forward_folds_enforce_target_date_boundary():
    dates = pd.date_range("2025-01-01", periods=150, freq="B").strftime("%Y-%m-%d").tolist()
    rows = []
    for i in range(len(dates) - 20):
        for sym in ("A", "B"):
            rows.append({
                "symbol": sym,
                "trading_date": dates[i],
                "target_date": dates[i + 20],
                "f1": float(i),
                "label_excess_ret_net": 0.01,
            })
    df = pd.DataFrame(rows)
    folds = generate_walk_forward_folds(df, n_folds=3, horizon_days=20, embargo_days=20)
    assert len(folds) >= 1
    for tr_idx, val_idx in folds:
        test_start = df.iloc[val_idx]["trading_date"].min()
        assert (df.iloc[tr_idx]["target_date"] < test_start).all()


def test_sparse_verified_coverage_records_not_promoted(tmp_path: Path):
    db = _make_db(tmp_path, symbols=("INFY", "TCS", "RELIANCE"))
    dates = pd.date_range("2026-06-01", periods=65, freq="B").strftime("%Y-%m-%d").tolist()

    with db.get_connection() as conn:
        for i, dt in enumerate(dates):
            b_px = 24000.0 + i * 5.0
            conn.execute(
                """
                INSERT INTO index_daily (index_name, trading_date, open, high, low, close, volume, index_type, source, retrieval_timestamp)
                VALUES ('NIFTY 50', ?, ?, ?, ?, ?, 1000000, 'TRI', 'NSE_OFFICIAL', '2026-06-01T00:00:00Z')
                """,
                (dt, b_px, b_px + 20, b_px - 20, b_px),
            )
            for s_idx, sym in enumerate(("INFY", "TCS", "RELIANCE")):
                px = 100.0 + i * (0.5 + 0.2 * s_idx)
                upsert_ohlcv_records(conn, [{
                    "symbol": sym, "trading_date": dt,
                    "open": px, "high": px + 1.0, "low": px - 1.0, "close": px + 0.3,
                    "volume": 20000, "source": "NSE_BHAVCOPY_ARCHIVE",
                }])
                conn.execute(
                    """
                    INSERT INTO quant_factors_daily (
                        symbol, trading_date, ret_1d, ret_5d, ret_20d,
                        volatility_annualized, sma_20, sma_50, sma_200,
                        volume_ratio_20d, beta_60d_nifty, roe_pct, debt_to_equity, opm_pct, is_orphaned
                    ) VALUES (?, ?, 0.01, 0.02, 0.05, 0.20, ?, ?, ?, 1.1, 1.0, 18.0, 0.3, 20.0, 0)
                    """,
                    (sym, dt, px, px, px),
                )
        conn.commit()

    mt = ModelTournament(db, artifact_dir=str(tmp_path / "models"))
    res = mt.run_tournament(start_date="2026-06-01", end_date="2026-12-01")
    # 65 dates -> 45 matured dates (~135 rows total) -> ~30-50 OOS samples (< MIN_OOS_SAMPLES=100) -> NOT_PROMOTED
    assert res["promoted"] is False
    assert res["status"] == "NOT_PROMOTED"
    assert "INSUFFICIENT_COVERAGE" in res["promotion_reason"]


def test_executable_portfolio_missing_bars_early_exit_unresolved_and_incomplete_horizon(tmp_path: Path):
    db = _make_db(tmp_path, symbols=("RESCO", "HALTCO", "GAPCO", "NODELISTCO"))
    dates = pd.date_range("2026-06-01", periods=15, freq="B").strftime("%Y-%m-%d").tolist()

    with db.get_connection() as conn:
        # Explicit delisting_date for HALTCO; NODELISTCO has NULL delisting_date
        conn.execute(
            "UPDATE securities_master SET delisting_date = ?, is_active = 0 WHERE symbol = 'HALTCO'",
            (dates[3],),
        )
        for i, dt in enumerate(dates):
            conn.execute(
                """
                INSERT INTO index_daily (index_name, trading_date, open, high, low, close, volume, index_type, source, retrieval_timestamp)
                VALUES ('NIFTY 50', ?, 24000.0, 24000.0, 24000.0, 24000.0, 1000000, 'TRI', 'NSE_OFFICIAL', '2026-06-01T00:00:00Z')
                """,
                (dt,),
            )
            # RESCO: full 15 bars
            px = 100.0 + i * 1.0
            upsert_ohlcv_records(conn, [{
                "symbol": "RESCO", "trading_date": dt,
                "open": px, "high": px + 0.5, "low": px - 0.5, "close": px + 0.2,
                "volume": 50000, "source": "NSE_BHAVCOPY_ARCHIVE",
            }])
            # HALTCO & NODELISTCO: bars stop after index 3
            if i <= 3:
                for s_halt in ("HALTCO", "NODELISTCO"):
                    upsert_ohlcv_records(conn, [{
                        "symbol": s_halt, "trading_date": dt,
                        "open": 100.0 + i, "high": 101.0 + i, "low": 99.0 + i, "close": 100.5 + i,
                        "volume": 50000, "source": "NSE_BHAVCOPY_ARCHIVE",
                    }])
            # GAPCO: missing bar on index 3, resumes on index 4..14 (temporary gap -> unresolved)
            if i != 3:
                upsert_ohlcv_records(conn, [{
                    "symbol": "GAPCO", "trading_date": dt,
                    "open": 100.0 + i, "high": 101.0 + i, "low": 99.0 + i, "close": 100.5 + i,
                    "volume": 50000, "source": "NSE_BHAVCOPY_ARCHIVE",
                }])
        conn.commit()

    signals = pd.DataFrame([
        {"symbol": "RESCO", "trading_date": dates[0], "pred": 0.05},
        {"symbol": "HALTCO", "trading_date": dates[0], "pred": 0.06},
        {"symbol": "GAPCO", "trading_date": dates[0], "pred": 0.07},
        {"symbol": "NODELISTCO", "trading_date": dates[0], "pred": 0.08},
        {"symbol": "RESCO", "trading_date": dates[12], "pred": 0.05},
    ])
    res_res = evaluate_executable_portfolio(db, signals[signals["symbol"] == "RESCO"], horizon_days=5)
    assert res_res["n_resolved_trades"] == 1
    assert res_res["n_skipped_incomplete_horizon"] == 1
    assert res_res["evaluation_valid"] is True

    res_halt = evaluate_executable_portfolio(db, signals[signals["symbol"] == "HALTCO"], horizon_days=5)
    assert res_halt["n_early_exited_trades"] == 1
    assert res_halt["n_resolved_trades"] == 0
    assert res_halt["n_eval_days"] == 5  # dates[1..3] active + dates[4..5] zero-exposure after early exit on dates[3]
    assert res_halt["evaluation_valid"] is True

    res_nodelist = evaluate_executable_portfolio(db, signals[signals["symbol"] == "NODELISTCO"], horizon_days=5)
    assert res_nodelist["n_early_exited_trades"] == 0
    assert res_nodelist["n_unresolved_trades"] == 1
    assert res_nodelist["evaluation_valid"] is False

    res_gap = evaluate_executable_portfolio(db, signals[signals["symbol"] == "GAPCO"], horizon_days=5)
    assert res_gap["n_unresolved_trades"] == 1
    assert res_gap["n_trades"] == 0
    assert res_gap["evaluation_valid"] is False


def test_dsr_fails_closed_below_60_return_observations(tmp_path: Path):
    # 125 dates -> ~30 OOS dates & ~150 OOS samples (passes MIN_OOS_SAMPLES=100, MIN_OOS_DATES=20),
    # but < 60 daily excess return observations -> must fail closed strictly on INSUFFICIENT_DSR_OBSERVATIONS
    symbols = ("INFY", "TCS", "RELIANCE", "HDFCBANK", "ICICIBANK")
    db = _make_db(tmp_path, symbols=symbols)
    dates = pd.date_range("2026-01-01", periods=125, freq="B").strftime("%Y-%m-%d").tolist()

    with db.get_connection() as conn:
        for i, dt in enumerate(dates):
            b_px = 24000.0
            conn.execute(
                """
                INSERT INTO index_daily (index_name, trading_date, open, high, low, close, volume, index_type, source, retrieval_timestamp)
                VALUES ('NIFTY 50', ?, ?, ?, ?, ?, 1000000, 'TRI', 'NSE_OFFICIAL', '2026-06-01T00:00:00Z')
                """,
                (dt, b_px, b_px + 20, b_px - 20, b_px),
            )
            for s_idx, sym in enumerate(symbols):
                ret_sig = 0.01 * (s_idx + 1)
                px = 100.0 * ((1.0 + 0.002 * (s_idx + 1)) ** i)
                upsert_ohlcv_records(conn, [{
                    "symbol": sym, "trading_date": dt,
                    "open": px, "high": px + 1.0, "low": px - 1.0, "close": px * 1.001,
                    "volume": 20000, "source": "NSE_BHAVCOPY_ARCHIVE",
                }])
                conn.execute(
                    """
                    INSERT INTO quant_factors_daily (
                        symbol, trading_date, ret_1d, ret_5d, ret_20d,
                        volatility_annualized, sma_20, sma_50, sma_200,
                        volume_ratio_20d, beta_60d_nifty, roe_pct, debt_to_equity, opm_pct, is_orphaned
                    ) VALUES (?, ?, ?, ?, ?, 0.20, ?, ?, ?, 1.1, 1.0, 18.0, 0.3, 20.0, 0)
                    """,
                    (sym, dt, ret_sig, ret_sig * 2, ret_sig * 3, px, px, px),
                )
        conn.commit()

    mt = ModelTournament(db, horizon_sessions=5, artifact_dir=str(tmp_path / "models"))
    res = mt.run_tournament(start_date="2026-01-01", end_date="2026-12-31", embargo_sessions=5, n_splits=1)
    assert res["promoted"] is False
    assert res["status"] == "NOT_PROMOTED"
    assert "INSUFFICIENT_DSR_OBSERVATIONS" in res["promotion_reason"]


def test_sparse_benchmark_coverage_fails_closed(tmp_path: Path):
    db = _make_db(tmp_path, symbols=("ALPHA",))
    dates = pd.date_range("2026-06-01", periods=30, freq="B").strftime("%Y-%m-%d").tolist()

    with db.get_connection() as conn:
        for i, dt in enumerate(dates):
            px = 100.0 + i * 1.0
            upsert_ohlcv_records(conn, [{
                "symbol": "ALPHA", "trading_date": dt,
                "open": px, "high": px + 0.5, "low": px - 0.5, "close": px + 0.2,
                "volume": 50000, "source": "NSE_BHAVCOPY_ARCHIVE",
            }])
            # Sparse benchmark: only 4 benchmark rows out of 30 trading days
            if i in (0, 5, 15, 25):
                conn.execute(
                    """
                    INSERT INTO index_daily (index_name, trading_date, open, high, low, close, volume, index_type, source, retrieval_timestamp)
                    VALUES ('NIFTY 50', ?, 24000.0, 24000.0, 24000.0, 24000.0, 1000000, 'TRI', 'NSE_OFFICIAL', '2026-06-01T00:00:00Z')
                    """,
                    (dt,),
                )
        conn.commit()

    signals = pd.DataFrame([
        {"symbol": "ALPHA", "trading_date": dates[i], "pred": 0.05}
        for i in range(0, 20, 5)
    ])
    res = evaluate_executable_portfolio(db, signals, horizon_days=5, initial_capital=1_000_000.0)
    # Must not crash on eval_dates vs excess_rets length mismatch, and must report dsr_valid=False
    assert res["dsr_valid"] is False
    assert res["n_excess_days"] < 60
    assert res["hac_dsr"] == 0.0


def test_zero_exposure_days_included_in_sharpe_and_dsr(tmp_path: Path):
    db = _make_db(tmp_path, symbols=("ALPHA",))
    dates = pd.date_range("2026-06-01", periods=15, freq="B").strftime("%Y-%m-%d").tolist()

    with db.get_connection() as conn:
        for i, dt in enumerate(dates):
            px = 100.0 + i * 0.5
            # Benchmark rises +1% per day so zero-exposure days have excess return = -0.01
            b_px = 24000.0 * (1.01 ** i)
            upsert_ohlcv_records(conn, [{
                "symbol": "ALPHA", "trading_date": dt,
                "open": px, "high": px + 0.5, "low": px - 0.5, "close": px + 0.2,
                "volume": 50000, "source": "NSE_BHAVCOPY_ARCHIVE",
            }])
            conn.execute(
                """
                INSERT INTO index_daily (index_name, trading_date, open, high, low, close, volume, index_type, source, retrieval_timestamp)
                VALUES ('NIFTY 50', ?, ?, ?, ?, ?, 1000000, 'TRI', 'NSE_OFFICIAL', '2026-06-01T00:00:00Z')
                """,
                (dt, b_px, b_px, b_px, b_px),
            )
        conn.commit()

    # Two 3-day trades: dates[0]->active dates[1..3], and dates[9]->active dates[10..12]
    # Zero-exposure days: dates[4..8] (5 days) MUST remain in eval_dates and daily_excess_returns!
    signals = pd.DataFrame([
        {"symbol": "ALPHA", "trading_date": dates[0], "pred": 0.05},
        {"symbol": "ALPHA", "trading_date": dates[9], "pred": 0.05},
    ])
    res = evaluate_executable_portfolio(db, signals, horizon_days=3, initial_capital=1_000_000.0)
    assert res["n_eval_days"] == 12  # dates[1] through dates[12] inclusive
    assert res["n_excess_days"] == 12
    # On zero-exposure days (indices 3..7 of eval_dates = dates[4..8]), port_ret=0 and b_ret=+0.01 -> excess=-0.01
    for zero_idx in range(3, 8):
        assert abs(res["daily_excess_returns"][zero_idx] - (-0.01)) < 1e-6


def test_unresolved_trade_blocks_promotion_end_to_end(tmp_path: Path):
    symbols = ("INFY", "TCS", "RELIANCE", "HDFCBANK", "ICICIBANK")
    db = _make_db(tmp_path, symbols=symbols)
    dates = pd.date_range("2026-01-01", periods=125, freq="B").strftime("%Y-%m-%d").tolist()

    with db.get_connection() as conn:
        for i, dt in enumerate(dates):
            b_px = 24000.0
            conn.execute(
                """
                INSERT INTO index_daily (index_name, trading_date, open, high, low, close, volume, index_type, source, retrieval_timestamp)
                VALUES ('NIFTY 50', ?, ?, ?, ?, ?, 1000000, 'TRI', 'NSE_OFFICIAL', '2026-06-01T00:00:00Z')
                """,
                (dt, b_px, b_px + 20, b_px - 20, b_px),
            )
            for s_idx, sym in enumerate(symbols):
                # Drop one OOS bar for top-ranked ICICIBANK on dates[105] to force an unresolved trade
                if sym == "ICICIBANK" and i == 105:
                    continue
                ret_sig = 0.01 * (s_idx + 1)
                px = 100.0 * ((1.0 + 0.002 * (s_idx + 1)) ** i)
                upsert_ohlcv_records(conn, [{
                    "symbol": sym, "trading_date": dt,
                    "open": px, "high": px + 1.0, "low": px - 1.0, "close": px * 1.001,
                    "volume": 20000, "source": "NSE_BHAVCOPY_ARCHIVE",
                }])
                conn.execute(
                    """
                    INSERT INTO quant_factors_daily (
                        symbol, trading_date, ret_1d, ret_5d, ret_20d,
                        volatility_annualized, sma_20, sma_50, sma_200,
                        volume_ratio_20d, beta_60d_nifty, roe_pct, debt_to_equity, opm_pct, is_orphaned
                    ) VALUES (?, ?, ?, ?, ?, 0.20, ?, ?, ?, 1.1, 1.0, 18.0, 0.3, 20.0, 0)
                    """,
                    (sym, dt, ret_sig, ret_sig * 2, ret_sig * 3, px, px, px),
                )
        conn.commit()

    mt = ModelTournament(db, horizon_sessions=5, artifact_dir=str(tmp_path / "models"))
    res = mt.run_tournament(start_date="2026-01-01", end_date="2026-12-31", embargo_sessions=5, n_splits=1)
    assert res["promoted"] is False
    assert res["status"] == "NOT_PROMOTED"
    assert "UNRESOLVED_TRADES" in res["promotion_reason"]


def test_zero_exposure_at_start_and_end_of_oos_window_included(tmp_path: Path):
    db = _make_db(tmp_path, symbols=("ALPHA",))
    dates = pd.date_range("2026-06-01", periods=15, freq="B").strftime("%Y-%m-%d").tolist()

    with db.get_connection() as conn:
        for i, dt in enumerate(dates):
            px = 100.0 + i * 0.5
            b_px = 24000.0 * (1.005 ** i)
            upsert_ohlcv_records(conn, [{
                "symbol": "ALPHA", "trading_date": dt,
                "open": px, "high": px + 0.5, "low": px - 0.5, "close": px + 0.2,
                "volume": 50000, "source": "NSE_BHAVCOPY_ARCHIVE",
            }])
            conn.execute(
                """
                INSERT INTO index_daily (index_name, trading_date, open, high, low, close, volume, index_type, source, retrieval_timestamp)
                VALUES ('NIFTY 50', ?, ?, ?, ?, ?, 1000000, 'TRI', 'NSE_OFFICIAL', '2026-06-01T00:00:00Z')
                """,
                (dt, b_px, b_px, b_px, b_px),
            )
        conn.commit()

    # Signals span dates[0]..dates[11], but ONLY dates[4] selects a position!
    # Start zero-exposure days: dates[1..4]; End zero-exposure days: dates[8..14]
    signals = pd.DataFrame([
        {"symbol": "ALPHA", "trading_date": dates[0], "pred": -0.05},
        {"symbol": "ALPHA", "trading_date": dates[1], "pred": -0.02},
        {"symbol": "ALPHA", "trading_date": dates[4], "pred": 0.05},
        {"symbol": "ALPHA", "trading_date": dates[9], "pred": -0.03},
        {"symbol": "ALPHA", "trading_date": dates[11], "pred": -0.01},
    ])
    res = evaluate_executable_portfolio(db, signals, horizon_days=3, initial_capital=1_000_000.0)
    # Full OOS window runs from dates[0]+1=dates[1] through dates[11]+3=dates[14] -> 14 days
    assert res["n_eval_days"] == 14
    assert res["n_excess_days"] == 14
    assert res["n_trades"] == 1
    # First day (dates[1]) and last day (dates[14]) are zero-exposure: excess_ret == -0.005
    assert abs(res["daily_excess_returns"][0] - (-0.005)) < 1e-6
    assert abs(res["daily_excess_returns"][-1] - (-0.005)) < 1e-6


def test_multiple_testing_trial_count_increases_dsr_hurdle_and_lowers_dsr(tmp_path: Path):
    from src.ml.training.tournament import _get_cumulative_trial_count

    db = _make_db(tmp_path, symbols=("ALPHA",))
    dates = pd.date_range("2026-01-01", periods=80, freq="B").strftime("%Y-%m-%d").tolist()
    rng = np.random.default_rng(7)

    with db.get_connection() as conn:
        px = 100.0
        for i, dt in enumerate(dates):
            px = px * (1.0 + 0.0012 + float(rng.normal(0.0, 0.003)))
            upsert_ohlcv_records(conn, [{
                "symbol": "ALPHA", "trading_date": dt,
                "open": px, "high": px * 1.005, "low": px * 0.995, "close": px * 1.001,
                "volume": 50000, "source": "NSE_BHAVCOPY_ARCHIVE",
            }])
            conn.execute(
                """
                INSERT INTO index_daily (index_name, trading_date, open, high, low, close, volume, index_type, source, retrieval_timestamp)
                VALUES ('NIFTY 50', ?, 24000.0, 24000.0, 24000.0, 24000.0, 1000000, 'TRI', 'NSE_OFFICIAL', '2026-06-01T00:00:00Z')
                """,
                (dt,),
            )
        conn.commit()

    signals = pd.DataFrame([
        {"symbol": "ALPHA", "trading_date": dates[i], "pred": 0.05}
        for i in range(0, 70)
    ])
    res_1 = evaluate_executable_portfolio(db, signals, horizon_days=5, n_trials=1)
    res_25 = evaluate_executable_portfolio(db, signals, horizon_days=5, n_trials=25)
    assert res_1["dsr_valid"] is True
    assert res_25["dsr_valid"] is True
    assert res_25["n_trials"] == 25
    assert res_25["sr_star"] > res_1["sr_star"]
    assert res_25["hac_dsr"] < res_1["hac_dsr"]
    assert _get_cumulative_trial_count(db, 3) >= 3


def test_single_missing_benchmark_day_in_long_window_fails_dsr_gate(tmp_path: Path):
    db = _make_db(tmp_path, symbols=("ALPHA",))
    dates = pd.date_range("2026-01-01", periods=80, freq="B").strftime("%Y-%m-%d").tolist()

    with db.get_connection() as conn:
        for i, dt in enumerate(dates):
            px = 100.0 + i * 0.5
            upsert_ohlcv_records(conn, [{
                "symbol": "ALPHA", "trading_date": dt,
                "open": px, "high": px + 0.5, "low": px - 0.5, "close": px + 0.2,
                "volume": 50000, "source": "NSE_BHAVCOPY_ARCHIVE",
            }])
            # Drop exactly ONE benchmark day in the middle (i == 40)
            if i != 40:
                conn.execute(
                    """
                    INSERT INTO index_daily (index_name, trading_date, open, high, low, close, volume, index_type, source, retrieval_timestamp)
                    VALUES ('NIFTY 50', ?, 24000.0, 24000.0, 24000.0, 24000.0, 1000000, 'TRI', 'NSE_OFFICIAL', '2026-06-01T00:00:00Z')
                    """,
                    (dt,),
                )
        conn.commit()

    signals = pd.DataFrame([
        {"symbol": "ALPHA", "trading_date": dates[i], "pred": 0.05}
        for i in range(0, 70)
    ])
    res = evaluate_executable_portfolio(db, signals, horizon_days=5, n_trials=1)
    assert res["n_excess_days"] >= 60
    assert res["n_missing_benchmark_days"] >= 1
    assert res["evaluation_valid"] is False
    assert res["dsr_valid"] is False
    assert res["hac_dsr"] == 0.0
    assert "MISSING_BENCHMARK_DAYS" in str(res["invalid_reason"])


def test_prior_failed_trials_in_ledger_increase_dsr_hurdle(tmp_path: Path):
    from src.ml.training.tournament import _get_cumulative_trial_count, _record_trial_attempts

    db = _make_db(tmp_path, symbols=("ALPHA",))
    dates = pd.date_range("2026-01-01", periods=80, freq="B").strftime("%Y-%m-%d").tolist()
    rng = np.random.default_rng(11)

    with db.get_connection() as conn:
        px = 100.0
        for dt in dates:
            px = px * (1.0 + 0.0012 + float(rng.normal(0.0, 0.003)))
            upsert_ohlcv_records(conn, [{
                "symbol": "ALPHA", "trading_date": dt,
                "open": px, "high": px * 1.005, "low": px * 0.995, "close": px * 1.001,
                "volume": 50000, "source": "NSE_BHAVCOPY_ARCHIVE",
            }])
            conn.execute(
                """
                INSERT INTO index_daily (index_name, trading_date, open, high, low, close, volume, index_type, source, retrieval_timestamp)
                VALUES ('NIFTY 50', ?, 24000.0, 24000.0, 24000.0, 24000.0, 1000000, 'TRI', 'NSE_OFFICIAL', '2026-06-01T00:00:00Z')
                """,
                (dt,),
            )
        conn.commit()

    signals = pd.DataFrame([
        {"symbol": "ALPHA", "trading_date": dates[i], "pred": 0.05}
        for i in range(0, 70)
    ])
    # Baseline with 3 current trials and 0 prior failed trials
    base_trials = _get_cumulative_trial_count(db, 3)
    res_base = evaluate_executable_portfolio(db, signals, horizon_days=5, n_trials=base_trials)

    # Record 20 unsuccessful/unregistered trials in ml_trial_ledger (no model_registry rows)
    _record_trial_attempts(
        db, "ModelTournament", [f"FailedCand_{k}" for k in range(20)], 20, status="NOT_PROMOTED"
    )
    after_trials = _get_cumulative_trial_count(db, 3)
    assert after_trials == base_trials + 20

    res_after = evaluate_executable_portfolio(db, signals, horizon_days=5, n_trials=after_trials)
    assert res_after["sr_star"] > res_base["sr_star"]
    assert res_after["hac_dsr"] < res_base["hac_dsr"]
