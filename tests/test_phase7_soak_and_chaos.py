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


def test_phase7_chaos_screener_cache_invalidation_race_and_rss_eviction():
    from src.storage.cache import enforce_rss_memory_guard

    client = TestClient(app)

    def _screener_reader(_idx: int):
        resp = client.get("/api/v1/screener")
        return resp.status_code

    def _cache_invalidator(_idx: int):
        api_main.clear_screener_caches()
        return True

    with ThreadPoolExecutor(max_workers=8) as pool:
        read_futs = [pool.submit(_screener_reader, i) for i in range(16)]
        inv_futs = [pool.submit(_cache_invalidator, i) for i in range(16)]
        read_codes = [f.result() for f in read_futs]
        inv_results = [f.result() for f in inv_futs]

    assert all(c == 200 for c in read_codes)
    assert all(r is True for r in inv_results)

    # Now populate caches and trigger RSS memory-guard eviction above threshold
    api_main._screener_cached_bytes = b'{"results":[]}'
    api_main._screener_cached_gzip = b"gz"
    with patch("src.storage.cache.get_current_process_rss_mb", return_value=392.5):
        guard = enforce_rss_memory_guard(threshold_mb=375.0)
    assert guard["evicted"] is True
    assert guard["rss_mb"] == 392.5
    assert api_main._screener_cached_bytes is None
    assert api_main._screener_cached_gzip is None


@pytest.mark.parametrize("status_code", [429, 401, 503])
def test_phase7_chaos_distinct_http_429_401_503_faults(status_code: int, tmp_path):
    from src.data.shareholding_harvester import NSEShareholdingHarvester
    from src.storage.database import DatabaseManager

    db = DatabaseManager(str(tmp_path / f"chaos_{status_code}.db"))
    harvester = NSEShareholdingHarvester(db=db)
    attempts = {"count": 0}

    def _fault_handler(request: httpx.Request) -> httpx.Response:
        attempts["count"] += 1
        return httpx.Response(status_code, text=f"HTTP {status_code} fault")

    client = httpx.Client(transport=httpx.MockTransport(_fault_handler))
    with patch("src.data.shareholding_harvester.is_network_allowed", return_value=True), \
         patch("src.data.shareholding_harvester.time.sleep", return_value=None):
        with pytest.raises(RuntimeError, match=f"NSE Shareholding HTTP {status_code}"):
            harvester.fetch_symbol_shareholding("CHAOSCO", client=client, max_retries=2)

    assert attempts["count"] == 2
    with db.get_readonly_connection() as conn:
        cnt = conn.execute("SELECT COUNT(*) FROM shareholding_patterns WHERE symbol='CHAOSCO'").fetchone()[0]
    assert cnt == 0


def test_phase7_chaos_malformed_payload_and_cloud_ingest_fault(tmp_path):
    from src.data.shareholding_harvester import NSEShareholdingHarvester
    from src.storage.database import DatabaseManager

    # 1. Malformed JSON fault in NSE Shareholding Harvester
    sh_db = DatabaseManager(str(tmp_path / "chaos_malformed.db"))
    harvester = NSEShareholdingHarvester(db=sh_db)
    bad_client = httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200, text="<html>not-json</html>")))
    with patch("src.data.shareholding_harvester.is_network_allowed", return_value=True):
        with pytest.raises(RuntimeError, match="Malformed NSE Shareholding JSON"):
            harvester.fetch_symbol_shareholding("CHAOSCO", client=bad_client, max_retries=1)

    # 2. Vendor 429/401 chaos during cloud-safe ingestion without fabricated bars
    db = api_utils.get_database_manager(api_utils.DATABASE_PATH)
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT OR IGNORE INTO securities_master (
                symbol, company_name, isin, industry, sector, macro_sector, is_active, is_nifty50, updated_at
            ) VALUES ('CHAOSCO', 'Chaos Corp', 'INE888A01012', 'Metals', 'Metals', 'Commodities', 1, 0, '2026-12-11T00:00:00Z')
            """
        )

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

    with db.get_readonly_connection() as conn:
        cnt = conn.execute("SELECT COUNT(*) FROM ohlcv_daily WHERE symbol='CHAOSCO'").fetchone()[0]
    assert cnt == 0


def test_phase7_soak_durable_job_queue_lifecycle(tmp_path):
    """Exercises DurableJobWorker concurrent claim mutual exclusion, progress events, cancel, and lease reaping."""
    from datetime import datetime, timedelta, timezone
    from src.storage.database import DatabaseManager
    from src.workers.runner import DurableJobWorker

    db = DatabaseManager(str(tmp_path / "jobs_soak.db"))
    now_iso = datetime.now(timezone.utc).isoformat()
    total_jobs = 16

    with db.write_transaction() as conn:
        for i in range(total_jobs):
            conn.execute(
                """
                INSERT INTO job_runs (
                    job_id, job_type, idempotency_key, status, priority, payload_json, attempt_count, max_retries, created_at
                ) VALUES (?, 'SHAREHOLDING_HARVEST', ?, 'QUEUED', ?, '{"symbols":["RELIANCE"]}', 0, 2, ?)
                """,
                (f"soak_job_{i:02d}", f"idem_soak_{i:02d}", i % 3, now_iso),
            )

    workers = [DurableJobWorker(db, worker_id=f"soak-worker-{w}") for w in range(4)]

    def _claim_and_process(worker: DurableJobWorker):
        claimed_ids = []
        while True:
            job = worker._claim_next_job()
            if not job:
                break
            jid = job["job_id"]
            claimed_ids.append(jid)
            worker.emit_progress(jid, "SOAK_STEP", 1, 2, {"worker": worker.worker_id})
            if jid.endswith("00"):
                # Cancel job 00 explicitly
                with db.write_transaction() as conn:
                    conn.execute(
                        "UPDATE job_runs SET status='CANCELLED', completed_at=? WHERE job_id=?",
                        (datetime.now(timezone.utc).isoformat(), jid),
                    )
            elif jid.endswith("01"):
                # Force expired lease on job 01 so _reap_expired_leases reschedules it
                expired = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat()
                with db.write_transaction() as conn:
                    conn.execute(
                        "UPDATE job_runs SET lease_expires_at=? WHERE job_id=?",
                        (expired, jid),
                    )
            else:
                with db.write_transaction() as conn:
                    conn.execute(
                        "UPDATE job_runs SET status='COMPLETED', completed_at=? WHERE job_id=?",
                        (datetime.now(timezone.utc).isoformat(), jid),
                    )
        return claimed_ids

    with ThreadPoolExecutor(max_workers=4) as pool:
        per_worker_claims = [f.result() for f in [pool.submit(_claim_and_process, w) for w in workers]]

    all_claims = [jid for sub in per_worker_claims for jid in sub]
    # Strict mutual exclusion: every job claimed exactly once across competing workers
    assert len(all_claims) == total_jobs
    assert len(set(all_claims)) == total_jobs

    # Reap expired lease on soak_job_01 -> transitions back to QUEUED with LEASE_TIMEOUT_RETRY
    workers[0]._reap_expired_leases()
    with db.get_readonly_connection() as conn:
        rows = {r["job_id"]: dict(r) for r in conn.execute("SELECT * FROM job_runs").fetchall()}
        events_cnt = conn.execute("SELECT COUNT(*) FROM job_events").fetchone()[0]

    assert rows["soak_job_00"]["status"] == "CANCELLED"
    assert rows["soak_job_01"]["status"] == "QUEUED"
    assert rows["soak_job_01"]["error_code"] == "LEASE_TIMEOUT_RETRY"
    for i in range(2, total_jobs):
        assert rows[f"soak_job_{i:02d}"]["status"] == "COMPLETED"
    assert events_cnt >= total_jobs
