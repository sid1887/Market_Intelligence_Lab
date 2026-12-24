# MIL CI Test File Inventory (Exact Reconciliation)

- **Total `tests/test_*.py` in repository:** `105` (`89` original blueprint files + `16` post-blueprint overhaul/new files)
- **Original blueprint inventory (`Appendix E`):** `89` files
- **Post-blueprint additions:** `16` files (`10` overhaul phase/feature suites + `test_a13_harvester_and_index_client.py` + `test_a13_shareholding_harvester.py` + `test_phase7_soak_and_chaos.py` + `test_production_truth_and_copilot_integrity.py` + `test_phase1_milz_prototype.py` + `test_study_disposable_compaction.py`)
- **Included in `.github/workflows/ci.yml` (`backend-quality` 11-shard matrix):** `83` files (`67` blueprint + `16` overhaul/new; `520` collected test IDs, `0` duplicates, `0` omissions)
- **Excluded from `.github/workflows/ci.yml`:** `22` blueprint files (`16` reference `data/market_lab.db` historical warehouse invariants or live `yfinance` throughput directly; `6` legacy/timeout/live-export)

> **Prod-DB Batch 4 Audit (2026-12-24):** Audited all `16` remaining `data/market_lab.db`-referencing exclusions individually (`0` additional files convertible without weakening assertions or fabricating production-scale warehouse history). Every remaining DB-dependent exclusion genuinely asserts real historical warehouse state (`50` NIFTY 50 constituents, `1,000+` stocks, `25k–200k+` OHLCV bars, `>=480` index sessions, `>=40k` migration-0005 orphans, or exact historical `INFY`/`NESTLEIND`/`SBIN`/`TMPV`/`SUZLON`/`RELIANCE`/`DRREDDY` corporate actions/disclosures/evidence IDs) or live `yfinance` network throughput. Hermetic CI remains at **`83 / 105`** files (`518` test IDs) with **`22`** documented exclusions (`16` warehouse/live-provider + `6` legacy/timeout/live-export).

## Complete File-by-File Disposition

| # | Test File | Origin | CI Status | Reason / Category |
| :--- | :--- | :--- | :--- | :--- |
| 1 | `tests/test_a13_harvester_and_index_client.py` | Overhaul/New (+16) | Included (phase3-validation) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 2 | `tests/test_a13_shareholding_harvester.py` | Overhaul/New (+16) | Included (phase10-multimodal) | Isolated tmp_path/in-memory DB; zero network/live DB dependency (mocked NSE JSON payload) |
| 3 | `tests/test_advanced_backtest_and_comparison.py` | Blueprint (89) | Included (phase7-governance-and-forecast) | Isolated from prod-DB list: tmp_path DB seeded with 2022/2024-2025 verified bars (20 equities + NIFTY 50 TRI) + patched DATABASE_PATH |
| 4 | `tests/test_api_nan_handling.py` | Blueprint (89) | Included (phase3-validation) | Isolated from exclusion list: temp DBs (60-symbol screener/TATAPOWER + 2-symbol NaN/Inf) + patched DATABASE_PATH |
| 5 | `tests/test_backend_enhancements.py` | Blueprint (89) | Excluded | Legacy DP/WAL/auto-close expectations (15.34 vs 23.60 DP fee, 30000 vs 10000 WAL); requires contract reconciliation |
| 6 | `tests/test_backend_reliability.py` | Blueprint (89) | Included (fast-1) | Isolated from exclusion list: temp DB for UniverseIngestionManager + 1,050-symbol disposable DB for cloud-safe ingestion |
| 7 | `tests/test_cache.py` | Blueprint (89) | Included (fast-2) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 8 | `tests/test_closed_loop_pipeline.py` | Blueprint (89) | Excluded | Legacy unverified NSE/DYNAMIC rows rejected by canonical filter; /internal/export-state reads live data/market_lab.db |
| 9 | `tests/test_composite_screener_pillars.py` | Blueprint (89) | Included (fast-2) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 10 | `tests/test_copilot_adaptive_live.py` | Blueprint (89) | Included (phase3-validation) | Isolated in Batch 1: tests fail-closed UNAVAILABLE_FORECAST_BOUNDS + explicit verified bounds coaching |
| 11 | `tests/test_copilot_distillation_and_quota.py` | Blueprint (89) | Included (fast-2) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 12 | `tests/test_copilot_upgraded.py` | Blueprint (89) | Excluded | Times out (>45s) under MIL_OFFLINE_TEST_MODE=1; outside <45s/60s PR shard budget |
| 13 | `tests/test_corporate_disclosure_audit.py` | Blueprint (89) | Included (fast-2) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 14 | `tests/test_corporate_disclosures_harvester.py` | Blueprint (89) | Included (fast-2) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 15 | `tests/test_durable_jobs_and_streaming.py` | Blueprint (89) | Included (fast-2) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 16 | `tests/test_durable_state.py` | Blueprint (89) | Included (fast-2) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 17 | `tests/test_dynamic_ingestion.py` | Blueprint (89) | Excluded | Requires 50-constituent NIFTY 50 warehouse state + live `UniverseIngestionManager` (`TATAPOWER`/`CANBK` >=240 bars, >=4 quarters, >=2 disclosures) |
| 18 | `tests/test_dynamic_ingestion_api.py` | Blueprint (89) | Included (phase7-flow-pead) | Isolated from exclusion list: temp DB + patched DATABASE_PATH + mocked RSS XML + isolated UniverseIngestionManager |
| 19 | `tests/test_event_study.py` | Blueprint (89) | Included (phase7-flow-pead) | Isolated from exclusion list: fixed synthetic OHLC fixture (high >= close) rejected by invariant validator |
| 20 | `tests/test_execution_engine.py` | Blueprint (89) | Excluded | Legacy pre-Phase-3 fee assertions (98.6 vs 75.42 actual fee engine); requires fee-model reconciliation |
| 21 | `tests/test_external_api_telemetry.py` | Blueprint (89) | Included (fast-2) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 22 | `tests/test_factor_ohlcv_integrity.py` | Blueprint (89) | Included (fast-1) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 23 | `tests/test_fee_engine.py` | Blueprint (89) | Included (fast-1) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 24 | `tests/test_full_spectrum_harvester.py` | Blueprint (89) | Included (phase7-governance-and-forecast) | Isolated from prod-DB list: mock_harvest_db(tmp_path) + patched DATABASE_PATH + canonical RAW_EXCHANGE/final_settled RELIANCE rows |
| 25 | `tests/test_historical_backfill_and_corporate_actions.py` | Blueprint (89) | Included (fast-1) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 26 | `tests/test_log_engine.py` | Blueprint (89) | Included (fast-1) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 27 | `tests/test_maintenance.py` | Blueprint (89) | Included (fast-2) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 28 | `tests/test_microstructure.py` | Blueprint (89) | Included (fast-2) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 29 | `tests/test_migration_0005_and_tamper.py` | Blueprint (89) | Excluded | Audits historical production migration 0005 counts (`>=25` quarantined disclosures, `>=7` invalidated models, `>=40,000` orphan factors) on `data/market_lab.db` |
| 30 | `tests/test_milestone2_1.py` | Blueprint (89) | Included (fast-2) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 31 | `tests/test_milestone2_2.py` | Blueprint (89) | Included (fast-2) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 32 | `tests/test_milestone2_4_reports.py` | Blueprint (89) | Excluded | Asserts exact 2026-10-23 `INFY` disclosure PDF filenames, `CC YoY: +1.5%`, `₹26.00/sh`, and 50/50 breadth from `data/market_lab.db` |
| 33 | `tests/test_milestone_b3_1.py` | Blueprint (89) | Excluded | Asserts `>=480` PRI/TRI sessions across 9 indices (`2024-10-25..2026-10-23`) in `data/market_lab.db` |
| 34 | `tests/test_milestone_b3_2.py` | Blueprint (89) | Excluded | `test_live_database_corporate_actions_integrity` asserts `169–170` corporate actions across `49` symbols and historical `NESTLEIND`/`RELIANCE`/`DRREDDY` events in `data/market_lab.db` |
| 35 | `tests/test_milestone_b3_3.py` | Blueprint (89) | Included (phase3-validation) | Isolated from exclusion list: asserts UNIQUE (symbol, period_end_date) autoindex + migration 0017 dropped redundant indexes |
| 36 | `tests/test_milestone_b4.py` | Blueprint (89) | Excluded | Tests 16–18 assert all `50` NIFTY 50 constituents (`>=400` statements), `50` factor rows across `10` deciles on `2026-05-15`, and `TMPV` recast figures in `data/market_lab.db` |
| 37 | `tests/test_milestone_b4_1.py` | Blueprint (89) | Included (phase3-validation) | Isolated in Batch 1: fixture updated with migration 0018 NOT NULL is_volume_spike_* defaults |
| 38 | `tests/test_milestone_b4_2_screener.py` | Blueprint (89) | Excluded | Asserts `50` NIFTY 50 constituents in `index_membership_history` and historical `INFY`/`SUZLON` PIT warehouse values |
| 39 | `tests/test_milestone_b5_attribution.py` | Blueprint (89) | Excluded | Asserts historical `SUZLON` close `[36.0, 37.5]` on `2026-10-28` and warehouse return decomposition for `INFY`/`TCS`/`SUZLON`/`RELIANCE`/`DRREDDY` |
| 40 | `tests/test_milestone_b5_phase1.py` | Blueprint (89) | Excluded | Asserts `>=25,106` OHLCV rows and exact `fundamental_factors_daily` date counts in `data/market_lab.db` |
| 41 | `tests/test_milestone_b5_phase2.py` | Blueprint (89) | Excluded | Asserts `>1,000` ingested evidence records and historical `NESTLEIND 2026-07-10` ₹5/₹2 dividend rows in `data/market_lab.db` |
| 42 | `tests/test_milestone_b5_phase3.py` | Blueprint (89) | Excluded | Asserts historical `NESTLEIND 2025-08-08` 1:1 bonus, `INFY 2011-01-14`, and `INFY 2026-10-16` IT sector `+3.92%` in `data/market_lab.db` |
| 43 | `tests/test_milestone_b5_phase4.py` | Blueprint (89) | Excluded | Asserts historical `INFY 2026-10-16`/`2026-10-23`/`2026-10-27` warehouse evidence IDs (`EV_MKT_NIFTY_IT_20261016_PRI`, etc.) and scores |
| 44 | `tests/test_milestone_b5_phase5.py` | Blueprint (89) | Excluded | Builds and asserts historical `INFY`, `NESTLEIND`, `SBIN`, and `TMPV` investigation reports from `data/market_lab.db` |
| 45 | `tests/test_milestone_b5_phase6.py` | Blueprint (89) | Excluded | Asserts `>=25,106` OHLCV rows, `>=8,964` `index_daily` rows, and historical `NESTLEIND`/`TMPV` events in `data/market_lab.db` |
| 46 | `tests/test_milestone_b6_3_api.py` | Blueprint (89) | Excluded | Legacy cloud-seed snapshot assertions (4 watchlist items vs 7, >=200 SUZLON bars vs 23 in seed snapshot) |
| 47 | `tests/test_milestone_b7_5_news.py` | Blueprint (89) | Included (phase7-flow-pead) | Isolated from exclusion list: temp DB + patched DATABASE_PATH + mocked RSS fixture (zero live HTTP) |
| 48 | `tests/test_milestone_b7_forecasting.py` | Blueprint (89) | Included (phase7-governance-and-forecast) | Isolated from prod-DB list: TemporaryDirectory DB seeded with verified SUZLON/INFY bars + patched DATABASE_PATH |
| 49 | `tests/test_milestone_b8_backtest.py` | Blueprint (89) | Included (phase7-flow-pead) | Isolated from exclusion list: temp DB seeded with verified EXCHANGE_OFFICIAL/TRI data + current /run & /presets contract |
| 50 | `tests/test_milestone_b9_compounding.py` | Blueprint (89) | Excluded | Requires 5-year 1,250-bar INFY history & 300-row index_membership_history from production warehouse |
| 51 | `tests/test_milz_compression_and_10y_ml.py` | Blueprint (89) | Included (phase3-validation) | Isolated from exclusion list: file-backed tmp_path DB fixture avoiding _AutoCloseConnection across with-blocks |
| 52 | `tests/test_ml_correctness_and_benchmark.py` | Blueprint (89) | Included (phase3-validation) | Isolated from exclusion list: TRI/PRI mixing fixture updated to canonical EXCHANGE_OFFICIAL/final_settled rows |
| 53 | `tests/test_ml_explainability_and_purge.py` | Blueprint (89) | Included (fast-2) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 54 | `tests/test_ml_lifecycle.py` | Blueprint (89) | Included (phase7-governance-and-forecast) | Isolated from prod-DB list: TemporaryDirectory DB seeded with 300-session 5-stock + NIFTY 50 PRI/TRI universe; live-DB SHA check is opt-in (`MIL_VERIFY_LIVE_DB_SHA=1`) |
| 55 | `tests/test_multi_horizon_engine.py` | Blueprint (89) | Included (phase3-validation) | Isolated from exclusion list: multi_horizon_db fixture updated to canonical EXCHANGE_OFFICIAL/final_settled rows |
| 56 | `tests/test_nse_archive_fetcher.py` | Blueprint (89) | Included (fast-1) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 57 | `tests/test_nse_mcp_integration.py` | Blueprint (89) | Included (fast-2) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 58 | `tests/test_offline_governance.py` | Blueprint (89) | Included (phase7-governance-and-forecast) | Isolated from prod-DB list: TemporaryDirectory DB seeded with INFY/RELIANCE/TCS + local data/universe CSVs + socket/urlopen guard |
| 59 | `tests/test_parallelism_and_ml_sentiment.py` | Blueprint (89) | Excluded | Benchmarks live `yfinance` 50-symbol download `<5.0s` SLA and `1,000`-stock warehouse sentiment/screener latency on `data/market_lab.db` |
| 60 | `tests/test_performance_and_portfolio_metrics.py` | Blueprint (89) | Included (fast-2) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 61 | `tests/test_phase0_security_and_routing.py` | Overhaul/New (+16) | Included (fast-1) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 62 | `tests/test_phase10_multimodal_alpha.py` | Blueprint (89) | Included (phase10-multimodal) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 63 | `tests/test_phase11_tr_and_nse_quarterly.py` | Blueprint (89) | Included (phase3-validation) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 64 | `tests/test_phase12_dual_cloud_state.py` | Blueprint (89) | Included (phase3-validation) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 65 | `tests/test_phase1_market_data_truth.py` | Overhaul/New (+16) | Included (phase7-flow-pead) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 66 | `tests/test_phase1_milz_prototype.py` | Overhaul/New (+16) | Included (phase3-validation) | Hermetic MILZ0003 lossless inner-format round-trip & MILZ0002 magic rejection tests (zero real archive access) |
| 67 | `tests/test_phase1_storage_compaction.py` | Overhaul/New (+16) | Included (fast-1) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 68 | `tests/test_phase2_data_truth.py` | Blueprint (89) | Included (fast-1) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 69 | `tests/test_phase2_executable_validation.py` | Overhaul/New (+16) | Included (fast-1) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 70 | `tests/test_phase2_truth_and_corp_actions.py` | Overhaul/New (+16) | Included (fast-1) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 71 | `tests/test_phase3_quant_and_tax.py` | Overhaul/New (+16) | Included (fast-1) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 72 | `tests/test_phase3_security_boundary.py` | Overhaul/New (+16) | Included (fast-1) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 73 | `tests/test_phase3_validation.py` | Blueprint (89) | Included (phase3-validation, phase3-tournament) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 74 | `tests/test_phase4_alpha_v3_and_cpcv.py` | Overhaul/New (+16) | Included (fast-1) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 75 | `tests/test_phase4_execution_and_copilot.py` | Blueprint (89) | Included (fast-2) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 76 | `tests/test_phase4_recovery_and_freshness.py` | Overhaul/New (+16) | Included (phase4-recovery-a1, phase4-recovery-a2, phase4-recovery-b) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 77 | `tests/test_phase5_hardening.py` | Blueprint (89) | Included (fast-1) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 78 | `tests/test_phase6_features.py` | Overhaul/New (+16) | Included (fast-1) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 79 | `tests/test_phase6_ui_endpoints.py` | Blueprint (89) | Included (fast-1) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 80 | `tests/test_phase7_flow_and_pead.py` | Blueprint (89) | Included (phase7-flow-pead, phase7-tournament) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 81 | `tests/test_phase7_soak_and_chaos.py` | Overhaul/New (+16) | Included (phase10-multimodal) | Concurrent read/write SQLite soak, memory-guard eviction, & vendor 429/401 chaos tests |
| 82 | `tests/test_phase8_hmm_and_conformal.py` | Blueprint (89) | Included (fast-2) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 83 | `tests/test_phase9_spillover_and_policy.py` | Blueprint (89) | Included (phase3-validation) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 84 | `tests/test_point_in_time_ttm.py` | Blueprint (89) | Included (fast-1) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 85 | `tests/test_portfolio_backtester.py` | Blueprint (89) | Included (fast-1) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 86 | `tests/test_post_phase7_hotfix.py` | Blueprint (89) | Included (fast-2) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 87 | `tests/test_production_pipeline.py` | Blueprint (89) | Included (phase7-governance-and-forecast) | Isolated from prod-DB list: TemporaryDirectory DB + synthetic CM-UDiFF zip + mocked IndexClient + temp reports_dir (zero real DB/reports writes) |
| 88 | `tests/test_production_truth_and_copilot_integrity.py` | Overhaul/New (+16) | Included (phase10-multimodal) | Isolated tmp_path DB; mocks LLM/yfinance; blocks reasoning leakage, fabricated defaults, bloat, & stale tournament |
| 89 | `tests/test_quant.py` | Blueprint (89) | Included (fast-2) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 90 | `tests/test_rebalance_and_screener_alignment.py` | Blueprint (89) | Included (phase7-governance-and-forecast) | Isolated from prod-DB list: tmp_path DB seeded with 20 active equities + Z_EJECT_TEST ending 2026-11-06 |
| 91 | `tests/test_sse_ingestion_stream.py` | Blueprint (89) | Included (fast-2) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 92 | `tests/test_storage.py` | Blueprint (89) | Included (fast-2) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 93 | `tests/test_study_disposable_compaction.py` | Overhaul/New (+16) | Included (fast-2) | Hermetic tests for length-prefixed typed multiset row hash, query-plan contract evaluator, and disposable SQLite compaction dry-run (`idx_cd_id` preserved, zero real DB access) |
| 94 | `tests/test_symbol_resolver.py` | Blueprint (89) | Included (fast-2) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 95 | `tests/test_synthetic_data_quarantine.py` | Blueprint (89) | Included (fast-1) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 96 | `tests/test_tearsheet_coalescing.py` | Blueprint (89) | Included (fast-2) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 97 | `tests/test_telegram_bot.py` | Blueprint (89) | Included (fast-2) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 98 | `tests/test_temporal_guard.py` | Blueprint (89) | Included (fast-2) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 99 | `tests/test_tradebook_engine.py` | Blueprint (89) | Included (fast-2) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 100 | `tests/test_truth_invariants.py` | Blueprint (89) | Included (phase7-governance-and-forecast) | Isolated from prod-DB list: TemporaryDirectory DB seeded with 150 verified TCS bars (zero real DB access) |
| 101 | `tests/test_v8_engine_upgrade.py` | Blueprint (89) | Excluded | Mutates `paper_alpha_2` in `data/market_lab.db` and asserts `1,000+` universe expansion and `>=200,000` OHLCV bars |
| 102 | `tests/test_validation.py` | Blueprint (89) | Included (fast-2) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 103 | `tests/test_vectorized_factor_suite.py` | Blueprint (89) | Included (fast-2) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 104 | `tests/test_volatility_engine.py` | Blueprint (89) | Included (fast-2) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
| 105 | `tests/test_web_push_sync.py` | Blueprint (89) | Included (fast-2) | Isolated tmp_path/in-memory DB; zero network/live DB dependency |
