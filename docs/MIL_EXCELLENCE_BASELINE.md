# Market Intelligence Lab — Excellence Baseline (Phase 0)

**Generated:** 2026-12-06  
**Scope:** Read-only code, schema, test, and deployment baseline prior to Phase 1–6 remediation. Zero production data modified.

---

## 1. Environment, Commit & Deployment Baseline

| Dimension | Observed Baseline |
|---|---|
| **Git Commit (`HEAD`)** | `e9571adaf883e00d178bfd48e4e16d9143789d7e` (`main`) |
| **Working Tree (`git status -s`)** | `?? docs/MIL_EXCELLENCE_EXECUTION_PLAN.md` (clean tracked tree) |
| **Python Runtime** | Local `.venv`: `Python 3.13.18` · Render (`render.yaml:11`): `3.13.0` · CI (`.github/workflows/ci.yml:27`): `3.13` |
| **Node / npm Runtime** | Local: `Node v22.14.0` / `npm 10.9.2` · CI (`.github/workflows/ci.yml:58`): Node `20` |
| **Backend Entrypoint (Cloud)** | `render.yaml:6` — `uvicorn src.api.main:app --host 0.0.0.0 --port $PORT --workers 1 --timeout-keep-alive 75 --limit-concurrency 64 --backlog 128` (`plan: free`, `CLOUD_LIGHTWEIGHT_MODE=true`, `ENABLE_EMBEDDED_SCHEDULER=false`, health check `/api/v1/health`) |
| **Backend Entrypoint (Local)** | `scripts/start_backend.sh:41` & `scripts/start_platform.sh:146` (bind `0.0.0.0`) |
| **Frontend Entrypoint** | `frontend/package.json` (`next 14.2.35`, `react ^18`, `lightweight-charts ^5.2.1`), `frontend/next.config.mjs` (rewrites `/api/v1/:path*` to `BACKEND_API_URL \|\| http://127.0.0.1:8000`) |
| **CI / Scheduled Workflows** | `.github/workflows/ci.yml` (`backend-quality` + `frontend-quality`), `cloud_eod_sync.yml`, `cloud_ml_tournament.yml`, `cloud_news_radar.yml`, `render_keepalive.yml` |
| **Local Production DB** | `data/market_lab.db` (607 MB, gitignored — **not modified**) |

---

## 2. Component Map & Critical Path Traces

### Path A: Provider -> Raw Observation -> Normalized OHLCV -> Factors/Features -> Screener/Forecast/Backtest -> API -> UI
1. **Providers & Ingestion Writers (`ohlcv_daily`)**:
   - **Exchange Bhavcopy / Backfill**: `src/data/bhavcopy_harvester.py:278-303`, `src/data/historical_backfill.py:344-371, 546-572`, `src/storage/database.py:619-651` (`upsert_ohlcv_daily`).
   - **Yahoo Finance Live / Expander / Daemon**: `src/pipeline/universe_ingestion.py:69-161, 268-308`, `src/data/universe_expander.py:347-464, 702-770, 877-985`, `src/tasks/universe_daemon.py:122-241`.
   - **Yahoo Finance Backfill / Scrubber / Dynamic API Sync**: `src/data/full_spectrum_harvester.py:444, 520-579`, `src/data/database_scrubber.py:252-274`, `src/api/routes_market.py:59-129`.
   - **Internal Sync**: `src/api/routes_internal.py:599-612`.
2. **Factor & Feature Computation**:
   - `src/quant/factor_calculator.py:137-154` (`_compute_symbol_factors_chunk`) -> `quant_factors_daily`.
   - `src/quant/factor_pipeline.py:279-290` (`compute_daily_factors_for_symbol`) -> `quant_factors_daily`.
   - `src/ml/features/builder.py:110-135, 178-204` (`PITFeatureExtractor`).
3. **Downstream Consumers**:
   - **Screener**: `src/quant/screener.py:414-489` -> `GET /screener` (`src/api/main.py:554-555`) -> `frontend/src/components/ScreenerWorkspace.tsx` (`/`).
   - **Backtest**: `src/quant/backtest_engine.py:60-68, 193-200` & `src/quant/portfolio_backtester.py:85-92, 344-349` -> `routes_backtest.py` / `routes_market.py` -> `frontend/src/app/backtest/page.tsx`.
   - **ML Tournament & Forecast**: **Split-brain** between `src/ml/training/tournament.py` (called by `src/workers/dispatcher.py:140-190`) and `src/quant/ml_trainer.py` (`WalkForwardMLTrainer`, called by `src/api/main.py:1334-1364` and `src/tasks/universe_daemon.py:32, 66, 300`).

### Path B: Point-in-Time Fundamentals & Corporate Actions -> Features & Labels
- `financial_statements_quarterly` / `fundamental_factors_daily` / `corporate_actions` / `corporate_action_adjustments` are stored in SQLite (`src/storage/schema.sql`, `migrations.py`).
- **Confirmed gap**: `src/data/full_spectrum_harvester.py:621-702` (`populate_missing_fundamentals`) writes `yfinance` `.info` ratios directly into `quant_factors_daily` and `fundamental_factors_daily` without `available_at` or `CONSERVATIVE_REGULATORY_LAG`.
- **Confirmed gap**: `WalkForwardMLTrainer.enrich_flow_and_pead_features` (`src/quant/ml_trainer.py:398-401`) queries `financial_statements_quarterly` without `available_at` and hardcodes `'OBSERVED_TIMESTAMP' as pit_provenance`.
- **Confirmed gap**: `MaturedForwardLabelBuilder.build_labels` (`src/ml/labels/builder.py:78-83, 185`) and `WalkForwardMLTrainer.extract_training_dataset` (`src/quant/ml_trainer.py:198-200, 302, 323-324`) compute forward returns from **raw `close`**, not `adj_close` or `corporate_action_adjustments`. `MaturedForwardLabelBuilder` does properly separate `NIFTY 50` `TRI` from `PRI` (`src/ml/labels/builder.py:89-111, 149-165`), whereas `WalkForwardMLTrainer` subtracts cross-sectional median return instead of `NIFTY 50 TRI` (`ml_trainer.py:234-235, 325-326`).

### Path C: Browser -> Next Route Handler / Rewrite -> FastAPI Auth -> State Mutation
- Browser calls in `frontend/src/lib/api/index.ts` use `getApiBase()` (`"/api/v1"` via `frontend/next.config.mjs:10-18` rewrite, no header injection), Next.js BFF routes (`/api/portfolio/*`, `/api/copilot/*`, `/api/push/*` via `frontend/src/lib/server/bffProxy.ts`), OR direct Render URLs via `getDirectBackendApiBase()` (`frontend/src/lib/api/index.ts:11-24`, used by `CopilotDrawer.tsx:934-935, 1104-1105`).
- `bffProxy.ts:69-75` injects server-side `X-API-Key` (`process.env.MIL_API_KEY`). However, when `MIL_UI_ACCESS_TOKEN` is unset, `bffProxy.ts:48-67` permits any same-origin browser request to execute `MIL_API_KEY`-authorized portfolio/tradebook/push mutations.
- `frontend/src/lib/api/index.ts:44` and `frontend/src/lib/pushNotifications.ts:228` read `NEXT_PUBLIC_MIL_UI_ACCESS_TOKEN` client-side, shipping it in the browser bundle if configured.

### Path D: Cloud Snapshot & Durable User State -> Startup Hydration -> User-Visible Freshness
- On startup, `src/api/main.py:178-224` (`lifespan`) launches `MIL-CloudHydration` calling `hydrate_initial_cloud_database(DATABASE_PATH)` (`src/storage/hydration.py:511-631`).
- If `securities_master` is empty, `hydrate_from_snapshot` unpacks `data/cloud_seed_snapshot.json.gz` (27 tables, 5.2 MB, `ohlcv_daily` max `trading_date = 2026-12-01`, `screener_latest_mv` `updated_at = 2026-12-05`). Note: this committed public snapshot also contains `user_watchlists`, `portfolio_accounts`, `portfolio_positions`, `portfolio_orders`, and `telegram_config`.
- `DurableStateManager.restore_on_startup()` (`src/storage/durable_state.py:542-607`) restores 19 `MUTABLE_USER_TABLES` + `master_tradebook.enc` from `AzureBlobClient` / `GitHubRepoStateClient`.
- **Confirmed env-var mismatch**: `render.yaml:48-50` configures `GITHUB_STATE_TOKEN` / `GITHUB_STATE_REPO`, while `GitHubRepoStateClient.__init__` (`durable_state.py:184-185`) reads `MIL_STATE_GITHUB_TOKEN` / `MIL_STATE_GITHUB_REPO`.
- **Confirmed freshness gap**: `/api/v1/health` (`src/api/main.py:360-440`) always returns HTTP 200 `"status": "healthy"` without snapshot metadata, staleness age, or degraded status; UI (`SystemLogsDrawer.tsx:454-515`) fabricates defaults (`"IN_SYNC"`, `1153`) when fields are null.

---

## 3. Confirmed Findings (Critical Issues #1–#5)

| # | Critical Issue | Verdict | Severity | Primary Evidence & Line References |
|---|---|---|---|---|
| **1** | **Price source, basis, settlement & eligibility** | **CONFIRMED (Expanded scope)** | **Critical** | • `src/pipeline/universe_ingestion.py:106-110, 161` & `src/data/full_spectrum_harvester.py:444, 520`: implicit `yfinance` `auto_adjust=True` while omitting `price_basis` (DB defaults to `'RAW_EXCHANGE'`), and marking rows `data_status='final_settled'`, `is_eligible_for_* = 1`.<br>• `src/data/full_spectrum_harvester.py:565-579`: `ON CONFLICT` updates OHLCV/provenance but **omits** `is_synthetic`, `is_eligible_for_*`, `price_basis`.<br>• `src/data/universe_expander.py:414-464, 702-770, 877-985` & `src/tasks/universe_daemon.py:122-241`: label `yfinance` bars as `source='exchange_eod'`, `provenance_class='EXCHANGE_OFFICIAL'`, `data_status='final_settled'`, and `ON CONFLICT` never resets `source`/`provenance_class`/`is_synthetic`.<br>• Downstream readers (`factor_calculator.py`, `factor_pipeline.py`, `screener.py`, `backtest_engine.py`, `portfolio_backtester.py`, `ml/labels/builder.py`) do not enforce `listing_date <= trading_date <= delisting_date` or `corporate_actions` adjustment consistently. |
| **2** | **Model evaluation metric validity & split-brain** | **CONFIRMED** | **Critical** | • `src/ml/training/tournament.py:100-118, 533-547, 697-711`: aggregates overlapping 20-session forward returns per `trading_date` and annualizes with `np.sqrt(252 / 20)`.<br>• `src/quant/ml_trainer.py:1138, 1377, 1508`: pools overlapping `test_rets` and scales by `sqrt(252 / horizon_days)`.<br>• `compute_newey_west_hac_dsr` (`src/ml/validation/purged_cpcv.py:49`) has **zero callers** in `src/`.<br>• Promotion gates (`tournament.py:360-362, 566-605, 730-770`, `ml/registry/manager.py:228`, `ml_trainer.py:638-649`) use overlapping Sharpe/IC without executable portfolio simulation or DSR/HAC-DSR.<br>• Split-brain: `dispatcher.py` runs `src/ml/training/tournament.py` (`model_registry`), while `main.py` & `universe_daemon.py` run `WalkForwardMLTrainer` (`ml_training_runs` + `tournament_summary.json`). |
| **3** | **Browser-visible credentials & API auth boundary** | **CONFIRMED** | **High** | • `frontend/src/lib/api/index.ts:44` & `frontend/src/lib/pushNotifications.ts:228`: read `NEXT_PUBLIC_MIL_UI_ACCESS_TOKEN` in browser bundle.<br>• `frontend/src/components/CopilotDrawer.tsx:934-935, 1104-1105`: bypass BFF via `getDirectBackendApiBase()`.<br>• `frontend/src/lib/server/bffProxy.ts:48-67`: when `MIL_UI_ACCESS_TOKEN` is unset, `sameOrigin` alone authorizes `MIL_API_KEY`-backed portfolio/tradebook/push mutations.<br>• Unauthenticated backend POSTs: `POST /api/v1/backtest/legacy` (`routes_market.py:1446-1448`, writes DB), `POST /api/v1/backtest/analytics` (`routes_features.py:243-244`), `POST /api/v1/system/client-logs` (`main.py:1550-1552`).<br>• Unauthenticated user/portfolio GETs (`watchlist`, `portfolio/{summary,positions,orders}`, `alerts`, `screener/presets`, `jobs/{id}`) and inconsistent `getUiAuthHeaders()` usage across `frontend/src/lib/api/index.ts`. |
| **4** | **Cloud data freshness & recovery** | **CONFIRMED** | **High** | • `render.yaml:48-50` defines `GITHUB_STATE_TOKEN`/`GITHUB_STATE_REPO`, while `src/storage/durable_state.py:184-185` reads `MIL_STATE_GITHUB_TOKEN`/`MIL_STATE_GITHUB_REPO` (silent `is_configured=False` mismatch).<br>• `data/cloud_seed_snapshot.json.gz` lacks metadata/schema version/checksum and bundles user/portfolio/telegram tables in a public committed file.<br>• `src/storage/hydration.py:397-415`: `tournament_summary` / `macro_telemetry` restore block is dead code for streamable snapshots; `verify_model_deployments` (`lines 473-508`) nulls out `active_model_id` on Render because `*.joblib`/`*.pkl` are gitignored.<br>• `GET /api/v1/health` (`src/api/main.py:360-440`) always returns `"healthy"` without snapshot freshness/staleness age; `SystemLogsDrawer.tsx:454-515` substitutes fabricated defaults (`"IN_SYNC"`, `1153`). |
| **5** | **Product focus & stale documentation** | **CONFIRMED** | **Medium** | • Root `README.md` (46 lines) describes only Milestone 1; `frontend/README.md` (37 lines) is `create-next-app` boilerplate.<br>• `docs/` contains 11 phase execution reports claiming historical passes that conflict with Issues #1–#4.<br>• Primary workflow (`/`, `/stocks/[symbol]`, `/portfolio`, `/backtest`) lacks explicit staleness/provenance/observation-vs-estimate separation in key cockpit headers. |

---

## 4. ADR & Historical Report Reconciliation

| ADR | Requirement | Current State |
|---|---|---|
| **ADR-0001** | Default `127.0.0.1` bind (`MIL_BIND_HOST`); strict local CORS + `X-MIL-API-Key` | `MIL_BIND_HOST` is unimplemented (`start_backend.sh:41`, `start_platform.sh:146`, `render.yaml:6` bind `0.0.0.0`). CORS allows Vercel preview regex. Unauthenticated POSTs exist (`/backtest/legacy`, `/backtest/analytics`, `/system/client-logs`). |
| **ADR-0002** | Exchange data attribution, `source_id`, `observed_at`, `freshness_status` | **Violated**: `yfinance` rows labeled `exchange_eod` / `EXCHANGE_OFFICIAL` / `final_settled`. |
| **ADR-0003** | Immutable raw OHLC in `ohlcv_daily`; dynamic/versioned CA adjustment | **Violated**: `auto_adjust=True` vendor data written into `ohlcv_daily` with `price_basis='RAW_EXCHANGE'`; readers use raw `close` without `corporate_actions`. |
| **ADR-0004** | Official `NIFTY 50 TRI` primary benchmark | **Partially compliant**: `MaturedForwardLabelBuilder` enforces `NIFTY 50 TRI` separation, but `WalkForwardMLTrainer` uses cross-sectional median subtraction. |
| **ADR-0005** | 180 NSE mainboard universe with `listed_from <= date <= delisted_at` | **Partially compliant**: `securities_master` tracks `listing_date`/`delisting_date`, but factor/screener/backtest/label SQL readers do not enforce bounds. |
| **ADR-0006** | `available_at <= as_of_date`, regulatory lag, no mixed standalone/consolidated | **Violated in places**: `full_spectrum_harvester.populate_missing_fundamentals` & `WalkForwardMLTrainer.enrich_flow_and_pead_features` bypass `available_at`. |
| **ADR-0008 / 0009** | 20-session excess return over TRI, matured labels, `t+1` open + statutory costs | **Split**: `MaturedForwardLabelBuilder` enforces maturity; `WalkForwardMLTrainer` & `walk_forward_tournament.py` lack `target_date` maturity checks; tournament Sharpe uses overlapping 20-day means * `sqrt(252/20)`. |
| **ADR-0010 / 0011** | Offline core (`MIL_OFFLINE_TEST_MODE`), read-only `GET` (`mode=ro`) | **Compliant** in core CI suite (`131 passed` offline; static AST invariants pass). |
| **ADR-0012** | Backup before rewrite; quarantine flags preserved | **Violated**: `ON CONFLICT` in backfill/expander/daemon/scrubber fails to maintain `is_synthetic` / `is_eligible_*` / provenance safely. |

---

## 5. Test & CI Inventory (`tests/*.py`)

- **Total Python test files**: **96** (`conftest.py` + **95** test modules).
  - **25 modules in `.github/workflows/ci.yml`** (verified passing: `131 passed` under `MIL_OFFLINE_TEST_MODE=1`).
  - **53 other potentially hermetic modules** (not wired into CI, e.g., `test_durable_state.py`, `test_temporal_guard.py`, `test_truth_invariants.py`, `test_offline_governance.py`).
  - **17 legacy / live-DB / network modules** (13 require pre-populated `data/market_lab.db`, 3 require live network/server, 1 requires both).
- **Critical Coverage Gaps**:
  1. No CI test verifies `yfinance` rows cannot be labeled `final_settled` / `EXCHANGE_OFFICIAL`, or that `ON CONFLICT` upserts reset/quarantine stale flags.
  2. No CI test guards against overlapping 20-session `sqrt(252/20)` Sharpe inflation in `src/ml/training/tournament.py`.
  3. No frontend security check verifies `NEXT_PUBLIC_*` secrets are absent from `.next/static/` or tests BFF CSRF/origin/session auth.
  4. `test_durable_state.py` is excluded from CI; no test validates `render.yaml` vs `durable_state.py` env var names or `/api/v1/health` staleness reporting.
  5. No frontend E2E/smoke test covers the primary research journey or degraded/stale UI states.

---

## 6. Unknowns & Prioritized Risk Register

### Unknowns to Resolve During Phases 1–4
1. Exact row counts in local `data/market_lab.db` broken down by `(source, provenance_class, price_basis, data_status, is_synthetic, is_eligible_*)` — to be measured read-only via the Phase 1 reconciliation command.
2. Whether deployed Render environment sets `MIL_STATE_GITHUB_TOKEN` manually alongside `render.yaml`'s `GITHUB_STATE_TOKEN`.
3. Whether Vercel production currently sets `NEXT_PUBLIC_MIL_UI_ACCESS_TOKEN` or leaves `MIL_UI_ACCESS_TOKEN` unset.

### Prioritized Risk Register
1. **P0 — Misattributed & mixed-basis `ohlcv_daily` prices** (Phase 1): `yfinance` `auto_adjust=True` & `False` rows written as `RAW_EXCHANGE` / `EXCHANGE_OFFICIAL` / `final_settled`, with incomplete `ON CONFLICT` updates.
2. **P0 — Unadjusted corporate-action forward labels & overlapping Sharpe promotion** (Phase 1 & Phase 2): `MaturedForwardLabelBuilder` uses raw `close`; `tournament.py` promotes on overlapping 20-day means * `sqrt(252/20)` with `compute_newey_west_hac_dsr` unused; `ml_trainer.py` & `tournament.py` split-brain.
3. **P0 — Browser/API auth & unauthenticated mutation holes** (Phase 3): `NEXT_PUBLIC_MIL_UI_ACCESS_TOKEN`, BFF same-origin pass-through when token unset, `CopilotDrawer` direct-to-Render bypass, unauthenticated `/backtest/legacy`, `/backtest/analytics`, `/system/client-logs`, and missing rate limits.
4. **P1 — Silent cloud state sync misconfiguration & invisible staleness** (Phase 4): `GITHUB_STATE_TOKEN` vs `MIL_STATE_GITHUB_TOKEN` mismatch, public snapshot containing user/portfolio/telegram rows, no snapshot metadata/staleness in `/api/v1/health`, fabricated UI defaults.
5. **P2 — Stale documentation, duplicate pipelines & unverified test gap** (Phases 5–6): Milestone-1 README, 53 hermetic tests omitted from CI, duplicated ML trainers & factor calculators.
