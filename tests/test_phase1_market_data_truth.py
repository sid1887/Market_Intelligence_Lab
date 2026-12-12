"""
Phase 1 Market Data Truth & Provenance Regression Suite.
Tests price_policy, explicit auto_adjust=False, ON CONFLICT metadata sync,
quarantine precedence, downstream reader filtering, and read-only reconciliation
on isolated temporary databases.
"""
from __future__ import annotations

import ast
import sqlite3
from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from scripts.reconcile_market_data import reconcile_database
from src.data.price_policy import classify_ohlcv_record, is_valid_ohlcv, upsert_ohlcv_records, upsert_ohlcv_records_with_stats
from src.pipeline.universe_ingestion import UniverseIngestionManager
from src.quant.backtest_engine import BacktestEngine
from src.quant.portfolio_backtester import PortfolioBacktester
from src.storage.database import DatabaseManager


def _create_temp_db(tmp_path: Path) -> DatabaseManager:
    db_path = tmp_path / "phase1_test.db"
    db = DatabaseManager(str(db_path))
    db.init_schema()
    with db.get_connection() as conn:
        for idx, sym in enumerate(("INFY", "TCS", "MRF")):
            conn.execute(
                """
                INSERT OR IGNORE INTO securities_master (
                    symbol, company_name, isin, industry, sector, macro_sector, is_active, updated_at
                ) VALUES (?, ?, ?, 'Tech', 'IT', 'Tech', 1, '2026-01-01T00:00:00Z')
                """,
                (sym, f"{sym} Ltd", f"INE_P1_{idx:03d}"),
            )
        conn.commit()
    return db


def test_price_policy_classification_matrix():
    official = classify_ohlcv_record(
        "NSE_BHAVCOPY_ARCHIVE",
        auto_adjust=False,
        open_p=100.0,
        high_p=105.0,
        low_p=99.0,
        close_p=104.0,
        volume=10000,
    )
    assert official["provenance_class"] == "EXCHANGE_OFFICIAL"
    assert official["price_basis"] == "RAW_EXCHANGE"
    assert official["data_status"] == "final_settled"
    assert (
        official["is_eligible_for_live_analytics"],
        official["is_eligible_for_backtest"],
        official["is_eligible_for_training"],
    ) == (1, 1, 1)

    vendor_raw = classify_ohlcv_record(
        "yfinance",
        auto_adjust=False,
        open_p=100.0,
        high_p=105.0,
        low_p=99.0,
        close_p=104.0,
        volume=10000,
    )
    assert vendor_raw["provenance_class"] == "VENDOR_OBSERVED"
    assert vendor_raw["price_basis"] == "RAW_EXCHANGE"
    assert vendor_raw["data_status"] == "provisional_vendor"
    assert (
        vendor_raw["is_eligible_for_live_analytics"],
        vendor_raw["is_eligible_for_backtest"],
        vendor_raw["is_eligible_for_training"],
    ) == (1, 0, 0)

    vendor_adj = classify_ohlcv_record("yfinance", auto_adjust=True, open_p=100.0, high_p=105.0, low_p=99.0, close_p=104.0, volume=10000)
    assert vendor_adj["provenance_class"] == "VENDOR_ADJUSTED"
    assert vendor_adj["price_basis"] == "VENDOR_ADJUSTED"
    assert (
        vendor_adj["is_eligible_for_live_analytics"],
        vendor_adj["is_eligible_for_backtest"],
        vendor_adj["is_eligible_for_training"],
    ) == (0, 0, 0)

    corrupt = classify_ohlcv_record("NSE_BHAVCOPY_ARCHIVE", open_p=100.0, high_p=95.0, low_p=99.0, close_p=104.0, volume=10000)
    assert corrupt["data_status"] == "QUARANTINED"
    assert corrupt["is_eligible_for_live_analytics"] == 0
    assert corrupt["is_eligible_for_backtest"] == 0

    synth = classify_ohlcv_record("synthetic_test", is_synthetic=1, open_p=100.0, high_p=105.0, low_p=99.0, close_p=104.0, volume=1000)
    assert synth["provenance_class"] == "SYNTHETIC_TEST"
    assert synth["data_status"] == "QUARANTINED"
    assert synth["is_synthetic"] == 1


def test_upsert_conflict_fixes_stale_flags_and_protects_official(tmp_path: Path):
    db = _create_temp_db(tmp_path)
    with db.get_connection() as conn:
        # 1. Seed a stale synthetic row
        upsert_ohlcv_records(conn, [{
            "symbol": "INFY",
            "trading_date": "2026-11-10",
            "open": 1500.0, "high": 1510.0, "low": 1490.0, "close": 1505.0,
            "volume": 100000, "source": "synthetic_old", "is_synthetic": 1,
        }])
        # 2. Vendor unadjusted bar refreshes it -> clears is_synthetic, sets provisional_vendor (1,0,0)
        upsert_ohlcv_records(conn, [{
            "symbol": "INFY",
            "trading_date": "2026-11-10",
            "open": 1501.0, "high": 1512.0, "low": 1495.0, "close": 1508.0,
            "volume": 200000, "source": "yfinance_backfill", "auto_adjust": False,
        }])
        row = conn.execute(
            "SELECT close, source, provenance_class, data_status, is_synthetic, is_eligible_for_live_analytics, is_eligible_for_backtest, is_eligible_for_training FROM ohlcv_daily WHERE symbol='INFY' AND trading_date='2026-11-10'"
        ).fetchone()
        assert tuple(row) == (1508.0, "yfinance_backfill", "VENDOR_OBSERVED", "provisional_vendor", 0, 1, 0, 0)

        # 3. Official exchange bar upgrades it -> final_settled (1,1,1)
        upsert_ohlcv_records(conn, [{
            "symbol": "INFY",
            "trading_date": "2026-11-10",
            "open": 1502.0, "high": 1515.0, "low": 1496.0, "close": 1510.0,
            "volume": 250000, "source": "NSE_BHAVCOPY_ARCHIVE", "auto_adjust": False,
        }])
        row = conn.execute(
            "SELECT close, source, provenance_class, data_status, is_eligible_for_backtest FROM ohlcv_daily WHERE symbol='INFY' AND trading_date='2026-11-10'"
        ).fetchone()
        assert tuple(row) == (1510.0, "NSE_BHAVCOPY_ARCHIVE", "EXCHANGE_OFFICIAL", "final_settled", 1)

        # 4. Subsequent vendor bar MUST NOT overwrite EXCHANGE_OFFICIAL final_settled
        upsert_ohlcv_records(conn, [{
            "symbol": "INFY",
            "trading_date": "2026-11-10",
            "open": 999.0, "high": 999.0, "low": 999.0, "close": 999.0,
            "volume": 10, "source": "yfinance", "auto_adjust": False,
        }])
        row = conn.execute(
            "SELECT close, source, provenance_class, data_status FROM ohlcv_daily WHERE symbol='INFY' AND trading_date='2026-11-10'"
        ).fetchone()
        assert tuple(row) == (1510.0, "NSE_BHAVCOPY_ARCHIVE", "EXCHANGE_OFFICIAL", "final_settled")


def test_yfinance_equity_writers_explicitly_disable_auto_adjust():
    target_files = [
        Path("src/pipeline/universe_ingestion.py"),
        Path("src/data/full_spectrum_harvester.py"),
        Path("src/data/universe_expander.py"),
        Path("src/tasks/universe_daemon.py"),
        Path("src/data/database_scrubber.py"),
        Path("src/api/routes_market.py"),
    ]
    for path in target_files:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr in ("history", "download"):
                    kw = {k.arg: k.value for k in node.keywords if k.arg}
                    assert "auto_adjust" in kw, f"{path}:{node.lineno} missing explicit auto_adjust"
                    assert isinstance(kw["auto_adjust"], ast.Constant) and kw["auto_adjust"].value is False, (
                        f"{path}:{node.lineno} must pass auto_adjust=False"
                    )


def test_universe_ingestion_fetch_marks_provisional_vendor(tmp_path: Path):
    db = _create_temp_db(tmp_path)
    mgr = UniverseIngestionManager(db_path=db)
    df_mock = pd.DataFrame(
        {"Open": [100.0], "High": [105.0], "Low": [98.0], "Close": [103.0], "Volume": [50000]},
        index=pd.to_datetime(["2026-11-20"]),
    )
    mock_ticker = MagicMock()
    mock_ticker.history.return_value = df_mock

    with patch("src.pipeline.universe_ingestion.yf") as mock_yf:
        mock_yf.Ticker.return_value = mock_ticker
        candles = mgr.fetch_and_persist_symbol("TCS")

    assert len(candles) == 1
    mock_ticker.history.assert_called_once_with(period="5d", auto_adjust=False)
    with db.get_connection() as conn:
        row = conn.execute(
            "SELECT provenance_class, price_basis, data_status, is_eligible_for_live_analytics, is_eligible_for_backtest, is_eligible_for_training FROM ohlcv_daily WHERE symbol='TCS'"
        ).fetchone()
    assert tuple(row) == ("VENDOR_OBSERVED", "RAW_EXCHANGE", "provisional_vendor", 1, 0, 0)


def test_backtest_readers_exclude_vendor_and_adjusted_rows(tmp_path: Path):
    db = _create_temp_db(tmp_path)
    with db.get_connection() as conn:
        upsert_ohlcv_records(conn, [
            {"symbol": "INFY", "trading_date": "2026-11-02", "open": 100.0, "high": 102.0, "low": 99.0, "close": 101.0, "volume": 1000, "source": "NSE_BHAVCOPY_ARCHIVE"},
            {"symbol": "INFY", "trading_date": "2026-11-03", "open": 101.0, "high": 103.0, "low": 100.0, "close": 102.0, "volume": 1000, "source": "yfinance", "auto_adjust": False},
            {"symbol": "INFY", "trading_date": "2026-11-04", "open": 50.0, "high": 52.0, "low": 49.0, "close": 51.0, "volume": 1000, "source": "yfinance", "auto_adjust": True},
        ])
        conn.commit()

    pb = PortfolioBacktester(db)
    assert pb._get_trading_calendar("2026-11-01", "2026-11-30") == ["2026-11-02"]
    be = BacktestEngine(db)
    assert be._get_trading_calendar("2026-11-01", "2026-11-30") == ["2026-11-02"]


def test_reconcile_database_read_only_report(tmp_path: Path):
    db = _create_temp_db(tmp_path)
    with db.get_connection() as conn:
        upsert_ohlcv_records(conn, [
            {"symbol": "RELIANCE", "trading_date": "2026-11-10", "open": 100.0, "high": 105.0, "low": 99.0, "close": 103.0, "volume": 1000, "source": "NSE_BHAVCOPY_ARCHIVE"},
        ])
        # Inject one legacy mislabeled row directly to verify detector
        conn.execute(
            """
            INSERT INTO ohlcv_daily (
                symbol, trading_date, series, open, high, low, close, volume,
                source, retrieval_timestamp, data_status, provenance_class, price_basis,
                is_synthetic, is_eligible_for_live_analytics, is_eligible_for_backtest, is_eligible_for_training
            ) VALUES ('TCS', '2026-11-10', 'EQ', 200.0, 205.0, 198.0, 202.0, 1000,
                      'yfinance_backfill', '2026-11-10T12:00:00Z', 'final_settled', 'YFINANCE_BACKFILL', 'RAW_EXCHANGE',
                      0, 1, 1, 1)
            """
        )
        conn.commit()

    report = reconcile_database(Path(db.db_path))
    assert report["mode"] == "read_only_dry_run"
    assert report["total_rows"] == 2
    assert report["conflicts"]["vendor_labeled_final_settled"] == 1
    assert report["conflicts"]["vendor_eligible_for_backtest_or_training"] == 1


def test_corrupt_vendor_bar_after_official_bar_preserves_official_and_logs_quarantine(tmp_path: Path):
    db = _create_temp_db(tmp_path)
    with db.get_connection() as conn:
        upsert_ohlcv_records(conn, [{
            "symbol": "INFY",
            "trading_date": "2026-11-02",
            "open": 1500.0, "high": 1520.0, "low": 1495.0, "close": 1510.0,
            "volume": 250000, "source": "NSE_BHAVCOPY_ARCHIVE", "auto_adjust": False,
        }])
        # Corrupt vendor bar (high < close) arrives after official bar
        upsert_ohlcv_records(conn, [{
            "symbol": "INFY",
            "trading_date": "2026-11-02",
            "open": 900.0, "high": 910.0, "low": 890.0, "close": 950.0,
            "volume": 100, "source": "yfinance", "auto_adjust": False,
        }])
        conn.commit()

        row = conn.execute(
            "SELECT open, high, low, close, source, provenance_class, data_status, is_eligible_for_backtest FROM ohlcv_daily WHERE symbol='INFY' AND trading_date='2026-11-02'"
        ).fetchone()
        assert tuple(row) == (1500.0, 1520.0, 1495.0, 1510.0, "NSE_BHAVCOPY_ARCHIVE", "EXCHANGE_OFFICIAL", "final_settled", 1)

        q_rows = conn.execute(
            "SELECT symbol, trading_date, source, reason, close FROM quarantined_ohlcv_observations WHERE symbol='INFY'"
        ).fetchall()
        assert len(q_rows) == 1
        assert tuple(q_rows[0]) == ("INFY", "2026-11-02", "yfinance", "QUARANTINED_BAR_BLOCKED_OVER_EXCHANGE_OFFICIAL", 950.0)


def test_contaminated_legacy_vendor_rows_excluded_by_backtest_and_ml_readers(tmp_path: Path):
    from src.ml.features.builder import PITFeatureExtractor
    from src.ml.labels.builder import MaturedForwardLabelBuilder

    db = _create_temp_db(tmp_path)
    with db.get_connection() as conn:
        # 1 clean official row on 2026-11-02
        upsert_ohlcv_records(conn, [{
            "symbol": "INFY", "trading_date": "2026-11-02",
            "open": 100.0, "high": 102.0, "low": 99.0, "close": 101.0,
            "volume": 1000, "source": "NSE_BHAVCOPY_ARCHIVE",
        }])
        # Legacy contaminated rows with is_eligible_for_backtest=1, is_eligible_for_training=1
        legacy_rows = [
            ("INFY", "2026-11-03", "EQ", 101.0, 103.0, 100.0, 102.0, 1000, "yfinance_backfill", "2026-11-03T12:00:00Z", "final_settled", "YFINANCE_BACKFILL", "RAW_EXCHANGE", 0, 1, 1, 1),
            ("INFY", "2026-11-04", "EQ", 102.0, 104.0, 101.0, 103.0, 1000, "exchange_eod", "2026-11-04T12:00:00Z", "final_settled", "EXCHANGE_OFFICIAL", "RAW_EXCHANGE", 0, 1, 1, 1),
            ("INFY", "2026-11-05", "EQ", 103.0, 105.0, 102.0, 104.0, 1000, "NSE_BHAVCOPY_ARCHIVE", "2026-11-05T12:00:00Z", "final_settled", "VENDOR_ADJUSTED", "VENDOR_ADJUSTED", 0, 1, 1, 1),
        ]
        conn.executemany(
            """
            INSERT INTO ohlcv_daily (
                symbol, trading_date, series, open, high, low, close, volume,
                source, retrieval_timestamp, data_status, provenance_class, price_basis,
                is_synthetic, is_eligible_for_live_analytics, is_eligible_for_backtest, is_eligible_for_training
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            legacy_rows,
        )
        for dt in ("2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05"):
            conn.execute(
                "INSERT INTO quant_factors_daily (symbol, trading_date, ret_1d, is_orphaned) VALUES ('INFY', ?, 0.01, 0)",
                (dt,),
            )
        conn.commit()

    assert BacktestEngine(db)._get_trading_calendar("2026-11-01", "2026-11-30") == ["2026-11-02"]
    assert PortfolioBacktester(db)._get_trading_calendar("2026-11-01", "2026-11-30") == ["2026-11-02"]
    assert MaturedForwardLabelBuilder(db).get_trading_calendar() == ["2026-11-02"]
    feats = PITFeatureExtractor(db).extract_panel("2026-11-01", "2026-11-30", symbols=["INFY"])
    assert list(feats["trading_date"]) == ["2026-11-02"]


def test_routes_market_vendor_sync_no_fabricated_fields(tmp_path: Path, monkeypatch):
    from src.api import routes_market

    db = _create_temp_db(tmp_path)
    monkeypatch.setattr(routes_market, "DATABASE_PATH", str(db.db_path))

    dates = pd.date_range("2026-11-02", periods=6, freq="B")
    df_mock = pd.DataFrame(
        {
            "Open": [100.0 + i for i in range(6)],
            "High": [102.0 + i for i in range(6)],
            "Low": [99.0 + i for i in range(6)],
            "Close": [101.0 + i for i in range(6)],
            "Volume": [10000] * 6,
        },
        index=dates,
    )
    mock_ticker = MagicMock()
    mock_ticker.history.return_value = df_mock

    with patch("yfinance.Ticker", return_value=mock_ticker):
        candles = routes_market.sync_yfinance_history_for_symbol("TCS")

    assert candles is not None and len(candles) == 6
    with db.get_connection() as conn:
        row = conn.execute(
            "SELECT prev_close, delivery_qty, trades_count, provenance_class, data_status FROM ohlcv_daily WHERE symbol='TCS' LIMIT 1"
        ).fetchone()
    assert tuple(row) == (None, None, None, "VENDOR_OBSERVED", "provisional_vendor")


def test_ml_trainer_factors_daily_and_milz_exclude_contaminated_rows(tmp_path: Path):
    from src.quant.ml_trainer import WalkForwardMLTrainer
    from src.storage.compression_engine import MilzArchiveEngine

    db = _create_temp_db(tmp_path)
    dates = pd.date_range("2026-06-01", periods=150, freq="B").strftime("%Y-%m-%d").tolist()
    bad_dates = set(dates[-5:])  # Last 5 dates contaminated

    with db.get_connection() as conn:
        milz_rows = []
        for idx, dt in enumerate(dates):
            px = 100.0 + idx * 0.5
            is_bad = dt in bad_dates
            if is_bad:
                # Contaminated vendor/adjusted/synthetic rows in ohlcv_daily
                conn.execute(
                    """
                    INSERT INTO ohlcv_daily (
                        symbol, trading_date, series, open, high, low, close, volume,
                        source, retrieval_timestamp, data_status, provenance_class, price_basis,
                        is_synthetic, is_eligible_for_live_analytics, is_eligible_for_backtest, is_eligible_for_training
                    ) VALUES ('INFY', ?, 'EQ', ?, ?, ?, ?, 10000, 'yfinance_backfill', '2026-11-01T00:00:00Z',
                              'final_settled', 'YFINANCE_BACKFILL', 'RAW_EXCHANGE', 0, 1, 1, 1)
                    """,
                    (dt, px, px + 1.0, px - 1.0, px),
                )
            else:
                upsert_ohlcv_records(conn, [{
                    "symbol": "INFY", "trading_date": dt,
                    "open": px, "high": px + 1.0, "low": px - 1.0, "close": px,
                    "volume": 10000, "turnover": px * 10000.0, "delivery_qty": 50.0, "trades_count": 100,
                    "source": "NSE_BHAVCOPY_ARCHIVE",
                }])
            conn.execute(
                """
                INSERT INTO quant_factors_daily (
                    symbol, trading_date, sma_20, sma_50, sma_200, ret_20d, ret_5d, volatility_annualized, rsi_14, is_orphaned
                ) VALUES ('INFY', ?, ?, ?, ?, 0.02, 0.01, 0.20, 55.0, 0)
                """,
                (dt, px, px, px),
            )
            milz_rows.append({
                "symbol": "INFY", "trading_date": dt,
                "open": px, "high": px + 1.0, "low": px - 1.0, "close": px,
                "vwap": px, "volume": 10000, "trades_count": 100, "deliv_pct": 50.0,
            })
        conn.commit()

    # 1. Test quant_factors_daily SQLite branch (no .milz archive)
    trainer_sql = WalkForwardMLTrainer(db=db, summary_path=str(tmp_path / "sum1.json"), archive_path=tmp_path / "missing.milz")
    df_qf = trainer_sql.extract_training_dataset(horizon_days=5, feature_set="alpha_v1_8")
    assert not df_qf.empty
    assert bad_dates.isdisjoint(set(df_qf["trading_date"].astype(str)))

    # 2. Test physical factors_daily table branch (legacy schema compatibility)
    with db.get_connection() as conn:
        conn.execute("DROP VIEW IF EXISTS factors_daily")
        conn.execute(
            """
            CREATE TABLE factors_daily (
                symbol TEXT NOT NULL,
                trading_date TEXT NOT NULL,
                close REAL,
                sma_50 REAL,
                sma_200 REAL,
                ret_20d REAL,
                ret_5d REAL,
                momentum_1y REAL,
                volatility_20d REAL,
                rsi_14 REAL,
                PRIMARY KEY (symbol, trading_date)
            )
            """
        )
        for idx, dt in enumerate(dates):
            px = 100.0 + idx * 0.5
            conn.execute(
                """
                INSERT INTO factors_daily (symbol, trading_date, close, sma_50, sma_200, ret_20d, ret_5d, momentum_1y, volatility_20d, rsi_14)
                VALUES ('INFY', ?, ?, ?, ?, 0.02, 0.01, 0.05, 0.20, 55.0)
                """,
                (dt, px, px, px),
            )
        conn.commit()

    df_fd = trainer_sql.extract_training_dataset(horizon_days=5, feature_set="alpha_v1_8")
    assert not df_fd.empty
    assert bad_dates.isdisjoint(set(df_fd["trading_date"].astype(str)))

    # 3. Test .milz archive branch (with same contaminated dates in ohlcv_daily + archive-only symbol)
    arch_rows = list(milz_rows)
    for idx, dt in enumerate(dates):
        px = 200.0 + idx * 0.5
        arch_rows.append({
            "symbol": "ARCHONLY", "trading_date": dt,
            "open": px, "high": px + 1.0, "low": px - 1.0, "close": px,
            "vwap": px, "volume": 10000, "trades_count": 100, "deliv_pct": 50.0,
        })
    arch_path = tmp_path / "test_clean.milz"
    MilzArchiveEngine(arch_path).write_archive(pd.DataFrame(arch_rows))
    trainer_milz = WalkForwardMLTrainer(db=db, summary_path=str(tmp_path / "sum2.json"), archive_path=arch_path)
    df_milz = trainer_milz.extract_training_dataset(horizon_days=5, feature_set="alpha_v1_8")
    assert not df_milz.empty
    assert bad_dates.isdisjoint(set(df_milz["trading_date"].astype(str)))
    assert "ARCHONLY" not in set(df_milz["symbol"].astype(str))


def test_milz_training_path_fails_closed_on_db_lookup_error(tmp_path: Path):
    from src.quant.ml_trainer import WalkForwardMLTrainer
    from src.storage.compression_engine import MilzArchiveEngine

    db = _create_temp_db(tmp_path)
    dates = pd.date_range("2026-06-01", periods=150, freq="B").strftime("%Y-%m-%d").tolist()
    arch_rows = [
        {
            "symbol": "ARCHONLY", "trading_date": dt,
            "open": 100.0 + i, "high": 102.0 + i, "low": 99.0 + i, "close": 101.0 + i,
            "vwap": 101.0 + i, "volume": 10000, "trades_count": 100, "deliv_pct": 50.0,
        }
        for i, dt in enumerate(dates)
    ]
    arch_path = tmp_path / "fail_closed.milz"
    MilzArchiveEngine(arch_path).write_archive(pd.DataFrame(arch_rows))

    trainer = WalkForwardMLTrainer(db=db, summary_path=str(tmp_path / "sum_fc.json"), archive_path=arch_path)
    orig_get_conn = db.get_connection
    call_count = {"n": 0}

    def _fail_first_conn():
        call_count["n"] += 1
        if call_count["n"] == 1:
            raise sqlite3.OperationalError("simulated DB outage")
        return orig_get_conn()

    with patch.object(db, "get_connection", side_effect=_fail_first_conn):
        df_out = trainer.extract_training_dataset(horizon_days=5, feature_set="alpha_v1_8")
    assert df_out.empty
    assert call_count["n"] == 2  # Skipped .milz after DB lookup failure and fell through to empty SQLite


def test_pack_milz_archive_uses_verified_research_filter(tmp_path: Path):
    from src.data.full_spectrum_harvester import FullSpectrumHarvester

    db = _create_temp_db(tmp_path)
    with db.get_connection() as conn:
        upsert_ohlcv_records(conn, [{
            "symbol": "INFY", "trading_date": "2026-11-02",
            "open": 100.0, "high": 102.0, "low": 99.0, "close": 101.0,
            "volume": 10000, "source": "NSE_BHAVCOPY_ARCHIVE",
        }])
        conn.execute(
            """
            INSERT INTO ohlcv_daily (
                symbol, trading_date, series, open, high, low, close, volume,
                source, retrieval_timestamp, data_status, provenance_class, price_basis,
                is_synthetic, is_eligible_for_live_analytics, is_eligible_for_backtest, is_eligible_for_training
            ) VALUES ('TCS', '2026-11-02', 'EQ', 200.0, 202.0, 199.0, 201.0, 10000,
                      'yfinance_backfill', '2026-11-02T00:00:00Z', 'final_settled', 'YFINANCE_BACKFILL', 'RAW_EXCHANGE',
                      0, 1, 1, 1)
            """
        )
        conn.commit()

    arch_path = tmp_path / "packed.milz"
    harvester = FullSpectrumHarvester(db=db, archive_path=arch_path)
    meta = harvester.pack_milz_archive()
    assert meta.get("total_rows") == 1
    packed_syms = set()
    for chunk in harvester.archive_engine.iter_symbol_chunks(chunk_size=50):
        packed_syms.update(chunk["symbol"].astype(str).tolist())
    assert packed_syms == {"INFY"}


def test_milz_rejects_mismatched_prices_for_verified_key(tmp_path: Path):
    from src.quant.ml_trainer import WalkForwardMLTrainer
    from src.storage.compression_engine import MilzArchiveEngine

    db = _create_temp_db(tmp_path)
    dates = pd.date_range("2026-06-01", periods=150, freq="B").strftime("%Y-%m-%d").tolist()
    mismatched_date = dates[50]
    milz_rows = []

    with db.get_connection() as conn:
        for idx, dt in enumerate(dates):
            px = 100.0 + idx * 0.5
            upsert_ohlcv_records(conn, [{
                "symbol": "INFY", "trading_date": dt,
                "open": px, "high": px + 1.0, "low": px - 1.0, "close": px,
                "volume": 10000, "turnover": px * 10000.0, "delivery_qty": 5000.0, "trades_count": 100,
                "source": "NSE_BHAVCOPY_ARCHIVE",
            }])
            # Tamper/adjust the .milz price for mismatched_date (e.g., 2:1 split-adjusted archive bar)
            arch_px = px * 0.5 if dt == mismatched_date else px
            milz_rows.append({
                "symbol": "INFY", "trading_date": dt,
                "open": arch_px, "high": arch_px + 1.0, "low": arch_px - 1.0, "close": arch_px,
                "vwap": arch_px, "volume": 10000, "trades_count": 100, "deliv_pct": 50.0,
            })
        conn.commit()

    arch_path = tmp_path / "mismatch.milz"
    MilzArchiveEngine(arch_path).write_archive(pd.DataFrame(milz_rows))
    trainer = WalkForwardMLTrainer(db=db, summary_path=str(tmp_path / "sum_mm.json"), archive_path=arch_path)
    df_out = trainer.extract_training_dataset(horizon_days=5, feature_set="alpha_v1_8")
    assert not df_out.empty
    assert mismatched_date not in set(df_out["trading_date"].astype(str))


def test_non_finite_ohlcv_rejected_and_upsert_counters_accurate(tmp_path: Path):
    import math

    assert not is_valid_ohlcv(math.nan, 105.0, 99.0, 103.0, 1000)
    assert not is_valid_ohlcv(100.0, math.inf, 99.0, 103.0, 1000)
    assert not is_valid_ohlcv(100.0, 105.0, 99.0, 103.0, math.nan)

    db = _create_temp_db(tmp_path)
    with db.get_connection() as conn:
        # 1. Insert 1 official bar
        s1 = upsert_ohlcv_records_with_stats(conn, [{
            "symbol": "INFY", "trading_date": "2026-11-02",
            "open": 100.0, "high": 105.0, "low": 99.0, "close": 103.0,
            "volume": 10000, "source": "NSE_BHAVCOPY_ARCHIVE",
        }])
        assert s1 == {"attempted": 1, "inserted_or_updated": 1, "ignored_by_conflict": 0, "quarantined": 0}

        # 2. Vendor bar conflicts with EXCHANGE_OFFICIAL -> ignored_by_conflict == 1, inserted_or_updated == 0
        s2 = upsert_ohlcv_records_with_stats(conn, [{
            "symbol": "INFY", "trading_date": "2026-11-02",
            "open": 101.0, "high": 106.0, "low": 98.0, "close": 104.0,
            "volume": 500, "source": "yfinance", "auto_adjust": False,
        }])
        assert s2 == {"attempted": 1, "inserted_or_updated": 0, "ignored_by_conflict": 1, "quarantined": 0}

        # 3. Non-finite NaN bar -> quarantined == 1, attempted == 0, official bar preserved
        s3 = upsert_ohlcv_records_with_stats(conn, [{
            "symbol": "INFY", "trading_date": "2026-11-02",
            "open": 100.0, "high": 105.0, "low": 99.0, "close": float("nan"),
            "volume": 1000, "source": "yfinance", "auto_adjust": False,
        }])
        assert s3 == {"attempted": 0, "inserted_or_updated": 0, "ignored_by_conflict": 0, "quarantined": 1}
        conn.commit()


def test_milz_rejects_small_price_mismatch_and_volume_vwap_delivery_trades_mismatches(tmp_path: Path):
    from src.quant.ml_trainer import WalkForwardMLTrainer
    from src.storage.compression_engine import MilzArchiveEngine

    db = _create_temp_db(tmp_path)
    dates = pd.date_range("2026-06-01", periods=150, freq="B").strftime("%Y-%m-%d").tolist()
    d_small_px = dates[30]
    d_vol = dates[35]
    d_vwap = dates[40]
    d_deliv = dates[45]
    d_trades = dates[50]

    milz_rows = []
    with db.get_connection() as conn:
        for idx, dt in enumerate(dates):
            # High-priced stock (₹10,000+) so a ₹0.05 difference would pass a 0.1% test but MUST fail float32 ULP tolerance
            px = 10000.0 + idx * 1.0
            vol = 10000
            deliv_qty = 5000.0
            trades = 250
            upsert_ohlcv_records(conn, [{
                "symbol": "MRF", "trading_date": dt,
                "open": px, "high": px + 5.0, "low": px - 5.0, "close": px,
                "volume": vol, "turnover": px * vol, "delivery_qty": deliv_qty, "trades_count": trades,
                "source": "NSE_BHAVCOPY_ARCHIVE",
            }])

            arch_close = px + 0.05 if dt == d_small_px else px
            arch_vol = vol + 1 if dt == d_vol else vol
            arch_vwap = px + 0.5 if dt == d_vwap else px
            arch_deliv = 8000 if dt == d_deliv else 5000  # bps (50% = 5000 bps)
            arch_trades = trades + 1 if dt == d_trades else trades

            milz_rows.append({
                "symbol": "MRF", "trading_date": dt,
                "open": px, "high": px + 5.0, "low": px - 5.0, "close": arch_close,
                "vwap": arch_vwap, "volume": arch_vol, "trades_count": arch_trades, "deliv_pct": arch_deliv,
            })
        conn.commit()

    arch_path = tmp_path / "strict_fields.milz"
    MilzArchiveEngine(arch_path).write_archive(pd.DataFrame(milz_rows))
    trainer = WalkForwardMLTrainer(db=db, summary_path=str(tmp_path / "sum_sf.json"), archive_path=arch_path)
    df_out = trainer.extract_training_dataset(horizon_days=5, feature_set="alpha_v1_8")
    assert not df_out.empty
    out_dates = set(df_out["trading_date"].astype(str))
    for bad_d in (d_small_px, d_vol, d_vwap, d_deliv, d_trades):
        assert bad_d not in out_dates, f"Mismatched field on {bad_d} should have been rejected"


def test_vendor_rows_excluded_from_regime_and_conformal_calibration(tmp_path: Path):
    from src.quant.conformal_cones import calibrate_and_export_conformal_cones
    from src.quant.regime_hmm import build_regime_feature_matrix

    db = _create_temp_db(tmp_path)
    with db.get_connection() as conn:
        # Seed NIFTY 50 index_daily + ONLY vendor rows (yfinance) in ohlcv_daily -> calibration readers must reject them
        dates = pd.date_range("2026-06-01", periods=30, freq="B").strftime("%Y-%m-%d").tolist()
        for idx, dt in enumerate(dates):
            px = 24000.0 + idx * 10.0
            conn.execute(
                """
                INSERT INTO index_daily (index_name, trading_date, open, high, low, close, volume, index_type, source, retrieval_timestamp)
                VALUES ('NIFTY 50', ?, ?, ?, ?, ?, 1000000, 'PRI', 'NSE_OFFICIAL', '2026-06-01T00:00:00Z')
                """,
                (dt, px, px + 20.0, px - 20.0, px),
            )
            upsert_ohlcv_records(conn, [{
                "symbol": "INFY", "trading_date": dt,
                "open": 100.0 + idx, "high": 102.0 + idx, "low": 99.0 + idx, "close": 101.0 + idx,
                "volume": 10000, "source": "yfinance", "auto_adjust": False,
            }])
        conn.commit()

    reg_df = build_regime_feature_matrix(db_path=str(db.db_path), milz_path=str(tmp_path / "missing.milz"))
    # Vendor ohlcv_daily rows rise monotonically (would yield breadth_thrust == 1.0 if read);
    # excluding them forces the NIFTY-only fallback (< 0.99).
    assert (reg_df["breadth_thrust"] < 0.99).all()

    with pytest.raises(RuntimeError, match="No historical OHLCV data|Insufficient"):
        calibrate_and_export_conformal_cones(
            db_path=str(db.db_path),
            milz_path=str(tmp_path / "missing.milz"),
            hmm_state_path=tmp_path / "missing_hmm.json",
            output_path=tmp_path / "cones.json",
        )


def test_scripts_yfinance_and_ohlcv_writers_use_policy():
    script_files = [
        Path("scripts/backfill_entire_universe.py"),
        Path("scripts/reconcile_universe_ohlcv.py"),
        Path("scripts/reconcile_cdsl_nse.py"),
        Path("scripts/cloud_worker.py"),
        Path("scripts/reconcile_synthetic_symbols.py"),
    ]
    for path in script_files:
        src_text = path.read_text(encoding="utf-8")
        assert "INSERT INTO ohlcv_daily" not in src_text, f"{path} still has raw INSERT INTO ohlcv_daily"
        assert "INSERT OR REPLACE INTO ohlcv_daily" not in src_text, f"{path} still has INSERT OR REPLACE INTO ohlcv_daily"
        assert "INSERT OR IGNORE INTO ohlcv_daily" not in src_text, f"{path} still has INSERT OR IGNORE INTO ohlcv_daily"
        tree = ast.parse(src_text)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr in ("history", "download"):
                    kw = {k.arg: k.value for k in node.keywords if k.arg}
                    assert "auto_adjust" in kw, f"{path}:{node.lineno} missing explicit auto_adjust"
                    assert isinstance(kw["auto_adjust"], ast.Constant) and kw["auto_adjust"].value is False


def test_load_verified_milz_panel_fails_closed_for_regime_conformal_and_policy(tmp_path: Path):
    from src.data.price_policy import load_verified_milz_panel
    from src.storage.compression_engine import MilzArchiveEngine

    db = _create_temp_db(tmp_path)
    dates = pd.date_range("2026-06-01", periods=20, freq="B").strftime("%Y-%m-%d").tolist()
    milz_rows = []
    with db.get_connection() as conn:
        for idx, dt in enumerate(dates):
            px = 500.0 + idx
            if idx < 10:
                upsert_ohlcv_records(conn, [{
                    "symbol": "INFY", "trading_date": dt,
                    "open": px, "high": px + 1.0, "low": px - 1.0, "close": px,
                    "volume": 10000, "source": "NSE_BHAVCOPY_ARCHIVE",
                }])
            # First 5 rows match DB; rows 5..9 have mismatched close; rows 10..19 are archive-only
            arch_close = px + 0.25 if 5 <= idx < 10 else px
            milz_rows.append({
                "symbol": "INFY", "trading_date": dt,
                "open": px, "high": px + 1.0, "low": px - 1.0, "close": arch_close,
                "vwap": px, "volume": 10000, "trades_count": 100, "deliv_pct": 5000,
            })
        conn.commit()

    arch_path = tmp_path / "policy_opt.milz"
    MilzArchiveEngine(arch_path).write_archive(pd.DataFrame(milz_rows))

    verified_panel = load_verified_milz_panel(arch_path, db.db_path)
    assert len(verified_panel) == 5
    assert set(verified_panel["trading_date"]) == set(dates[:5])

    # Missing DB -> fail closed (empty DataFrame)
    assert load_verified_milz_panel(arch_path, tmp_path / "missing.db").empty


def test_routes_market_and_recompute_tr_reject_unverified_milz_bars(tmp_path: Path, monkeypatch):
    from scripts.recompute_total_return_factors import sync_historical_dividends_from_milz
    from src.api import routes_market
    from src.storage.compression_engine import MilzArchiveEngine

    db = _create_temp_db(tmp_path)
    with db.get_connection() as conn:
        # 1 verified EXCHANGE_OFFICIAL bar on 2026-06-01; 2026-06-02 is unverified/archive-only
        upsert_ohlcv_records(conn, [{
            "symbol": "INFY", "trading_date": "2026-06-01",
            "open": 500.0, "high": 505.0, "low": 495.0, "close": 502.0,
            "volume": 10000, "source": "NSE_BHAVCOPY_ARCHIVE",
        }])
        conn.execute(
            """
            INSERT INTO corporate_actions (symbol, action_type, ex_date, record_date, adjustment_factor, purpose, source, face_value, retrieval_timestamp)
            VALUES ('INFY', 'DIVIDEND', '2026-06-02', '2026-06-02', NULL, 'DIVIDEND - RS 10 PER SHARE', 'nse_corp', 5.0, '2026-06-01T00:00:00Z')
            """
        )
        conn.commit()

    arch_path = tmp_path / "unverified_display.milz"
    MilzArchiveEngine(arch_path).write_archive(pd.DataFrame([
        # Mismatched price for 2026-06-01 (close 999 vs DB 502)
        {"symbol": "INFY", "trading_date": "2026-06-01", "open": 500.0, "high": 999.0, "low": 495.0, "close": 999.0, "vwap": 500.0, "volume": 10000, "trades_count": 0, "deliv_pct": 0},
        # Archive-only bar for 2026-06-02 (no verified DB row)
        {"symbol": "INFY", "trading_date": "2026-06-02", "open": 500.0, "high": 505.0, "low": 495.0, "close": 500.0, "vwap": 500.0, "volume": 10000, "trades_count": 0, "deliv_pct": 0},
    ]))

    # 1. recompute_total_return_factors must NOT derive dividend adjustments from unverified .milz closes
    synced = sync_historical_dividends_from_milz(db, milz_path=arch_path)
    assert synced == 0

    # 2. routes_market load_verified_milz_panel check used by tearsheet/history must return empty
    from src.data.price_policy import load_verified_milz_panel
    assert load_verified_milz_panel(arch_path, db.db_path, symbol="INFY").empty


def test_pit_listing_bounds_exclude_pre_listing_and_post_delisting(tmp_path: Path):
    from src.data.price_policy import load_verified_milz_panel
    from src.ml.features.builder import PITFeatureExtractor
    from src.ml.labels.builder import MaturedForwardLabelBuilder
    from src.storage.compression_engine import MilzArchiveEngine

    db = _create_temp_db(tmp_path)
    dates = ["2026-06-08", "2026-06-10", "2026-06-12", "2026-06-15", "2026-06-19"]
    milz_rows = []
    with db.get_connection() as conn:
        # DELISTED_SYM listed 2026-06-10..2026-06-15; ACTIVE_SYM listed 2026-06-10..NULL
        conn.execute(
            "INSERT INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, is_active, listing_date, delisting_date, updated_at) VALUES ('DELISTED_SYM', 'Delisted Co', 'INE000000001', 'Tech', 'IT', 'Tech', 0, '2026-06-10', '2026-06-15', '2026-06-01T00:00:00Z')"
        )
        conn.execute(
            "INSERT INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, is_active, listing_date, delisting_date, updated_at) VALUES ('ACTIVE_SYM', 'Active Co', 'INE000000002', 'Tech', 'IT', 'Tech', 1, '2026-06-10', NULL, '2026-06-01T00:00:00Z')"
        )
        for sym in ("DELISTED_SYM", "ACTIVE_SYM"):
            for dt in dates:
                upsert_ohlcv_records(conn, [{
                    "symbol": sym, "trading_date": dt,
                    "open": 100.0, "high": 102.0, "low": 99.0, "close": 101.0,
                    "volume": 10000, "source": "NSE_BHAVCOPY_ARCHIVE",
                }])
                conn.execute(
                    "INSERT INTO quant_factors_daily (symbol, trading_date, ret_1d, is_orphaned) VALUES (?, ?, 0.01, 0)",
                    (sym, dt),
                )
                milz_rows.append({
                    "symbol": sym, "trading_date": dt,
                    "open": 100.0, "high": 102.0, "low": 99.0, "close": 101.0,
                    "volume": 10000,
                })
        conn.commit()

    arch_path = tmp_path / "pit_bounds.milz"
    MilzArchiveEngine(arch_path).write_archive(pd.DataFrame(milz_rows))

    # Pre-listing (2026-06-08) excluded for both; post-delisting (2026-06-19) excluded for DELISTED_SYM, kept for ACTIVE_SYM (NULL delisting_date)
    assert BacktestEngine(db)._get_trading_calendar("2026-06-01", "2026-06-30") == ["2026-06-10", "2026-06-12", "2026-06-15", "2026-06-19"]
    assert PortfolioBacktester(db)._get_trading_calendar("2026-06-01", "2026-06-30") == ["2026-06-10", "2026-06-12", "2026-06-15", "2026-06-19"]
    assert MaturedForwardLabelBuilder(db).get_trading_calendar() == ["2026-06-10", "2026-06-12", "2026-06-15", "2026-06-19"]

    feats_del = PITFeatureExtractor(db).extract_panel("2026-06-01", "2026-06-30", symbols=["DELISTED_SYM"])
    assert list(feats_del["trading_date"]) == ["2026-06-10", "2026-06-12", "2026-06-15"]

    feats_act = PITFeatureExtractor(db).extract_panel("2026-06-01", "2026-06-30", symbols=["ACTIVE_SYM"])
    assert list(feats_act["trading_date"]) == ["2026-06-10", "2026-06-12", "2026-06-15", "2026-06-19"]

    milz_del = load_verified_milz_panel(arch_path, db.db_path, symbol="DELISTED_SYM")
    assert list(milz_del["trading_date"]) == ["2026-06-10", "2026-06-12", "2026-06-15"]


def test_milz_v11_preserves_missing_vs_genuine_zero_and_no_hlc3_proxy(tmp_path: Path):
    from src.storage.compression_engine import MilzArchiveEngine

    df_in = pd.DataFrame([
        {
            "symbol": "INFY", "trading_date": "2026-06-10",
            "open": 100.0, "high": 105.0, "low": 98.0, "close": 102.0,
            "volume": 10000, "turnover": None, "delivery_qty": None, "trades_count": None,
        },
        {
            "symbol": "INFY", "trading_date": "2026-06-11",
            "open": 102.0, "high": 106.0, "low": 100.0, "close": 104.0,
            "volume": 10000, "turnover": 1035000.0, "delivery_qty": 0.0, "trades_count": 0,
        },
    ])
    arch_path = tmp_path / "v11_missing.milz"
    eng = MilzArchiveEngine(arch_path)
    eng.write_archive(df_in)
    assert eng.read_header()["version"] == "1.1"

    out = eng.load_symbol_history("INFY")
    assert len(out) == 2
    # Row 0: missing fields must stay NaN (not 0 or HLC3 proxy)
    assert pd.isna(out.iloc[0]["vwap"])
    assert pd.isna(out.iloc[0]["trades_count"])
    assert pd.isna(out.iloc[0]["deliv_pct"])
    # Row 1: genuine zero trades_count & delivery_qty and observed VWAP must be preserved
    assert abs(float(out.iloc[1]["vwap"]) - 103.5) < 0.01
    assert float(out.iloc[1]["trades_count"]) == 0.0
    assert float(out.iloc[1]["deliv_pct"]) == 0.0


def test_missing_securities_master_row_fails_closed(tmp_path: Path):
    from src.data.price_policy import load_verified_milz_panel
    from src.ml.features.builder import PITFeatureExtractor
    from src.ml.labels.builder import MaturedForwardLabelBuilder
    from src.storage.compression_engine import MilzArchiveEngine

    db = _create_temp_db(tmp_path)
    with db.get_connection() as conn:
        # UNREGISTERED_SYM has valid EXCHANGE_OFFICIAL bar in ohlcv_daily, but NO row in securities_master
        upsert_ohlcv_records(conn, [{
            "symbol": "UNREGISTERED_SYM", "trading_date": "2026-06-10",
            "open": 100.0, "high": 102.0, "low": 99.0, "close": 101.0,
            "volume": 10000, "source": "NSE_BHAVCOPY_ARCHIVE",
        }])
        conn.execute(
            "INSERT INTO quant_factors_daily (symbol, trading_date, ret_1d, is_orphaned) VALUES ('UNREGISTERED_SYM', '2026-06-10', 0.01, 0)"
        )
        conn.commit()

    arch_path = tmp_path / "unreg.milz"
    MilzArchiveEngine(arch_path).write_archive(pd.DataFrame([{
        "symbol": "UNREGISTERED_SYM", "trading_date": "2026-06-10",
        "open": 100.0, "high": 102.0, "low": 99.0, "close": 101.0, "volume": 10000,
    }]))

    assert BacktestEngine(db)._get_trading_calendar("2026-06-01", "2026-06-30") == []
    assert PortfolioBacktester(db)._get_trading_calendar("2026-06-01", "2026-06-30") == []
    assert MaturedForwardLabelBuilder(db).get_trading_calendar() == []
    assert PITFeatureExtractor(db).extract_panel("2026-06-01", "2026-06-30", symbols=["UNREGISTERED_SYM"]).empty
    assert load_verified_milz_panel(arch_path, db.db_path, symbol="UNREGISTERED_SYM").empty


def test_legacy_milz_v10_excludes_ambiguous_zero_and_hlc3_proxy(tmp_path: Path):
    import datetime as dt_mod
    import json
    import struct
    import zlib
    import numpy as np
    from src.storage.compression_engine import BASE_DATE_ORDINAL, COLUMNS, MAGIC, MilzArchiveEngine

    # Construct an authentic legacy v1.0 32-byte/row block (no presence flags, encoded 0s + HLC3 VWAP)
    day_delta = np.array([dt_mod.date(2026, 6, 10).toordinal() - BASE_DATE_ORDINAL], dtype=np.uint16)
    o = np.array([100.0], dtype=np.float32)
    h = np.array([105.0], dtype=np.float32)
    l = np.array([98.0], dtype=np.float32)
    c = np.array([102.0], dtype=np.float32)
    hlc3 = ((h + l + c) / 3.0).astype(np.float32)
    vol = np.array([10000], dtype=np.uint32)
    trades_zero = np.array([0], dtype=np.uint32)
    deliv_zero = np.array([0], dtype=np.uint16)

    raw_v10 = day_delta.tobytes() + o.tobytes() + h.tobytes() + l.tobytes() + c.tobytes() + hlc3.tobytes() + vol.tobytes() + trades_zero.tobytes() + deliv_zero.tobytes()
    comp = zlib.compress(raw_v10)
    header = {
        "version": "1.0",
        "base_date": "2010-01-01",
        "symbol_to_id": {"INFY": 0},
        "id_to_symbol": {"0": "INFY"},
        "columns": COLUMNS,
        "total_rows": 1,
        "symbol_index": {"INFY": {"offset": 0, "length": len(comp), "count": 1, "start_day": int(day_delta[0]), "end_day": int(day_delta[0])}},
    }
    h_bytes = json.dumps(header).encode("utf-8")
    v10_path = tmp_path / "legacy_v10.milz"
    v10_path.write_bytes(MAGIC + struct.pack("<I", len(h_bytes)) + h_bytes + comp)

    out = MilzArchiveEngine(v10_path).load_symbol_history("INFY")
    assert len(out) == 1
    assert float(out.iloc[0]["close"]) == 102.0
    # v1.0 must NOT silently treat encoded zeros or HLC3 proxy as observed values
    assert pd.isna(out.iloc[0]["vwap"])
    assert pd.isna(out.iloc[0]["trades_count"])
    assert pd.isna(out.iloc[0]["deliv_pct"])
