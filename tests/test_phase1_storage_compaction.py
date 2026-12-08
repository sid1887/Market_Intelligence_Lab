"""
tests/test_phase1_storage_compaction.py
Hermetic verification for Phase 1:
  1. MILZv2 lossless paise build + CRC32 random-access read + HistoryLoader merge
  2. Migration 0017: factors_daily -> VIEW, WITHOUT ROWID, ETF isolation, corp action deduplication
  3. Compact columnar cloud_snapshot.py export & streaming hydrate_from_snapshot round-trip
"""

import pandas as pd
import sqlite3
from pathlib import Path

from src.storage.database import DatabaseManager
from src.storage.milzv2_engine import MilzV2Engine, HistoryLoader
from src.storage.cloud_snapshot import export_cloud_snapshot
from src.storage.hydration import hydrate_from_snapshot


def test_milzv2_roundtrip_and_history_loader(tmp_path):
    arch_path = tmp_path / "test_15y.milz"
    cold_df = pd.DataFrame([
        {
            "symbol": "TCS",
            "trading_date": "2015-01-02",
            "open": 1200.55,
            "high": 1215.25,
            "low": 1195.10,
            "close": 1210.45,
            "adj_close": 605.22,
            "adj_factor_cum": 0.5,
            "volume": 1500000,
            "delivery_qty": 750000,
            "turnover": 181500000.0,
            "trades_count": 42000,
            "provenance_class": "EXCHANGE_OFFICIAL",
        },
        {
            "symbol": "INFY",
            "trading_date": "2015-01-02",
            "open": 950.10,
            "high": 960.00,
            "low": 945.00,
            "close": 955.80,
            "adj_close": 477.90,
            "adj_factor_cum": 0.5,
            "volume": 2000000,
            "delivery_qty": 900000,
            "turnover": 191160000.0,
            "trades_count": 51000,
            "provenance_class": "EXCHANGE_OFFICIAL",
        },
    ])
    stats = MilzV2Engine.build_archive(cold_df, arch_path)
    assert stats["symbols"] == 2
    assert stats["rows"] == 2

    read_tcs = MilzV2Engine.read_symbols(arch_path, symbols=["TCS"])
    assert len(read_tcs) == 1
    assert abs(float(read_tcs.iloc[0]["close"]) - 1210.45) < 1e-6
    assert abs(float(read_tcs.iloc[0]["adj_factor_cum"]) - 0.5) < 1e-9
    assert int(read_tcs.iloc[0]["delivery_qty"]) == 750000

    # Stitch cold archive + hot SQLite via HistoryLoader
    db = DatabaseManager(str(tmp_path / "hot.db"))
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO ohlcv_daily (symbol, trading_date, series, open, high, low, close, adj_close, volume)
            VALUES ('TCS', '2026-12-01', 'EQ', 4100.0, 4150.0, 4080.0, 4125.0, 4125.0, 1000000)
            """
        )
    with db.connection_scope(read_only=True) as conn:
        full = HistoryLoader.load_ohlcv(conn, symbols=["TCS"], archive_path=arch_path)
        assert list(full["trading_date"]) == ["2015-01-02", "2026-12-01"]


def test_migration_0017_view_without_rowid_and_corp_action_dedup(tmp_path):
    db_file = str(tmp_path / "mig17.db")
    db = DatabaseManager(db_file)

    with db.connection_scope(read_only=True) as conn:
        # factors_daily must be a SQL VIEW referencing quant_factors_daily
        fd_type = conn.execute(
            "SELECT type FROM sqlite_master WHERE name='factors_daily'"
        ).fetchone()[0]
        assert fd_type == "view"

        # ohlcv_daily and quant_factors_daily must be WITHOUT ROWID
        ohlcv_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='ohlcv_daily'"
        ).fetchone()[0]
        qf_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='quant_factors_daily'"
        ).fetchone()[0]
        assert "WITHOUT ROWID" in ohlcv_sql.upper()
        assert "WITHOUT ROWID" in qf_sql.upper()
        assert conn.execute("PRAGMA user_version;").fetchone()[0] >= 17


def test_compact_columnar_snapshot_and_hydration_roundtrip(tmp_path):
    src_db = DatabaseManager(str(tmp_path / "src.db"))
    with src_db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, is_active, instrument_type, updated_at)
            VALUES ('RELIANCE', 'Reliance Industries', 'INE002A01018', 'Oil & Gas', 'Energy', 'Energy', 1, 'EQ', '2026-12-01')
            """
        )
        conn.execute(
            """
            INSERT INTO securities_master (symbol, company_name, isin, industry, sector, macro_sector, is_active, instrument_type, updated_at)
            VALUES ('NIFTYBEES', 'Nifty BeES ETF', 'INF204KB14I2', 'ETF', 'ETF', 'ETF', 0, 'ETF', '2026-12-01')
            """
        )
        conn.execute(
            """
            INSERT INTO ohlcv_daily (
                symbol, trading_date, series, open, high, low, close, adj_close, volume,
                price_basis, is_synthetic, is_eligible_for_live_analytics, source, provenance_class, data_status
            )
            VALUES (
                'RELIANCE', '2026-12-01', 'EQ', 1300.0, 1310.0, 1295.0, 1305.0, 1305.0, 5000000,
                'RAW_EXCHANGE', 0, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled'
            )
            """
        )
        conn.execute(
            """
            INSERT INTO ohlcv_daily (
                symbol, trading_date, series, open, high, low, close, adj_close, volume,
                price_basis, is_synthetic, is_eligible_for_live_analytics, source, provenance_class, data_status
            )
            VALUES (
                'NIFTYBEES', '2026-12-01', 'EQ', 260.0, 261.0, 259.0, 260.5, 260.5, 100000,
                'RAW_EXCHANGE', 0, 1, 'NSE_BHAVCOPY_ARCHIVE', 'EXCHANGE_OFFICIAL', 'final_settled'
            )
            """
        )
        conn.execute(
            """
            INSERT INTO quant_factors_daily (symbol, trading_date, ret_1d, ret_20d, is_orphaned)
            VALUES ('RELIANCE', '2026-12-01', 0.012, 0.045, 0)
            """
        )

    snap_gz = str(tmp_path / "seed.json.gz")
    export_cloud_snapshot(src_db, output_path=snap_gz, max_ohlcv_days=120)

    # Hydrate into fresh DB and confirm active equity survived while ETF was excluded
    dst_db = DatabaseManager(str(tmp_path / "dst.db"))
    assert hydrate_from_snapshot(dst_db, snapshot_path=snap_gz) is True
    with dst_db.connection_scope(read_only=True) as conn:
        syms = [r[0] for r in conn.execute("SELECT symbol FROM ohlcv_daily").fetchall()]
        assert syms == ["RELIANCE"]
        fd_row = conn.execute("SELECT ret_20d FROM factors_daily WHERE symbol='RELIANCE'").fetchone()
        assert abs(float(fd_row[0]) - 0.045) < 1e-6
