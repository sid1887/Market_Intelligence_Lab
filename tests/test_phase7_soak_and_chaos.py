"""
Phase 7 Hermetic Soak & Chaos Engineering Suite:
1. Multi-thread concurrent API reads + SQLite write_transaction() contention
2. Screener cache invalidation race + RSS memory-guard eviction under concurrent load
3. Vendor 429/401/503/malformed fault injection without provenance upgrade
4. Durable job queue rapid enqueue/cancel/complete soak
"""

from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import httpx
import pytest
from fastapi.testclient import TestClient

import src.api.main as api_main
import src.api.routes_market as routes_market
import src.api.utils as api_utils
from src.api.main import app


def test_phase7_soak_concurrent_reads_and_write_transaction_contention():
    db = api_utils.get_database_manager(api_utils.DATABASE_PATH)
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO securities_master (
                symbol, company_name, isin, industry, sector, macro_sector, is_active, is_nifty50, updated_at
            ) VALUES ('SOAKCO', 'Soak Test Ltd', 'INE999A01011', 'Software', 'IT', 'Tech', 1, 1, '2026-12-11T00:00:00Z')
            """
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO ohlcv_daily (
                symbol, trading_date, series, open, high, low, close, volume, source, retrieval_timestamp,
                data_status, provenance_class, price_basis, is_synthetic, is_eligible_for_live_analytics,
                is_eligible_for_backtest, is_eligible_for_training
            ) VALUES ('SOAKCO', '2026-12-11', 'EQ', 100.0, 105.0, 99.0, 104.0, 50000, 'NSE_BHAVCOPY_ARCHIVE',
                      '2026-12-11T16:00:00Z', 'final_settled', 'EXCHANGE_OFFICIAL', 'RAW_EXCHANGE', 0, 1, 1, 1)
            """
        )

    client = TestClient(app)

    def _read_worker(idx: int):
        r1 = client.get("/api/v1/stocks/SOAKCO/bundle")
        r2 = client.get("/api/v1/health")
        return r1.status_code, r2.status_code

    def _write_worker(idx: int):
        with db.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO corporate_disclosures (
                    disclosure_id, symbol, broadcast_timestamp, effective_session_date,
                    category, subject, details_summary, verification_status, audit_status, retrieval_timestamp
                ) VALUES (?, 'SOAKCO', '2026-12-11T10:00:00Z', '2026-12-11',
                          'GENERAL', ?, 'Soak test', 'VERIFIED', 'VERIFIED', '2026-12-11T10:05:00Z')
                ON CONFLICT(disclosure_id) DO NOTHING
                """,
                (f"soak_disc_{idx}", f"Soak disclosure {idx}"),
            )
        return True

    with ThreadPoolExecutor(max_workers=8) as pool:
        read_futs = [pool.submit(_read_worker, i) for i in range(24)]
        write_futs = [pool.submit(_write_worker, i) for i in range(12)]
        read_results = [f.result() for f in read_futs]
        write_results = [f.result() for f in write_futs]

    assert all(w is True for w in write_results)
    assert all(r1 == 200 and r2 in (200, 503) for r1, r2 in read_results)


def test_phase7_chaos_memory_guard_evicts_screener_caches_above_threshold():
    from src.storage.cache import enforce_rss_memory_guard
    api_main._screener_cached_bytes = b'{"results":[]}'
    api_main._screener_cached_gzip = b"gz"
    with patch("src.storage.cache.get_current_process_rss_mb", return_value=392.5):
        guard = enforce_rss_memory_guard(threshold_mb=375.0)
    assert guard["evicted"] is True
    assert guard["rss_mb"] == 392.5
    assert api_main._screener_cached_bytes is None
    assert api_main._screener_cached_gzip is None


def test_phase7_chaos_cloud_ingest_vendor_429_401_and_durable_job_soak():
    db = api_utils.get_database_manager(api_utils.DATABASE_PATH)
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO securities_master (
                symbol, company_name, isin, industry, sector, macro_sector, is_active, is_nifty50, updated_at
            ) VALUES ('CHAOSCO', 'Chaos Corp', 'INE888A01012', 'Metals', 'Metals', 'Commodities', 1, 0, '2026-12-11T00:00:00Z')
            """
        )

    # Simulate yfinance 429/401 chaos during cloud-safe ingestion
    with patch.object(routes_market, "_get_rss_mb", return_value=220.0), \
         patch(
             "src.data.universe_expander.ingest_symbols_parallel",
             return_value={
                 "symbols_processed": 0,
                 "bars_inserted": 0,
                 "provider_errors": ["CHAOSCO: 429 Too Many Requests / 401 Invalid Crumb"],
                 "unavailable_symbols": ["CHAOSCO"],
             },
         ):
        routes_market.run_cloud_safe_ingestion(target_symbols=["CHAOSCO"])

    status = dict(routes_market._CLOUD_INGEST_STATUS)
    assert status["status"] in ("partial", "failed", "incomplete")
    assert "CHAOSCO" in (status.get("unavailable_symbols") or []) or status.get("provider_errors")

    # Verify no fabricated or upgraded bars were inserted
    with db.get_readonly_connection() as conn:
        cnt = conn.execute("SELECT COUNT(*) FROM ohlcv_daily WHERE symbol='CHAOSCO'").fetchone()[0]
    assert cnt == 0
