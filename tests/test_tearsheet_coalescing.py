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


def test_c07_tearsheet_coalescing_query_budget_and_nonblocking_bundle(tmp_path):
    """C-07 regression: consolidated factor coalescing + non-blocking yfinance background schedule on sparse bundle."""
    import sqlite3
    from unittest.mock import patch
    from fastapi.testclient import TestClient
    import src.api.routes_market as routes_market
    import src.api.utils as api_utils
    from src.api.main import app
    from src.storage.database import DatabaseManager

    db_path = str(tmp_path / "c07_test.db")
    db = DatabaseManager(db_path)
    with db.write_transaction() as conn:
        conn.execute(
            """
            INSERT INTO securities_master (
                symbol, company_name, isin, industry, sector, macro_sector, is_active, is_nifty50, updated_at
            ) VALUES ('C07CO', 'C07 Test Ltd', 'INE070A01010', 'Software', 'IT', 'Tech', 1, 0, '2026-12-11T00:00:00Z')
            """
        )
        # 5 verified bars (<60 -> sparse)
        for day in range(1, 6):
            conn.execute(
                """
                INSERT INTO ohlcv_daily (
                    symbol, trading_date, series, open, high, low, close, volume, source, retrieval_timestamp,
                    data_status, provenance_class, price_basis, is_synthetic, is_eligible_for_live_analytics,
                    is_eligible_for_backtest, is_eligible_for_training
                ) VALUES ('C07CO', ?, 'EQ', 100.0, 102.0, 99.0, 101.0, 10000, 'NSE_BHAVCOPY_ARCHIVE',
                          '2026-12-11T16:00:00Z', 'final_settled', 'EXCHANGE_OFFICIAL', 'RAW_EXCHANGE', 0, 1, 1, 1)
                """,
                (f"2026-12-0{day}",),
            )
        # Latest quant_factors_daily row has NULL ratios; older rows have ttm_pe & roe_pct
        conn.execute(
            "INSERT INTO quant_factors_daily (symbol, trading_date, ret_1d, ttm_pe, roe_pct, debt_to_equity, opm_pct) VALUES ('C07CO', '2026-12-05', 0.01, NULL, NULL, NULL, NULL)"
        )
        conn.execute(
            "INSERT INTO quant_factors_daily (symbol, trading_date, ret_1d, ttm_pe, roe_pct, debt_to_equity, opm_pct) VALUES ('C07CO', '2026-12-04', 0.01, 24.5, 19.2, NULL, NULL)"
        )
        # fundamental_factors_daily fills remaining debt_to_equity & operating_margin_ttm
        conn.execute(
            """
            INSERT INTO fundamental_factors_daily (
                symbol, trading_date, close_price, sector, statements_count_ttm,
                data_quality_flag, metric_applicability_flag, calculated_at,
                pe_ratio, roe_pct, debt_to_equity, operating_margin_ttm
            ) VALUES (
                'C07CO', '2026-12-03', 101.0, 'IT', 4,
                'VERIFIED', 'APPLICABLE', '2026-12-03T16:00:00Z',
                30.0, 15.0, 0.35, 22.4
            )
            """
        )

    executed_sql = []

    def _traced_conn():
        c = sqlite3.connect(db_path, check_same_thread=False)
        c.row_factory = sqlite3.Row
        c.set_trace_callback(lambda stmt: executed_sql.append(stmt))
        try:
            yield c
        finally:
            c.close()

    bg_calls = []

    def _fake_sync(sym: str):
        bg_calls.append(sym)
        return []

    app.dependency_overrides[api_utils.get_db_connection] = _traced_conn
    try:
        with patch.object(routes_market, "DATABASE_PATH", db_path), \
             patch.object(routes_market, "sync_yfinance_history_for_symbol", side_effect=_fake_sync):
            client = TestClient(app)
            resp = client.get("/api/v1/stocks/C07CO/bundle")
            assert resp.status_code == 200
            payload = resp.json()
    finally:
        app.dependency_overrides.clear()

    ts = payload["tearsheet"]
    assert ts["fundamentals"]["ttm_pe"] == 24.5
    assert ts["fundamentals"]["roe_pct"] == 19.2
    assert ts["fundamentals"]["debt_to_equity"] == 0.35
    assert ts["fundamentals"]["opm_pct"] == 22.4

    # Non-blocking background schedule: called at most once via BackgroundTasks, never twice
    assert bg_calls == ["C07CO"]

    # Consolidated coalescing: only 1 quant_factors_daily fallback query & 1 fundamental_factors_daily fallback query
    qf_fallback_cnt = sum(1 for s in executed_sql if "qf_pe" in s and "quant_factors_daily" in s)
    ff_fallback_cnt = sum(1 for s in executed_sql if "ff_pe" in s and "fundamental_factors_daily" in s)
    ohlcv_count_cnt = sum(1 for s in executed_sql if "SELECT COUNT(*) FROM ohlcv_daily" in s)
    assert qf_fallback_cnt == 1
    assert ff_fallback_cnt == 1
    assert ohlcv_count_cnt == 1


def test_c07_stock_history_sparse_and_zero_bar_nonblocking(tmp_path):
    """C-07 regression: /history schedules background backfill for sparse/zero-bar symbols and never leaks unverified/vendor-adjusted rows."""
    import sqlite3
    from unittest.mock import patch
    from fastapi.testclient import TestClient
    import src.api.routes_market as routes_market
    import src.api.utils as api_utils
    from src.api.main import app
    from src.storage.database import DatabaseManager

    db_path = str(tmp_path / "c07_history.db")
    db = DatabaseManager(db_path)
    with db.write_transaction() as conn:
        for sym, isin in (("HISTSP", "INE071A01018"), ("HISTZERO", "INE072A01016")):
            conn.execute(
                """
                INSERT INTO securities_master (
                    symbol, company_name, isin, industry, sector, macro_sector, is_active, is_nifty50, updated_at
                ) VALUES (?, ?, ?, 'Software', 'IT', 'Tech', 1, 0, '2026-12-11T00:00:00Z')
                """,
                (sym, f"{sym} Ltd", isin),
            )
        # 5 verified bars for HISTSP
        for day in range(1, 6):
            conn.execute(
                """
                INSERT INTO ohlcv_daily (
                    symbol, trading_date, series, open, high, low, close, volume, source, retrieval_timestamp,
                    data_status, provenance_class, price_basis, is_synthetic, is_eligible_for_live_analytics,
                    is_eligible_for_backtest, is_eligible_for_training
                ) VALUES ('HISTSP', ?, 'EQ', 100.0, 102.0, 99.0, 101.0, 10000, 'NSE_BHAVCOPY_ARCHIVE',
                          '2026-12-11T16:00:00Z', 'final_settled', 'EXCHANGE_OFFICIAL', 'RAW_EXCHANGE', 0, 1, 1, 1)
                """,
                (f"2026-12-0{day}",),
            )
        # Unverified / vendor-adjusted / synthetic rows on both symbols must never be surfaced
        for sym in ("HISTSP", "HISTZERO"):
            conn.execute(
                """
                INSERT INTO ohlcv_daily (
                    symbol, trading_date, series, open, high, low, close, volume, source, retrieval_timestamp,
                    data_status, provenance_class, price_basis, is_synthetic, is_eligible_for_live_analytics,
                    is_eligible_for_backtest, is_eligible_for_training
                ) VALUES (?, '2026-12-09', 'EQ', 999.0, 999.0, 999.0, 999.0, 100, 'yfinance',
                          '2026-12-11T16:00:00Z', 'provisional', 'VENDOR_SECONDARY', 'VENDOR_ADJUSTED', 1, 0, 0, 0)
                """,
                (sym,),
            )

    def _conn_override():
        c = sqlite3.connect(db_path, check_same_thread=False)
        c.row_factory = sqlite3.Row
        try:
            yield c
        finally:
            c.close()

    events = []

    def _fake_sync(sym: str):
        events.append(("sync_yfinance", sym))
        return []

    def _fake_dynamic(sym: str):
        events.append(("dynamic_ingest", sym))

    orig_sanitize = routes_market._sanitize_price_continuity

    def _tracked_sanitize(history):
        events.append(("response_built", len(history)))
        return orig_sanitize(history)

    app.dependency_overrides[api_utils.get_db_connection] = _conn_override
    try:
        with patch.object(routes_market, "DATABASE_PATH", db_path), \
             patch.object(routes_market, "sync_yfinance_history_for_symbol", side_effect=_fake_sync), \
             patch.object(routes_market, "run_dynamic_ingestion", side_effect=_fake_dynamic), \
             patch.object(routes_market, "_sanitize_price_continuity", side_effect=_tracked_sanitize), \
             patch.object(routes_market.SymbolResolver, "resolve_symbol", side_effect=ValueError("unknown")):
            client = TestClient(app)

            # 1. Sparse history (<60 verified bars): returns 200 Candle[] synchronously, schedules backfill AFTER response
            r_sp = client.get("/api/v1/stocks/HISTSP/history")
            assert r_sp.status_code == 200
            candles = r_sp.json()
            assert isinstance(candles, list) and len(candles) == 5
            assert all(c["time"] != "2026-12-09" and c["is_synthetic"] is False for c in candles)
            assert events == [("response_built", 5), ("sync_yfinance", "HISTSP")]

            # 2. Zero verified bars (even with vendor-adjusted/synthetic row present): returns 202 INGESTING, schedules dynamic_ingest
            events.clear()
            r_zero = client.get("/api/v1/stocks/HISTZERO/history")
            assert r_zero.status_code == 202
            body = r_zero.json()
            assert body["status"] == "INGESTING"
            assert body["symbol"] == "HISTZERO"
            assert events == [("dynamic_ingest", "HISTZERO")]

            # 3. Unknown symbol: returns 404
            r_unk = client.get("/api/v1/stocks/UNKNOWNXYZ/history")
            assert r_unk.status_code == 404
    finally:
        app.dependency_overrides.clear()


def test_c07_history_and_status_verified_contract(tmp_path):
    """C-07 integration: /status and /history agree on verified readiness vs quarantined-only, FAILED, and unknown symbols."""
    import sqlite3
    from unittest.mock import patch
    from fastapi.testclient import TestClient
    import src.api.routes_market as routes_market
    import src.api.utils as api_utils
    from src.api.main import app
    from src.storage.database import DatabaseManager

    db_path = str(tmp_path / "c07_status_contract.db")
    db = DatabaseManager(db_path)
    with db.write_transaction() as conn:
        for sym, isin in (("VERIFCO", "INE073A01014"), ("QUARCO", "INE074A01012")):
            conn.execute(
                """
                INSERT INTO securities_master (
                    symbol, company_name, isin, industry, sector, macro_sector, is_active, is_nifty50, updated_at
                ) VALUES (?, ?, ?, 'Software', 'IT', 'Tech', 1, 0, '2026-12-11T00:00:00Z')
                """,
                (sym, f"{sym} Ltd", isin),
            )
        # VERIFCO has 1 verified bar
        conn.execute(
            """
            INSERT INTO ohlcv_daily (
                symbol, trading_date, series, open, high, low, close, volume, source, retrieval_timestamp,
                data_status, provenance_class, price_basis, is_synthetic, is_eligible_for_live_analytics,
                is_eligible_for_backtest, is_eligible_for_training
            ) VALUES ('VERIFCO', '2026-12-11', 'EQ', 100.0, 105.0, 99.0, 104.0, 10000, 'NSE_BHAVCOPY_ARCHIVE',
                      '2026-12-11T16:00:00Z', 'final_settled', 'EXCHANGE_OFFICIAL', 'RAW_EXCHANGE', 0, 1, 1, 1)
            """
        )
        # QUARCO has ONLY synthetic / vendor-adjusted rows
        conn.execute(
            """
            INSERT INTO ohlcv_daily (
                symbol, trading_date, series, open, high, low, close, volume, source, retrieval_timestamp,
                data_status, provenance_class, price_basis, is_synthetic, is_eligible_for_live_analytics,
                is_eligible_for_backtest, is_eligible_for_training
            ) VALUES ('QUARCO', '2026-12-11', 'EQ', 500.0, 510.0, 490.0, 505.0, 100, 'yfinance',
                      '2026-12-11T16:00:00Z', 'provisional', 'VENDOR_SECONDARY', 'VENDOR_ADJUSTED', 1, 0, 0, 0)
            """
        )

    def _conn_override():
        c = sqlite3.connect(db_path, check_same_thread=False)
        c.row_factory = sqlite3.Row
        try:
            yield c
        finally:
            c.close()

    saved_jobs = dict(routes_market._INGESTION_STATE)
    routes_market._INGESTION_STATE.clear()
    app.dependency_overrides[api_utils.get_db_connection] = _conn_override
    try:
        with patch.object(routes_market, "DATABASE_PATH", db_path), \
             patch.object(routes_market, "sync_yfinance_history_for_symbol", return_value=[]), \
             patch.object(routes_market, "run_dynamic_ingestion", return_value=None), \
             patch.object(routes_market.SymbolResolver, "resolve_symbol", side_effect=ValueError("unknown")):
            client = TestClient(app)

            # 1. Verified history available -> /status READY + verified_history_ready=True, /history 200
            st_verif = client.get("/api/v1/stocks/VERIFCO/status")
            assert st_verif.status_code == 200
            sv = st_verif.json()
            assert sv["status"] == "READY"
            assert sv["verified_history_ready"] is True
            assert sv["verified_ohlcv_count"] == 1
            assert sv["quarantined_only"] is False
            r_verif = client.get("/api/v1/stocks/VERIFCO/history")
            assert r_verif.status_code == 200 and len(r_verif.json()) == 1

            # 2. Ingestion completed (_active_jobs READY) but ONLY quarantined rows exist -> NO_VERIFIED_HISTORY
            routes_market._INGESTION_STATE["QUARCO"] = {
                "status": "READY",
                "symbol": "QUARCO",
                "progress_pct": 100,
                "step": "READY",
            }
            st_quar = client.get("/api/v1/stocks/QUARCO/status")
            assert st_quar.status_code == 200
            sq = st_quar.json()
            assert sq["status"] == "NO_VERIFIED_HISTORY"
            assert sq["verified_history_ready"] is False
            assert sq["quarantined_only"] is True
            assert sq["ingestion_completed"] is True
            r_quar = client.get("/api/v1/stocks/QUARCO/history")
            assert r_quar.status_code == 202
            assert r_quar.json()["status"] == "INGESTING"

            # 3. Ingestion failed -> /status FAILED
            routes_market._INGESTION_STATE["FAILCO"] = {
                "status": "FAILED",
                "symbol": "FAILCO",
                "progress_pct": 40,
                "step": "FAILED",
                "detail": "Upstream vendor timeout",
            }
            st_fail = client.get("/api/v1/stocks/FAILCO/status")
            assert st_fail.status_code == 200
            assert st_fail.json()["status"] == "FAILED"
            assert st_fail.json()["verified_history_ready"] is False

            # 4. Truly unknown symbol -> /status NOT_STARTED, /history 404
            st_unk = client.get("/api/v1/stocks/NOPE999/status")
            assert st_unk.status_code == 200
            assert st_unk.json()["status"] == "NOT_STARTED"
            assert st_unk.json()["verified_history_ready"] is False
            assert client.get("/api/v1/stocks/NOPE999/history").status_code == 404
    finally:
        app.dependency_overrides.clear()
        routes_market._INGESTION_STATE.clear()
        routes_market._INGESTION_STATE.update(saved_jobs)


def test_c07_stock_stream_unified_status_contract(tmp_path):
    """C-07 integration: SSE /stream shares _build_stock_ingestion_status with REST /status and never labels quarantined data READY."""
    import asyncio
    import json
    import sqlite3
    from unittest.mock import patch
    from fastapi.testclient import TestClient
    import src.api.routes_market as routes_market
    import src.api.utils as api_utils
    from src.api.main import app
    from src.storage.database import DatabaseManager

    db_path = str(tmp_path / "c07_stream.db")
    db = DatabaseManager(db_path)
    with db.write_transaction() as conn:
        for sym, isin in (("STRVERIF", "INE075A01019"), ("STRQUAR", "INE076A01017")):
            conn.execute(
                """
                INSERT INTO securities_master (
                    symbol, company_name, isin, industry, sector, macro_sector, is_active, is_nifty50, updated_at
                ) VALUES (?, ?, ?, 'Software', 'IT', 'Tech', 1, 0, '2026-12-11T00:00:00Z')
                """,
                (sym, f"{sym} Ltd", isin),
            )
        conn.execute(
            """
            INSERT INTO ohlcv_daily (
                symbol, trading_date, series, open, high, low, close, volume, source, retrieval_timestamp,
                data_status, provenance_class, price_basis, is_synthetic, is_eligible_for_live_analytics,
                is_eligible_for_backtest, is_eligible_for_training
            ) VALUES ('STRVERIF', '2026-12-11', 'EQ', 100.0, 105.0, 99.0, 104.0, 10000, 'NSE_BHAVCOPY_ARCHIVE',
                      '2026-12-11T16:00:00Z', 'final_settled', 'EXCHANGE_OFFICIAL', 'RAW_EXCHANGE', 0, 1, 1, 1)
            """
        )
        conn.execute(
            """
            INSERT INTO ohlcv_daily (
                symbol, trading_date, series, open, high, low, close, volume, source, retrieval_timestamp,
                data_status, provenance_class, price_basis, is_synthetic, is_eligible_for_live_analytics,
                is_eligible_for_backtest, is_eligible_for_training
            ) VALUES ('STRQUAR', '2026-12-11', 'EQ', 500.0, 510.0, 490.0, 505.0, 100, 'yfinance',
                      '2026-12-11T16:00:00Z', 'provisional', 'VENDOR_SECONDARY', 'VENDOR_ADJUSTED', 1, 0, 0, 0)
            """
        )

    def _conn_override():
        c = sqlite3.connect(db_path, check_same_thread=False)
        c.row_factory = sqlite3.Row
        try:
            yield c
        finally:
            c.close()

    def _parse_sse_events(body_text: str):
        events = []
        for line in body_text.splitlines():
            if line.startswith("data: "):
                obj = json.loads(line[6:])
                if "status" in obj:
                    events.append(obj)
        return events

    saved_jobs = dict(routes_market._INGESTION_STATE)
    routes_market._INGESTION_STATE.clear()
    app.dependency_overrides[api_utils.get_db_connection] = _conn_override
    try:
        client = TestClient(app)

        # 1. Verified bars transitioning INGESTING -> READY
        routes_market._INGESTION_STATE["STRVERIF"] = {
            "status": "INGESTING", "symbol": "STRVERIF", "progress_pct": 50, "step": "OHLCV"
        }

        async def _advance_to_ready(_sec):
            routes_market._INGESTION_STATE["STRVERIF"] = {
                "status": "READY", "symbol": "STRVERIF", "progress_pct": 100, "step": "READY"
            }

        with patch.object(asyncio, "sleep", side_effect=_advance_to_ready):
            r_sse = client.get("/api/v1/stocks/STRVERIF/stream")
        assert r_sse.status_code == 200
        ev1 = _parse_sse_events(r_sse.text)
        assert [e["status"] for e in ev1] == ["INGESTING", "READY"]
        assert ev1[-1]["status"] == client.get("/api/v1/stocks/STRVERIF/status").json()["status"]
        assert ev1[-1]["verified_history_ready"] is True

        # 2. Active-job completion with ONLY quarantined rows -> terminates NO_VERIFIED_HISTORY (never READY)
        routes_market._INGESTION_STATE["STRQUAR"] = {
            "status": "INGESTING", "symbol": "STRQUAR", "progress_pct": 50, "step": "OHLCV"
        }

        async def _advance_quar(_sec):
            routes_market._INGESTION_STATE["STRQUAR"] = {
                "status": "READY", "symbol": "STRQUAR", "progress_pct": 100, "step": "READY"
            }

        with patch.object(asyncio, "sleep", side_effect=_advance_quar):
            r_quar_sse = client.get("/api/v1/stocks/STRQUAR/stream")
        assert r_quar_sse.status_code == 200
        ev2 = _parse_sse_events(r_quar_sse.text)
        assert all(e["status"] != "READY" for e in ev2)
        assert ev2[-1]["status"] == "NO_VERIFIED_HISTORY"
        assert ev2[-1]["verified_history_ready"] is False
        assert ev2[-1]["status"] == client.get("/api/v1/stocks/STRQUAR/status").json()["status"]

        # 2b. Idle quarantined-only DB (no active job) also emits NO_VERIFIED_HISTORY (never READY)
        routes_market._INGESTION_STATE.pop("STRQUAR", None)
        r_quar_idle = client.get("/api/v1/stocks/STRQUAR/stream")
        ev2b = _parse_sse_events(r_quar_idle.text)
        assert len(ev2b) == 1 and ev2b[0]["status"] == "NO_VERIFIED_HISTORY"

        # 3. Failure ending in FAILED
        routes_market._INGESTION_STATE["STRFAIL"] = {
            "status": "FAILED", "symbol": "STRFAIL", "progress_pct": 30, "step": "FAILED", "detail": "Timeout"
        }
        r_fail_sse = client.get("/api/v1/stocks/STRFAIL/stream")
        ev3 = _parse_sse_events(r_fail_sse.text)
        assert len(ev3) == 1 and ev3[0]["status"] == "FAILED"
        assert ev3[-1]["status"] == client.get("/api/v1/stocks/STRFAIL/status").json()["status"]
    finally:
        app.dependency_overrides.clear()
        routes_market._INGESTION_STATE.clear()
        routes_market._INGESTION_STATE.update(saved_jobs)
