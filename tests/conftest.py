"""
Market Intelligence Lab — Pytest Fixtures & Test Harness.
Provides isolated in-memory / tmp_path SQLite databases and test client fixtures.
NEVER mutates data/market_lab.db unless MIL_ALLOW_LIVE_DB_TESTS=1 is explicitly set.
"""

import os
import sys
import tempfile
from pathlib import Path

# Ensure repository root is always in sys.path
ROOT_DIR = str(Path(__file__).resolve().parent.parent)
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

# Isolate default DB BEFORE any src.* module imports trigger DatabaseManager singleton initialization
if os.getenv("MIL_ALLOW_LIVE_DB_TESTS") != "1":
    _EARLY_TMP_DB = str(Path(tempfile.mkdtemp(prefix="mil_pytest_")) / "early_test.db")
    os.environ["MIL_DATABASE_PATH"] = _EARLY_TMP_DB
    os.environ["DATABASE_PATH"] = _EARLY_TMP_DB
    os.environ["MIL_OFFLINE_TEST_MODE"] = "1"

import pytest
from fastapi.testclient import TestClient

from src.storage.database import DatabaseManager


@pytest.fixture
def in_memory_db():
    """Provides an isolated in-memory DatabaseManager with initialized schema."""
    db = DatabaseManager(":memory:")
    with db.get_connection() as conn:
        conn.execute("""
            INSERT OR IGNORE INTO securities_master (
                symbol, company_name, isin, industry, sector, macro_sector, is_active, is_nifty50, updated_at
            ) VALUES ('TESTCO', 'Test Company Ltd', 'INE000A01010', 'Software', 'Information Technology', 'Technology', 1, 1, '2026-11-20T00:00:00Z')
        """)
        conn.execute("""
            INSERT OR IGNORE INTO ohlcv_daily (
                symbol, trading_date, series, open, high, low, close, volume, source, retrieval_timestamp,
                data_status, provenance_class, is_synthetic, is_eligible_for_live_analytics,
                is_eligible_for_backtest, is_eligible_for_training
            ) VALUES ('TESTCO', '2026-11-20', 'EQ', 100.0, 105.0, 98.0, 102.5, 50000, 'EXCHANGE_OFFICIAL',
                      '2026-11-20T16:00:00Z', 'final_settled', 'EXCHANGE_OFFICIAL', 0, 1, 1, 1)
        """)
        conn.execute("""
            INSERT OR IGNORE INTO quant_factors_daily (
                symbol, trading_date, ret_1d, ret_5d, ret_20d, sma_20, sma_50, sma_200, roe_pct, debt_to_equity, opm_pct, ttm_pe
            ) VALUES ('TESTCO', '2026-11-20', 0.015, 0.04, 0.08, 100.0, 95.0, 90.0, 22.5, 0.2, 18.0, 25.0)
        """)
        conn.commit()
    return db


@pytest.fixture(scope="session", autouse=True)
def ensure_test_database_hydrated(tmp_path_factory: pytest.TempPathFactory):
    """
    Fail-closed hermetic database isolation:
    - Unless MIL_ALLOW_LIVE_DB_TESTS=1, isolates pytest into a disposable tmp_path SQLite DB
      instead of hydrating or mutating production data/market_lab.db.
    """
    os.environ.setdefault("MIL_OFFLINE_TEST_MODE", "1")
    if os.getenv("MIL_ALLOW_LIVE_DB_TESTS") == "1":
        from src.storage.hydration import hydrate_initial_cloud_database
        from src.api.utils import DATABASE_PATH
        os.makedirs(os.path.dirname(DATABASE_PATH), exist_ok=True)
        hydrate_initial_cloud_database(DATABASE_PATH)
        yield
        return

    isolated_dir = tmp_path_factory.mktemp("mil_pytest_db")
    isolated_db = str(isolated_dir / "test_market_lab.db")
    os.environ["MIL_DATABASE_PATH"] = isolated_db
    os.environ["DATABASE_PATH"] = isolated_db

    import src.api.utils as api_utils
    _repo_prod_db = os.path.abspath(os.path.join(ROOT_DIR, "data", "market_lab.db"))
    if os.path.abspath(api_utils.DATABASE_PATH) == _repo_prod_db:
        raise RuntimeError(
            f"Fail-closed hermetic isolation violation: api_utils.DATABASE_PATH={api_utils.DATABASE_PATH} "
            "points to repository production DB without MIL_ALLOW_LIVE_DB_TESTS=1."
        )
    if "src.api.main" in sys.modules:
        import src.api.main as api_main
        if os.path.abspath(api_main.db_manager.db_path) == _repo_prod_db:
            raise RuntimeError(
                "Fail-closed hermetic isolation violation: api_main.db_manager points to repository production DB."
            )
    api_utils.DATABASE_PATH = isolated_db
    DatabaseManager(isolated_db)
    yield


@pytest.fixture
def test_client():
    """FastAPI TestClient instance for API route integration testing."""
    from src.api.main import app
    return TestClient(app)
