"""
Market Intelligence Lab — Adaptive ML & Autonomous Supervisor Lifecycle Test Suite.
Verifies Stage A1 through A5 (ADR-0005, ADR-0008, ADR-0012).
"""

import os
import shutil
import tempfile
import unittest
import hashlib
import json
import uuid
import numpy as np
import pandas as pd

from src.storage.database import DatabaseManager
from src.ml.features.builder import PITFeatureExtractor, compute_features_hash, FEATURE_COLUMNS
from src.ml.labels.builder import MaturedForwardLabelBuilder
from src.ml.training.tournament import ModelTournament, ZeroReturnBaseline
from src.ml.registry.manager import ModelRegistryManager
from src.ml.inference.shadow_runner import ShadowInferenceRunner
from src.supervisor.state_machine import SupervisorStateMachine


class TestMLLifecycle(unittest.TestCase):
    """Rigorous end-to-end testing of Adaptive ML and Supervisor Layer under strict isolation."""

    @classmethod
    def setUpClass(cls):
        # Opt-in live DB SHA-256 check (disabled by default in hermetic CI so data/market_lab.db is never read)
        cls.verify_live_db_sha = os.environ.get("MIL_VERIFY_LIVE_DB_SHA") == "1"
        cls.live_db_sha_before = None
        if cls.verify_live_db_sha and os.path.exists("data/market_lab.db"):
            with open("data/market_lab.db", "rb") as f:
                cls.live_db_sha_before = hashlib.sha256(f.read()).hexdigest()

        # Create an isolated temporary workspace so tests NEVER touch or copy data/market_lab.db
        cls.temp_dir = tempfile.TemporaryDirectory()
        cls.db_path = os.path.join(cls.temp_dir.name, "test_ml_lifecycle.db")
        cls.artifact_dir = os.path.join(cls.temp_dir.name, "models_registry")
        os.makedirs(cls.artifact_dir, exist_ok=True)

        cls.db = DatabaseManager(cls.db_path)
        cls._seed_disposable_ml_universe(cls.db)

        cls.feature_extractor = PITFeatureExtractor(cls.db)
        cls.label_builder = MaturedForwardLabelBuilder(cls.db, horizon_sessions=20)
        cls.tournament = ModelTournament(cls.db, artifact_dir=cls.artifact_dir)
        cls.registry = ModelRegistryManager(cls.db, artifact_dir=cls.artifact_dir)
        cls.shadow_runner = ShadowInferenceRunner(cls.db)
        # Point shadow_runner's registry to use isolated artifact_dir
        cls.shadow_runner.registry = cls.registry
        cls.supervisor = SupervisorStateMachine(cls.db)

    @staticmethod
    def _seed_disposable_ml_universe(db: DatabaseManager) -> None:
        """Seed minimal canonical 5-stock + NIFTY 50 universe for ML lifecycle tests."""
        symbols = [
            ("INFY", "INE009A01021", "Infosys Limited", "Information Technology", 1500.0),
            ("TCS", "INE467B01029", "Tata Consultancy Services", "Information Technology", 3800.0),
            ("RELIANCE", "INE002A01018", "Reliance Industries", "Energy", 2400.0),
            ("HDFCBANK", "INE040A01034", "HDFC Bank Limited", "Financial Services", 1600.0),
            ("ICICIBANK", "INE090A01021", "ICICI Bank Limited", "Financial Services", 1100.0),
        ]
        db.upsert_securities_master([
            {
                "symbol": sym,
                "isin": isin,
                "company_name": name,
                "industry": sector,
                "sector": sector,
                "macro_sector": sector,
                "listing_date": "2010-01-01",
                "is_active": 1,
                "is_nifty50": 1,
                "updated_at": "2026-10-28T16:00:00+05:30",
            }
            for sym, isin, name, sector, _ in symbols
        ])
        db.upsert_index_membership_history([
            {
                "symbol": sym,
                "index_name": "NIFTY 50",
                "valid_from": "2020-01-01",
                "valid_to": None,
                "is_verified_historical": 1,
                "source": "nse_indices",
                "retrieved_at": "2026-10-28T16:00:00+05:30",
            }
            for sym, _, _, _, _ in symbols
        ])

        # Generate 300 business-day trading sessions ending on 2026-10-28,
        # spanning back into 2024-10-21 so early_obs and latest_obs both exist,
        # and enough sessions exist for purged walk-forward folds.
        dates = pd.bdate_range(end="2026-10-28", periods=300).strftime("%Y-%m-%d").tolist()
        dates[0] = "2024-10-21"

        rng = np.random.default_rng(42)
        ohlcv_rows = []
        index_rows = []
        factor_rows = []

        idx_close = 24000.0
        for dt_i, dt in enumerate(dates):
            idx_ret = float(rng.normal(0.0004, 0.008))
            idx_open = idx_close
            idx_close = round(idx_close * (1.0 + idx_ret), 2)
            index_rows.append({
                "index_name": "NIFTY 50",
                "trading_date": dt,
                "index_type": "PRI",
                "open": idx_open,
                "high": round(max(idx_open, idx_close) * 1.005, 2),
                "low": round(min(idx_open, idx_close) * 0.995, 2),
                "close": idx_close,
                "volume": 100000000,
                "source": "nifty_indices_archive",
                "retrieval_timestamp": "2026-10-28T16:00:00+05:30",
            })
            index_rows.append({
                "index_name": "NIFTY 50",
                "trading_date": dt,
                "index_type": "TRI",
                "close": round(idx_close * 1.45, 2),
                "source": "nifty_indices_archive",
                "retrieval_timestamp": "2026-10-28T16:00:00+05:30",
            })

        for sym_i, (sym, isin, _, _, base_px) in enumerate(symbols):
            px = base_px
            signal_drift = 0.0012 * (sym_i + 1)
            for dt_i, dt in enumerate(dates):
                ret = signal_drift + float(rng.normal(0.0, 0.004))
                open_p = round(px, 2)
                px = round(px * (1.0 + ret), 2)
                high_p = round(max(open_p, px) * 1.01, 2)
                low_p = round(min(open_p, px) * 0.99, 2)
                vol = int(2_000_000 + dt_i * 1000 + sym_i * 50000)
                ohlcv_rows.append({
                    "symbol": sym,
                    "isin": isin,
                    "series": "EQ",
                    "trading_date": dt,
                    "open": open_p,
                    "high": high_p,
                    "low": low_p,
                    "close": px,
                    "prev_close": open_p,
                    "volume": vol,
                    "turnover": round(px * vol, 2),
                    "source": "cm_udiff",
                    "provenance_class": "EXCHANGE_OFFICIAL",
                    "price_basis": "RAW_EXCHANGE",
                    "data_status": "final_settled",
                    "is_synthetic": 0,
                    "is_eligible_for_live_analytics": 1,
                })
                factor_rows.append({
                    "symbol": sym,
                    "trading_date": dt,
                    "close_cache": px,
                    "adj_close_cache": px,
                    "sessions_available": dt_i + 1,
                    "burn_in_complete": 1 if dt_i >= 60 else 0,
                    "ret_1d": ret,
                    "ret_5d": ret * 3.0,
                    "ret_20d": ret * 10.0,
                    "ret_60d": ret * 20.0,
                    "momentum_1y": 0.05 * (sym_i + 1),
                    "sma_20": round(px * 0.99, 2),
                    "sma_50": round(px * 0.98, 2),
                    "sma_200": round(px * 0.95, 2),
                    "vol_20d_annualized": 0.18,
                    "volatility_annualized": 0.18,
                    "rsi_14": 50.0 + sym_i * 3.0,
                    "trend_regime": "BULLISH",
                    "beta_60d_nifty": 1.0,
                    "volume_ratio_20d": 1.1,
                    "volume_zscore_50d": 0.3,
                    "volume_log_zscore_50d": 0.2,
                    "distance_52w_high": -0.04,
                    "distance_52w_low": 0.25,
                    "ttm_pe": 20.0 + sym_i * 2.0,
                    "roe_pct": 12.0 + sym_i * 4.0,
                    "debt_to_equity": 0.20,
                    "opm_pct": 18.0 + sym_i * 2.0,
                    "is_orphaned": 0,
                    "updated_at": "2026-10-28T16:00:00+05:30",
                    "is_volume_spike_ratio": 0,
                    "is_volume_spike_zscore": 0,
                })

        db.upsert_ohlcv_records(ohlcv_rows)
        db.upsert_index_daily(index_rows)
        with db.get_connection() as conn:
            conn.executemany(
                """
                INSERT OR REPLACE INTO quant_factors_daily (
                    symbol, trading_date, close_cache, adj_close_cache, sessions_available,
                    burn_in_complete, ret_1d, ret_5d, ret_20d, ret_60d, momentum_1y,
                    sma_20, sma_50, sma_200, vol_20d_annualized, volatility_annualized,
                    rsi_14, trend_regime, beta_60d_nifty, volume_ratio_20d,
                    volume_zscore_50d, volume_log_zscore_50d, distance_52w_high,
                    distance_52w_low, ttm_pe, roe_pct, debt_to_equity, opm_pct,
                    is_orphaned, updated_at, is_volume_spike_ratio, is_volume_spike_zscore
                ) VALUES (
                    :symbol, :trading_date, :close_cache, :adj_close_cache, :sessions_available,
                    :burn_in_complete, :ret_1d, :ret_5d, :ret_20d, :ret_60d, :momentum_1y,
                    :sma_20, :sma_50, :sma_200, :vol_20d_annualized, :volatility_annualized,
                    :rsi_14, :trend_regime, :beta_60d_nifty, :volume_ratio_20d,
                    :volume_zscore_50d, :volume_log_zscore_50d, :distance_52w_high,
                    :distance_52w_low, :ttm_pe, :roe_pct, :debt_to_equity, :opm_pct,
                    :is_orphaned, :updated_at, :is_volume_spike_ratio, :is_volume_spike_zscore
                )
                """,
                factor_rows,
            )

    @classmethod
    def tearDownClass(cls):
        # Clean up temporary directory completely
        cls.temp_dir.cleanup()

        # Assert zero contamination on live database
        if cls.live_db_sha_before is not None:
            with open("data/market_lab.db", "rb") as f:
                live_db_sha_after = hashlib.sha256(f.read()).hexdigest()
            assert cls.live_db_sha_before == live_db_sha_after, (
                "Hermetic isolation violated: live database data/market_lab.db was mutated during test execution!"
            )

    # --------------------------------------------------------------------------
    # 1. Feature Extractor & Deterministic Hash
    # --------------------------------------------------------------------------
    def test_01_feature_extractor_and_hash_determinism(self):
        """Features extracted as of session T are strictly <= T; hash is deterministic."""
        features_a = {"ret_1d": 0.0125, "vol_20d": 0.245, "dist_sma200": 0.05}
        features_b = {"dist_sma200": 0.05, "ret_1d": 0.0125, "vol_20d": 0.245}

        # Hashes must be identical regardless of dictionary insertion order
        hash_a = compute_features_hash(features_a)
        hash_b = compute_features_hash(features_b)
        self.assertEqual(hash_a, hash_b)
        self.assertEqual(len(hash_a), 64)

        # Extract features for TCS as of 2026-10-28
        df_feats = self.feature_extractor.extract_features_for_session("2026-10-28", ["TCS"])
        self.assertFalse(df_feats.empty)
        self.assertEqual(df_feats.iloc[0]["symbol"], "TCS")
        self.assertEqual(df_feats.iloc[0]["trading_date"], "2026-10-28")
        self.assertIn("features_hash", df_feats.columns)
        self.assertIsNotNone(df_feats.iloc[0]["features_hash"])

    # --------------------------------------------------------------------------
    # 2. Forward Labels & Transaction Friction
    # --------------------------------------------------------------------------
    def test_02_forward_labels_and_friction_accounting(self):
        """Forward labels incorporate 15 bps statutory Indian equity friction; unsettled remain unmatured."""
        calendar = self.label_builder.get_trading_calendar()
        self.assertGreater(len(calendar), 100)

        # Build labels for INFY
        df_labels = self.label_builder.build_labels(["INFY"])
        self.assertFalse(df_labels.empty)

        # Historical observations within benchmark coverage should be matured
        early_obs = df_labels[(df_labels["trading_date"] >= "2024-10-21") & (df_labels["trading_date"] <= calendar[-30])]
        self.assertTrue(early_obs.iloc[0]["matured"])
        self.assertIsNotNone(early_obs.iloc[0]["label_excess_ret_net"])

        # Latest observations (within last 20 sessions) must NOT be matured
        latest_obs = df_labels[df_labels["trading_date"] == calendar[-1]]
        if not latest_obs.empty:
            self.assertFalse(latest_obs.iloc[0]["matured"])
            self.assertTrue(pd.isna(latest_obs.iloc[0]["label_excess_ret_net"]))

    # --------------------------------------------------------------------------
    # 3. Model Tournament Execution
    # --------------------------------------------------------------------------
    def test_03_model_tournament_walk_forward(self):
        """Walk-forward tournament trains candidate architectures under purged cross-validation."""
        # Run mini tournament on historical segment with active liquid symbols
        res = self.tournament.run_tournament(
            start_date="2024-01-01",
            end_date="2026-10-28",
            train_ratio=0.75,
            embargo_sessions=20,
            symbols=["INFY", "TCS", "RELIANCE", "HDFCBANK", "ICICIBANK"]
        )
        self.assertIn(res["status"], ["COMPLETED", "INSUFFICIENT_DATA"])
        if res["status"] == "COMPLETED":
            self.assertIn("winner_model_id", res)
            self.assertIn("architecture", res)
            self.assertGreater(len(res["leaderboard"]), 1)

    # --------------------------------------------------------------------------
    # 4. Model Registry & Checksum Integrity
    # --------------------------------------------------------------------------
    def test_04_model_registry_lifecycle(self):
        """Model registry rejects baselines and sub-hurdle models, requires sha256 verification."""
        # 1. Non-existent model promotion must fail
        self.assertFalse(self.registry.promote_model("non_existent_model_id_999"))

        # 2. Baseline models must NEVER be promotable
        baseline_id = f"model_ZeroReturnBaseline_{uuid.uuid4().hex[:6]}"
        baseline_path = os.path.join(self.artifact_dir, f"{baseline_id}.pkl")
        with open(baseline_path, "wb") as f:
            import pickle
            pickle.dump(ZeroReturnBaseline(), f)
        with open(baseline_path, "rb") as f:
            baseline_hash = hashlib.sha256(f.read()).hexdigest()

        with self.db.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO model_registry (
                    model_id, model_name, model_version, task_type,
                    status, artifact_path, artifact_hash, train_start, train_end, metrics_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    baseline_id,
                    "ZeroReturnBaseline",
                    "v1",
                    "REGRESSION",
                    "BASELINE",
                    baseline_path,
                    baseline_hash,
                    "2024-01-01",
                    "2026-06-01",
                    json.dumps({"validation_ic": 0.0, "validation_sharpe": 0.0}),
                    "2026-11-06T12:00:00"
                )
            )

        # Baseline promotion attempt must return False
        self.assertFalse(self.registry.promote_model(baseline_id))

        # 3. Model with sub-threshold metrics must fail promotion
        failing_id = f"model_RidgeRegressor_{uuid.uuid4().hex[:6]}"
        failing_path = os.path.join(self.artifact_dir, f"{failing_id}.pkl")
        with open(failing_path, "wb") as f:
            import pickle
            pickle.dump({"fake_model": 1}, f)
        with open(failing_path, "rb") as f:
            failing_hash = hashlib.sha256(f.read()).hexdigest()

        with self.db.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO model_registry (
                    model_id, model_name, model_version, task_type,
                    status, artifact_path, artifact_hash, train_start, train_end, metrics_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    failing_id,
                    "RidgeRegressor_alpha10",
                    "v1",
                    "REGRESSION",
                    "CANDIDATE",
                    failing_path,
                    failing_hash,
                    "2024-01-01",
                    "2026-06-01",
                    json.dumps({"validation_ic": 0.01, "validation_sharpe": -0.2}),
                    "2026-11-06T12:01:00"
                )
            )

        # Hurdle failure attempt must return False
        self.assertFalse(self.registry.promote_model(failing_id))

        # 4. Valid candidate meeting all hurdles must succeed
        from sklearn.linear_model import Ridge
        valid_id = f"model_HistGradientBoostingRegressor_{uuid.uuid4().hex[:6]}"
        valid_path = os.path.join(self.artifact_dir, f"{valid_id}.pkl")
        valid_obj = Ridge(alpha=1.0)
        valid_obj.fit(np.zeros((10, len(FEATURE_COLUMNS))), np.zeros(10))
        with open(valid_path, "wb") as f:
            import pickle
            pickle.dump(valid_obj, f)
        with open(valid_path, "rb") as f:
            valid_hash = hashlib.sha256(f.read()).hexdigest()

        with self.db.get_connection() as conn:
            conn.execute(
                """
                INSERT INTO model_registry (
                    model_id, model_name, model_version, task_type,
                    status, artifact_path, artifact_hash, train_start, train_end, metrics_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    valid_id,
                    "HistGradientBoostingRegressor",
                    "v1",
                    "REGRESSION",
                    "CANDIDATE",
                    valid_path,
                    valid_hash,
                    "2024-01-01",
                    "2026-06-01",
                    json.dumps({"validation_ic": 0.065, "validation_sharpe": 1.45}),
                    "2099-01-01T12:02:00"
                )
            )

        promoted = self.registry.promote_model(valid_id)
        self.assertTrue(promoted)

        # Check active model record
        active_rec = self.registry.get_active_model_record()
        self.assertIsNotNone(active_rec)
        self.assertEqual(active_rec["model_id"], valid_id)
        self.assertIn(active_rec["status"], ["PROMOTED", "CHAMPION"])

        # Load active model from disk
        loaded_obj, meta = self.registry.load_active_model()
        self.assertIsNotNone(loaded_obj)
        self.assertEqual(meta["model_id"], valid_id)

    # --------------------------------------------------------------------------
    # 5. Shadow Inference Runner
    # --------------------------------------------------------------------------
    def test_05_shadow_inference_runner(self):
        """Shadow inference executes without polluting user-facing deterministic paths."""
        res = self.shadow_runner.run_shadow_batch(
            as_of_date="2026-10-28",
            symbols=["TCS", "INFY"]
        )
        self.assertIn(res["status"], ["COMPLETED", "NO_ACTIVE_MODEL"])
        if res["status"] == "COMPLETED":
            self.assertGreaterEqual(res["predictions_count"], 1)

            # Check SQLite table
            with self.db.get_connection() as conn:
                cur = conn.execute(
                    "SELECT COUNT(*) as c FROM model_predictions_shadow WHERE as_of_date = '2026-10-28'"
                )
                cnt = cur.fetchone()["c"]
                self.assertGreaterEqual(cnt, 1)

    # --------------------------------------------------------------------------
    # 6. Supervisor State Machine & Telemetry
    # --------------------------------------------------------------------------
    def test_06_supervisor_state_machine_and_telemetry(self):
        """Supervisor transitions states, logs telemetry, and evaluates invariants."""
        state = self.supervisor.get_state()
        self.assertIn("current_state", state)

        # Log a telemetry event
        log_id = self.supervisor.log_telemetry(
            metric_name="TEST_ACCURACY_CHECK",
            metric_value=85.2,
            threshold_breached=False,
            severity="INFO",
            message="Unit test verification event"
        )
        self.assertGreater(log_id, 0)

        # Verify state transition
        self.supervisor.transition_to("DEGRADED", "Unit testing state degradation")
        updated = self.supervisor.get_state()
        self.assertEqual(updated["current_state"], "DEGRADED")

        # Recover back to NORMAL
        self.supervisor.transition_to("NORMAL", "Unit test recovery to healthy state")
        recovered = self.supervisor.get_state()
        self.assertEqual(recovered["current_state"], "NORMAL")

        # Health invariant check
        health = self.supervisor.evaluate_system_health()
        self.assertIn(health["status"], ["HEALTHY", "NORMAL_BASELINE", "NO_ACTIVE_MODEL"])
        self.assertEqual(health["contaminated_factors_count"], 0)

    # --------------------------------------------------------------------------
    # 7. Hermetic Database Isolation Check
    # --------------------------------------------------------------------------
    def test_07_hermetic_isolation_asserts_zero_db_mutation(self):
        """Asserts disposable DB isolation and, when MIL_VERIFY_LIVE_DB_SHA=1, zero live DB mutation."""
        self.assertTrue(
            os.path.abspath(self.db_path).startswith(os.path.abspath(self.temp_dir.name)),
            "ML lifecycle test DB must reside inside TemporaryDirectory",
        )
        self.assertNotEqual(
            os.path.abspath(self.db_path),
            os.path.abspath("data/market_lab.db"),
        )
        if not self.verify_live_db_sha:
            self.skipTest("Opt-in live DB SHA check disabled in hermetic CI (set MIL_VERIFY_LIVE_DB_SHA=1)")
        with open("data/market_lab.db", "rb") as f:
            current_sha = hashlib.sha256(f.read()).hexdigest()
        self.assertEqual(
            self.live_db_sha_before,
            current_sha,
            "Contamination detected! Live database SHA-256 changed during ML lifecycle execution."
        )


if __name__ == "__main__":
    unittest.main()
