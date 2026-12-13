# MIL Overhaul Progress Ledger (Phase 0–7 & Defect Registry)

**Updated:** `2026-12-13` (Local `HEAD`: `3303763`, uncommitted working tree)
**Baseline Reconciliation (Read-Only):**
- `data/market_lab.db`: `608 MiB` (`PRAGMA integrity_check = ok`, `0` FK violations, `PRAGMA user_version = 25`), `687,745` OHLCV rows (`2024-11-28..2026-12-11`), `1,138 / 1,153` active EQ live-analytics on `2026-12-11` (`1,144` latest-available), `9,716` strict research rows (`2026-11-20`), `NIFTY 50 TRI` ending `2026-10-23`, SHA-256 `7de5ed626202b1596482c06998b656b1233b542ab633f5864055f32542986cbe`. *(Note: The enhancement blueprint's `3.46 GB` baseline reflects an earlier pre-compaction DB; `608 MiB` is the current hot SQLite footprint above the `380 MB` target.)*
- `data/archive/bhavcopy_15y.milz`: `69 MiB` (`35–42 MB` target & lossless reconciliation remain open).
- `data/cloud_seed_snapshot.json.gz`: `1.5 MiB` (meets `< 4.5 MB` size target; current checked-in SHA-256 `38c923ca37f43940c024bad356e9e044b6894afbc6ebf771664afcf5690d3191`, schema `24` / data through `2026-11-20` generated `2026-12-08`, differing from the pre-`3303763` `acb055...` hash; stays stale until authorized Part A regen).
- **Registry Scope Note:** `MIL_COMPLETE_ENHANCEMENT_AND_OPTIMIZATION_REPORT.md` Section 2 heading states `48 verified defects` and `C-01 to C-20`, while Section 2.1–2.3 only itemizes `41` defects (`A-01..A-14` = 14, `B-01..B-14` = 14, `C-01..C-13` = 13). IDs `C-14..C-20` were never defined in the source report's registry; remaining non-defect roadmap items (e.g., Phase 6 new features, Phase 7 soak/E2E) are tracked in Section 1 above. No aggregate completion percentage is claimed.

---

## 1. Roadmap Phase 0–7 Status

| Phase | Local / Isolated Status | Live / Production Status | Evidence |
| :--- | :--- | :--- | :--- |
| **Phase 0** — Security, routing, concurrency | **Partial** (local auth/session/DB-close/route-shadowing fixed) | **Live Unverified** | `test_phase0_security_and_routing.py`, `test_phase3_security_boundary.py`, `test_bff_auth_session_lifecycle_cookies_and_logout` |
| **Phase 1** — Storage compaction & archive | **Partial** (`1.5 MiB` snapshot compacted & fail-closed; `market_lab.db` `608 MiB` > `380 MB`, `bhavcopy_15y.milz` `69 MiB`) | **Gated** | `test_phase1_storage_compaction.py`, `test_phase12_dual_cloud_state.py`, `ls -lh data/` |
| **Phase 2** — Acquisition & data truth | **Partial** (504-session dry run `458,596` recoverable, disposable 27-session/32-TRI/CA proof, PIT screener/tearsheet cutoffs, EOD freshness gate) | **Gated** (Part A backfill + EOD durable store pending) | `b2_coverage_gap_manifest.json`, `b2_disposable_backfill_proof.json`, `b2_full_504_dry_run.json`, `test_workstream_b_g_pit_fundamentals_and_watchlist_coverage` |
| **Phase 3** — Quant math, fees, backtests | **Partial** (executable-return, `T+1` open execution without Day-`t` NAV leak, Sortino/fee/DP fixes; `conformal_cones` & legacy `backtest_engine.py` remain partial) | **Live Unverified** | `test_fee_engine.py`, `test_portfolio_backtester.py`, `test_phase2_executable_validation.py`, `test_workstream_c04_jobs_and_a09_backtest_t1_nav_and_performance` |
| **Phase 4** — Unified ML & artifact handoff | **Partial** (train/serve/warm-up/CA/PIT-sentiment parity, `train_and_package_champions.py` preflight `RUNTIME_FAULT` vs `NOT_PROMOTED` + `List[Dict]` current-run champion binding, hardened `/internal/sync-champion-artifacts` mock pass; clean snapshot yields `NOT_PROMOTED`) | **Not Ready / Gated** | `test_ml_train_serve_parity_artifact_roundtrip_and_fail_closed_gates`, `test_workstream_c_train_and_package_champions_and_d_intents`, `test_workstream_c_preflight_exception_and_eod_partial_chunk_failure`, clean-runner CLI (`NOT_PROMOTED`) |
| **Phase 5** — Frontend optimization & shell | **Partial** (`Lock session` in header across all 4 routes, backtest date inputs, provenance/coverage badges, `tsc` + `next build` pass; broad CWV/a11y/Playwright E2E gates open) | **Live Unverified** | `Navbar.tsx`, `page.tsx`, `backtest/page.tsx`, `stocks/[symbol]/page.tsx`, `CopilotDrawer.tsx`, `npm run build` |
| **Phase 6** — New product features | **Partial** (backend APIs in `src/api/routes_features.py`, `sw.js`, & `backtest/page.tsx` date controls; remaining UI rollout & `<900ms` p95 Copilot DAG open) | **Live Unverified** | `test_phase6_features.py`, `test_phase6_ui_endpoints.py`, `src/api/routes_features.py` |
| **Phase 7** — CI/CD & release gates | **Partial** (31-file CI suite + invariants + frontend build pass locally; `ci.yml` Node/Next.js build before BFF test; blueprint target `58+` files / `< 60s` + soak/Playwright E2E open) | **Pending Push / Live Actions** | `.github/workflows/ci.yml`, `scripts/check_code_invariants.py` |

---

## 2. Itemized Defect Registry (`A-01..A-14`, `B-01..B-14`, `C-01..C-13`)

### Category A — Data Accuracy, Provenance & Quantitative Math (`A-01`..`A-14`)
| ID | Status | Code Locations & Proven Checks | Remaining Checks |
| :--- | :--- | :--- | :--- |
| **A-01** | **Done (Local)** | `src/quant/factor_calculator.py`, `scripts/recompute_total_return_factors.py`, `test_historical_backfill_and_corporate_actions.py`, `test_phase2_truth_and_corp_actions.py`, `b2_disposable_backfill_proof.json`. | Live `market_lab.db` factor recompute after Part A. |
| **A-02** | **Partial** | `src/data/price_policy.py`, `test_phase1_market_data_truth.py`. | Production `market_lab.db` Part A backfill & disclosure provenance cleanup. |
| **A-03** | **Partial** | `src/quant/screener.py`, `src/api/routes_market.py`, `src/quant/factor_calculator.py` (`_propagate_pit_fundamentals` overwrites leaked/imputed values with `fa.`-qualified `filing_date`/`publication_date`/`published_at <= trading_date`, fails closed without `period_end_date` fallback when absent, & enforces `is_sector_imputed = 0`; tested on both schemas + post-period-end pre-filing date in `test_workstream_a03_factor_pit_a07_corwin_schultz_and_a10_adj_close_forecast`). | Live `market_lab.db` `quant_factors_daily` historical recompute after Part A. |
| **A-04** | **Done (Local)** | `src/quant/ml_trainer.py`, `test_extract_training_dataset_matches_predict_for_symbol_feature_vector_and_promotion_artifact_gate`. | None locally. |
| **A-05** | **Partial** | `src/quant/ml_trainer.py`, `.github/workflows/cloud_ml_tournament.yml`, `scripts/train_and_package_champions.py`. | Live champion artifact generation (blocked on `NOT_PROMOTED` data coverage). |
| **A-06** | **Partial** | `src/quant/ml_trainer.py` (market-session labels, `NIFTY 50 TRI`, 15:30 IST PIT sentiment, `ml_trial_ledger` `0025`, `>= 21` warm-up; `test_phase4_recovery_and_freshness.py`). | Inner-fold purging in `CalibratedClassifierCV` / `StratifiedKFold`, `alpha_v3_multimodal.py` `ffill().bfill()` / 252d HMM / spillover audit. |
| **A-07** | **Done (Local)** | `src/quant/microstructure.py` (invalid/non-positive/inverted bars masked to `NaN`; validated against hand-computed Corwin-Schultz reference, warm-up `min_periods=5`, bounds `[0.0, 0.10]`, index alignment in `test_workstream_a03_factor_pit_a07_corwin_schultz_and_a10_adj_close_forecast`). | None locally. |
| **A-08** | **Partial** | `src/quant/conformal_cones.py`, `src/quant/policy_optimizer.py`, `test_phase9_spillover_and_policy.py`. | Session-level conformal grouping & `HOLD_CASH` live calibration after Part A. |
| **A-09** | **Partial** | `src/quant/portfolio_backtester.py` (`load_ca_split_map`, `apply_ex_date_corporate_action`) & `src/quant/backtest_engine.py` (no close/stale fallback on missing `T+1` open or `ex_date` ref price, `SPLIT`/`BONUS` share adjustments + reverse-split cash-in-lieu + multi-CA per `ex_date`, fail-closed CA lookup & malformed/nonpositive multiplier guard, fail-closed unresolved fractional entitlement, `T+1` open queued after Day-`t` EOD NAV), `src/quant/performance.py` (`test_workstream_c04_jobs_and_a09_backtest_t1_nav_and_performance`, `test_workstream_a09_missing_open_ca_both_engines_and_c05_fail_closed`, `test_workstream_a03_factor_pit_a07_corwin_schultz_and_a10_adj_close_forecast`, `test_workstream_a09_engines_fail_closed_on_missing_ca_ref_price_and_malformed_multiplier`). | Cash dividend reinvestment & long-horizon backtest NAV reconciliation. |
| **A-10** | **Partial** | `src/quant/calendar.py` (`2026-11-08` Muhurat special session), `src/quant/forecasting.py` (uses `COALESCE(adj_close, close)`, removed destructive `>35%` raw rescaling; `test_workstream_a03_factor_pit_a07_corwin_schultz_and_a10_adj_close_forecast`). | Pre-Nov 2024 holiday table & GARCH Ito drift audit. |
| **A-11** | **Done (Local)** | `src/portfolio/fee_engine.py`, `tradebook_engine.py`, `ttm_builder.py`, `test_fee_engine.py`, `test_tradebook_engine.py`, `test_point_in_time_ttm.py`. | None locally. |
| **A-12** | **Partial** | `src/reporting/company_tearsheet.py`, `test_workstream_f_tearsheet_provenance_and_j_e2e_cockpit_flow`. | `attribution_engine.py` beta double-count & `event_study.py` status/CLM variance audit. |
| **A-13** | **Partial** | `src/data/nse_archive_fetcher.py`, `src/data/index_client.py` (`b2_disposable_backfill_proof.json`). | `bhavcopy_harvester.py`, `shareholding_patterns` history, & production EOD/TRI backfill. |
| **A-14** | **Partial** | `src/copilot/deliberation.py`, `src/copilot/live_tools.py` (`test_phase4_recovery_and_freshness.py`). | `distiller.py` & `regime_analogs.py` + live LLM provider E2E. |

### Category B — Frontend Functional, State, Rendering & Proxy (`B-01`..`B-14`)
| ID | Status | Code Locations & Proven Checks | Remaining Checks |
| :--- | :--- | :--- | :--- |
| **B-01** | **Done (Local)** | `frontend/src/app/page.tsx`, `frontend/src/lib/api/index.ts`, `test_screener_coverage_preserved_across_paginated_filtered_and_empty_paths`. | None locally. |
| **B-02** | **Partial** | `frontend/src/app/page.tsx`, `frontend/src/components/MacroRibbon.tsx`. | Playwright visual/DOM assertion for Regime popover clipping. |
| **B-03** | **Partial** | `frontend/src/lib/api/index.ts` (method-aware dedupe & abort). | Playwright concurrency spec for simultaneous `GET` + `POST` `/watchlist`. |
| **B-04** | **Done (Local)** | `frontend/src/lib/api/index.ts`, `frontend/src/app/api/auth/*`, `Navbar.tsx`, `test_bff_auth_session_lifecycle_cookies_and_logout`. | Live Render/Vercel `MIL_UI_ACCESS_TOKEN` verification. |
| **B-05** | **Done (Local)** | `frontend/src/components/CopilotDrawer.tsx`, `test_phase4_recovery_and_freshness.py`. | None locally. |
| **B-06** | **Partial** | `frontend/src/app/backtest/page.tsx` (`<input type="date">` controls wired to `startDate`/`endDate`), `frontend/e2e/backtest_dates.spec.ts` added. | Browser E2E run (`@playwright/test` + Chromium not installed locally). |
| **B-07** | **Partial** | `frontend/src/app/portfolio/page.tsx`. | Tab-waterfall & telemetry refresh audit. |
| **B-08** | **Done (Local)** | `frontend/src/lib/api/index.ts`, `stocks/[symbol]/page.tsx`, `ScreenerWorkspace.tsx`. | None locally. |
| **B-09** | **Partial** | `frontend/next.config.mjs`, `frontend/src/hooks/usePlatformEvents.ts`. | Live Vercel proxy timeout & production SSE verification. |
| **B-10** | **Partial** | `frontend/public/sw.js`, `frontend/src/lib/pushNotifications.ts`. | Automated Playwright PWA/SW & back-button stack test. |
| **B-11** | **Partial** | `frontend/src/components/ScreenerWorkspace.tsx`. | 60fps main-thread sort/scroll profiling gate. |
| **B-12** | **Partial** | `frontend/src/components/StockChart.tsx`, `BacktestChart.tsx` (fixed `useEffect` `benchmarkLabel` dependency warning; `next build` passes with 0 ESLint warnings). | `IChartApi` leak & 120Hz pointer profiling gate in browser. |
| **B-13** | **Partial** | `frontend/src/app/layout.tsx`, `next build` (`87.6 kB` shared First Load JS). | Dead component cleanup & dynamic-import slimming. |
| **B-14** | **Partial** | `frontend/src/components/Navbar.tsx`, `frontend/src/app/page.tsx`, `frontend/src/components/portfolio/CapitalSeedModal.tsx` (`15 bps + ₹23.60 DP fee` copy aligned to FeeEngine). | Full WCAG + Playwright `e2e/cockpit.spec.ts` run. |

### Category C — Backend API, Concurrency, Storage, Security & CI (`C-01`..`C-13`)
| ID | Status | Code Locations & Proven Checks | Remaining Checks |
| :--- | :--- | :--- | :--- |
| **C-01** | **Partial** | `src/storage/database.py` (`_AutoCloseConnection` closes `with db.get_connection() as conn:` on exit), `src/api/utils.py` (`get_write_db_connection` -> `write_transaction()`), `routes_jobs.py`, `workers/runner.py`, `routes_features.py`, `routes_market.py`, `routes_internal.py`, `news_daemon.py`, and `catalyst_engine.py` routed through `write_transaction()` (`_write_lock`). | Audit remaining batch `conn.commit()` callers in `src/quant/` (`factor_calculator.py`, `ml_trainer.py`, `execution_engine.py`, `universe_maintenance.py`, `fundamental_engine.py`, `rebalance_engine.py`). |
| **C-02** | **Done (Local)** | `src/api/main.py`, `src/api/routes_backtest.py`, `test_backtest_compare_uses_canonical_research_filter_and_inspector_honesty`. | None locally. |
| **C-03** | **Done (Local)** | `.github/workflows/cloud_ml_tournament.yml`, `scripts/train_and_package_champions.py`. | Clean GitHub Actions dispatch once data ready. |
| **C-04** | **Partial** | `src/api/routes_jobs.py` (`api_utils.DATABASE_PATH`, active-only `idempotency_key`), `src/api/main.py` (`DurableJobWorker` lifespan start/join), `src/api/routes_stream.py` (`api_utils.DATABASE_PATH`), `frontend/src/hooks/useJobStream.ts` (`STATE_CHANGE`/`TERMINAL` + nested `payload`), `test_workstream_c04_worker_lifespan_sse_terminal_and_ml_preflight_insufficient_data`. | Live Render worker execution & browser SSE E2E verification. |
| **C-05** | **Partial** | `src/api/routes_internal.py` (single-request atomic `write_transaction`, HTTP `500` fail-closed, `EXCHANGE_OFFICIAL` `final_settled` precedence), `scripts/cloud_worker.py` (per-chunk commits with `partial_sync`/`chunks_succeeded` tracking; blocks snapshot export on any chunk failure; idempotent retry in `test_workstream_c_preflight_exception_and_eod_partial_chunk_failure`). | Live EOD `/internal/sync` verification & durable runtime snapshot persistence. |
| **C-06** | **Done (Local)** | `src/api/routes_internal.py` (rate-limiter eviction & bounded export/payload limits). | Live Render memory profiling. |
| **C-07** | **Partial** | `src/api/routes_market.py`, `src/api/main.py`. | Tearsheet N+1 consolidation & async `yfinance`/RSS offload. |
| **C-08** | **Done (Local)** | `src/tasks/daemon.py`, `telegram_bot.py`, `web_push.py` isolated from `data/market_lab.db` in tests. | Live daemon scheduling verification. |
| **C-09** | **Partial** | `src/storage/durable_state.py` (`ml_trial_ledger` `0025` in `MUTABLE_USER_TABLES`, `test_phase12_dual_cloud_state.py`). | Durable EOD snapshot runtime store & shutdown `flush_sync()` verification. |
| **C-10** | **Done (Local)** | `src/core/log_engine.py`, `src/storage/cache.py`, `test_log_engine.py`, `test_copilot_distillation_and_quota.py`. | None locally. |
| **C-11** | **Done (Local)** | `src/api/security.py`, `src/api/routes_internal.py` (`MIL_ARTIFACT_SYNC_SECRET` fail-closed), `test_phase3_security_boundary.py`. | Live Render secret rotation & `render.yaml` deploy. |
| **C-12** | **Partial** | `data/cloud_seed_snapshot.json.gz` (`1.5 MiB`), `test_phase1_storage_compaction.py`. | Hot `market_lab.db` (`608 MiB` -> `< 380 MB`) & `bhavcopy_15y.milz` (`69 MiB`) compaction. |
| **C-13** | **Partial** | `.github/workflows/ci.yml` (`31` test files with Node/Next.js build in `backend-quality` for BFF lifecycle test), `scripts/train_and_package_champions.py` (per-horizon trainability preflight), `tests/conftest.py`, `scripts/check_code_invariants.py`. | Expand CI to `58+` test files / `< 60s` + Playwright E2E + soak tests; verify GitHub Actions run after push. |
