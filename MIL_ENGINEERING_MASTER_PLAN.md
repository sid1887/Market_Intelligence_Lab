# MIL System Overhaul: Architecture Map, Verified Gaps, and Worker Plan

**Audience:** Gemini Antigravity / Hydrogen (implementation worker); Siddharth (product owner); Codex (reviewer and technical planner).
**Purpose:** Establish one code-grounded plan for making Market Intelligence Lab (MIL) coherent end to end.
**Baseline reviewed:** repository `495c52a` (`fix(phase4): harden CI, Copilot multi-turn/usage/SSE errors & screener_latest_mv coverage`), user-provided ICICIAMC Copilot transcript and screenshots dated 2026-12-08, and repository sources available at this revision.
**Authority:** This document replaces the older root master-plan claims. Existing phase reports are historical evidence, not proof of current production behavior. Revalidate each acceptance gate against the current commit.
**Scope:** Architecture and execution plan. This document itself changes no code, production database, deployment, credentials, or market data.

---

## 0. Worker Start Instructions

1. Read this document, `docs/MARKET_DATA_POLICY.md`, `docs/ML_EVALUATION_SPEC.md`, `docs/MIL_EXCELLENCE_BASELINE.md`, the relevant ADRs, current CI, and the exact caller paths named below before editing.
2. Treat the most recent repository code as authoritative. Older Markdown reports may refer to code, schemas, snapshots, or counts that have since changed.
3. Begin with **Workstream A: deployment and data baseline**, then work in the dependency order in Section 9. Do not jump directly to a UI-only count patch or a forecast display clamp.
4. Keep changes reviewable and grouped by one vertical behavior. Within that behavior, inspect and update the producer, storage contract, consumer, API, UI, operational workflow, and regression tests together where relevant.
5. Use disposable SQLite databases and deterministic fixtures. Never mutate `data/market_lab.db` or `data/cloud_seed_snapshot.json.gz` during investigation. Any future data repair requires a separate read-only manifest, verified backup, explicit reviewed plan, and separate authorization.
6. Do not weaken provenance, eligibility, point-in-time, security, or model-promotion rules to increase counts or make a UI look complete.
7. Do not claim production is fixed based only on local tests, a successful build, or a commit. State separately what is proven in code, in CI, on GitHub Actions, on Vercel, and on Render.
8. Do not begin another numbered feature phase until the current workstream’s end-to-end acceptance gates pass.
9. Avoid sending repeated questions for routine implementation choices. Make reversible choices, record assumptions, and report blockers only when a real user decision is required.
10. Keep worker status reports concise; put detailed evidence in the diff, tests, or a short report. The purpose is to reduce repeated cycles and preserve implementation time.

### Required report format for every workstream

- **Scope completed:** behavior changed and files touched.
- **Evidence:** exact command, test names, CI run or UI/API check, and observed result.
- **Data and deployment impact:** state explicitly whether DB/snapshot/credentials/deployments changed.
- **Acceptance table:** each gate marked pass, fail, or not tested, with evidence.
- **Remaining issues:** exact blocker and next action. Do not use “complete” if required work remains.

---

## 1. Product Mission and Non-Goals

MIL is a personal Indian-equity research and portfolio-analysis system. It should help one user move from company discovery to evidence review, risk understanding, thesis tracking, and later outcome review.

MIL must reliably distinguish:

1. **Observed facts:** exchange or provider observations with source and observed/as-of time.
2. **Deterministic calculations:** factors, returns, fees, ratios, and risk measures reproducible from stored inputs.
3. **Model estimates:** trained outputs with model version, training/evaluation window, calibration, and uncertainty.
4. **LLM explanation:** generated prose grounded in named evidence, with explicit uncertainty and source dates.
5. **Unavailable or stale evidence:** visible as such; never silently replaced with fabricated values.

### Product non-goals for this overhaul

- Do not add new alpha engines, new model families, or new data providers until existing outputs are traceable and tested.
- Do not expand “supported coverage” by accepting mislabeled, adjusted, synthetic, or unverified history.
- Do not represent a research/paper ledger as a brokerage execution system.
- Do not rewrite Git history or rotate unrelated credentials as part of these engineering changes.
- Do not redesign every screen at once. First make the data and research workflow contracts reliable, then improve the shared interaction shell.

---

## 2. Current Architecture Map

This is a functional map of the repository, not a claim that every listed engine is production-ready. A name in the codebase does not mean the feature is wired into the deployed UI or is backed by current data.

### 2.1 Frontend and browser surfaces

| Surface | Main files | Role and current integration |
|---|---|---|
| Main research cockpit | `frontend/src/app/page.tsx`, `ScreenerWorkspace.tsx`, `ScreenerTable.tsx`, `ScreenerScoreCell.tsx`, `SectorHeatmap.tsx` | Loads `/screener` in chunks, virtualizes results, filters/ranks locally, selects a symbol, and opens the inspector. Coverage metadata and row dates must remain consistent through every chunk/cache path. |
| Stock inspection | `frontend/src/components/StockInspector.tsx`, `StockChart.tsx`, `StockQuantilesAndShapPanel.tsx`, `InvestmentMemoCard.tsx`, `QuarterlyFinancialsCard.tsx`, `NewsImpactCard.tsx`, `CausalCatalystFeed.tsx` | Composes price history, technical and fundamental analysis, forecast panels, news/catalysts, filings, and thesis/memo views. The inspector needs a common as-of/provenance contract across sections. |
| Copilot | `GlobalCopilotHost.tsx`, `CopilotDrawer.tsx`, `frontend/src/app/api/copilot/[...path]/route.ts` | Provides one global drawer, sends prompts/history through the BFF, renders SSE/JSON responses and optional ML/regime data. Current in-memory history is not persisted and is not partitioned by symbol. |
| Portfolio | `frontend/src/app/portfolio/page.tsx`, `components/portfolio/*` | Displays account, positions, orders, tax/risk, tradebook, capital, and Trader DNA panels. Must remain separate from actual broker execution. |
| Backtest | `frontend/src/app/backtest/page.tsx`, `BacktestChart.tsx`, `BacktestAnalyticsPanel.tsx`, `BacktestCompareChart.tsx` | Starts/compares research simulations and visualizes returns. Must use the same canonical eligibility, corporate-action, fee, benchmark, and execution contracts as ML evaluation. |
| App shell and authentication | `frontend/src/app/layout.tsx`, `SessionUnlockGate.tsx`, `page.tsx`, `Navbar.tsx` | Root session gate wraps the app and currently owns a fixed bottom-left Lock Session button. Move the control into the shared top-level action area without bypassing session logout behavior. |
| Shared API client and local cache | `frontend/src/lib/api/index.ts`, `api.ts`, `offlineStore.ts`, `store.ts` | Handles API fetches, in-memory/cache/offline behavior, and event propagation. Cache identity must include enough date/version data to prevent stale screener metadata from pairing with refreshed results. |
| BFF and auth proxy | `frontend/src/lib/server/bffProxy.ts`, `frontend/src/app/api/*` | Proxies protected operations server-side and manages session boundary. All mutations and protected reads must follow one explicit policy. |
| Background browser work | `frontend/src/hooks/*`, `frontend/src/workers/screener.worker.ts`, `sseParser.ts` | Handles event streams, jobs, client-side sorting/filtering, navigation, and robust SSE parsing. UI state must not declare success on empty/error streams. |

### 2.2 Backend API and service surfaces

| API/service area | Main files | Main responsibility |
|---|---|---|
| FastAPI application | `src/api/main.py` | Health, screener, watchlist, macro, regime, ML endpoints, Copilot, telemetry, startup hydration, and router wiring. It is currently a wide application module; avoid adding new business logic here when an existing domain/service owner exists. |
| Market/company routes | `src/api/routes_market.py` | Symbol status, tearsheet, history, chart, forecast, quarterly data, news/disclosures, memo, ingestion, and legacy backtest surfaces. |
| Portfolio routes | `src/api/routes_portfolio.py` | Positions, orders, summary, manual and paper execution, capital, rebalance, tradebook, and Trader DNA. |
| Backtest routes | `src/api/routes_backtest.py`, `routes_features.py` | Portfolio run/compare and analytics endpoints. |
| Features and alerts | `src/api/routes_features.py` | Screener presets, alert rules/evaluation/outbox, peer quantiles, ML IC/SHAP, and portfolio risk/tax analytics. |
| Jobs and streams | `src/api/routes_jobs.py`, `routes_stream.py` | Durable job submission/status and live event polling/streaming. |
| External-facing routes | `routes_push.py`, `routes_telegram.py`, `routes_internal.py` | Push subscriptions/catalysts, Telegram webhook/bot, and authenticated internal state sync. |
| Security | `src/api/security.py`, BFF proxy, session route | UI session/API key/internal sync policies, origin checks, and route dependencies. Re-audit every endpoint, including aliases and legacy routes. |

### 2.3 Data acquisition, storage, and policy engines

| Block | Main files | Responsibility and contract |
|---|---|---|
| Exchange and vendor clients | `src/client/nse_mcp_client.py`, `nse_archive_fetcher.py`, `fundamentals_client.py`, `corporate_client.py`, `news_client.py`, `macro_client.py`, `index_client.py` | Provider access, parsing, retries, and source attribution. Every observation needs source, observed time, symbol/date identity, and provider status. |
| Ingestion/orchestration | `src/pipeline/*`, `src/data/bhavcopy_harvester.py`, `historical_backfill.py`, `full_spectrum_harvester.py`, `universe_expander.py`, `src/tasks/universe_daemon.py`, `scripts/cloud_worker.py` | Daily/initial ingestion, backfills, symbol expansion, factors, news, and cloud synchronization. There are multiple entry points; document the canonical path for each operation. |
| Canonical price policy | `src/data/price_policy.py`, `docs/MARKET_DATA_POLICY.md` | Classifies source/basis/status/eligibility and provides SQL predicates. No caller may invent an alternate “verified” filter. |
| SQLite | `src/storage/database.py`, `schema.sql`, `schema_v*.sql`, `migrations.py` | Stores reference, market, factor, fundamental, corporate-action, portfolio, job, and model metadata. All schema changes need migration and disposable cold-start coverage. |
| Compressed price archive | `src/storage/compression_engine.py`, `milzv2_engine.py`, `src/data/full_spectrum_harvester.py` | Stores/reads compressed history. Archive reads used for research/calibration must be reconciled to verified canonical DB data and preserve missingness. |
| Public seed snapshot | `src/storage/cloud_snapshot.py`, `src/storage/hydration.py`, `data/cloud_seed_snapshot.json.gz` | Exports only the public allowlist with metadata/checksum, validates, and restores on cold start. Do not add mutable personal tables or secrets. |
| Durable private state | `src/storage/durable_state.py` | Persists selected mutable user/job state and encrypted tradebook to configured remote backends. Verify names/configuration, restore order, encryption, and failure visibility. |

### 2.4 Quantitative and decision engines

| Engine family | Main files | Consumers / caution |
|---|---|---|
| Factors and ranking | `src/quant/factor_calculator.py`, `factor_pipeline.py`, `src/factors/engine.py`, `src/quant/screener.py`, `universe_maintenance.py` | Feeds the screener, inspector, alerts, forecasts, and training. Factor rows must join a valid same-symbol/date price observation and obey PIT rules. |
| Technical/econometric forecasts | `src/quant/forecasting.py`, `volatility_engine.py`, `conformal_cones.py`, `conformal_aci.py` | Statistical price/volatility projections and uncertainty bands. They are distinct from the multi-horizon ML alpha estimate. Their horizon, units, as-of, and calibration must be shown. |
| ML training and predictions | `src/quant/ml_trainer.py`, `src/ml/training/tournament.py`, `walk_forward_tournament.py`, `src/ml/labels/builder.py`, `src/ml/registry/manager.py`, `src/ml/inference/shadow_runner.py` | Multiple training/evaluation/inference families exist. Trace which one schedules, promotes, persists artifacts, and actually serves the UI before making a model change. |
| Backtesting and execution simulation | `src/quant/backtest_engine.py`, `portfolio_backtester.py`, `execution_engine.py`, `src/portfolio/fee_engine.py`, `tradebook_engine.py` | Historical research simulation and personal paper/tradebook ledgers. Distinguish simulation from live brokerage execution. |
| Fundamentals and corporate actions | `src/fundamentals/ttm_builder.py`, `src/quant/fundamentals.py`, `fundamental_engine.py`, `src/data/corporate_actions.py`, `src/quant/corporate_actions.py` | Point-in-time financial data, ratios, action adjustments, and fallback logic. Preserve publication dates, consolidated/standalone identity, and adjustment versions. |
| Market regime and risk | `src/quant/regime_hmm.py`, `spillover_graph.py`, `breadth.py`, `relative_strength.py`, `metrics.py`, `alignment.py` | Regime, cross-asset, breadth, relative performance, and risk analytics. Each output needs source dates and a clear benchmark/definition. |
| Events, attribution, and decisions | `src/tasks/catalyst_engine.py`, `src/evidence/*`, `src/attribution/*`, `src/explanation/*`, `src/quant/event_study.py`, `movement_analyzer.py` | Converts disclosures/news/events into evidence, causal hypotheses, attribution, and a decision memo. Evidence provenance and “observed vs inferred” must survive to UI/Copilot. |
| Copilot and memory | `src/copilot/deliberation.py`, `llm_client.py`, `live_tools.py`, `memory_store.py`, `distiller.py`, `regime_analogs.py`, `trader_dna.py` | Routes direct Q&A, comparison, portfolio/watchlist questions, and multi-agent debate. LLM prose is not a substitute for deterministic calculation or database queries. |

### 2.5 Deployment, workers, and scheduled jobs

- Render runs `uvicorn src.api.main:app` with one worker, `CLOUD_LIGHTWEIGHT_MODE=true`, and embedded scheduler disabled (`render.yaml`). It performs startup hydration and serves API traffic.
- GitHub Actions owns scheduled EOD synchronization (`cloud_eod_sync.yml`), ML tournament/precomputation (`cloud_ml_tournament.yml`), news radar (`cloud_news_radar.yml`), and CI (`ci.yml`). These are separate jobs with different runtimes and secrets.
- EOD flow: scheduled worker → internal Render API/sync operations → public seed snapshot regeneration/commit. Prove workflow success and last committed snapshot date; a deploy passing does not prove this chain ran.
- ML flow: scheduled tournament/precompute → generated model/forecast state → internal sync or committed artifacts → API inference/UI. Prove every handoff and version; a GitHub runner artifact is not automatically a Render artifact.
- News flow: scheduled worker → provider ingestion/catalyst extraction → API/database → cockpit/Copilot. Freshness and source time are separate from EOD price freshness.
- Durable user state uses the separate durable-state path. Public snapshot and private state are not interchangeable stores.

---

## 3. Evidence-Backed Current Findings

This section records observable discrepancies to guide investigation. Screenshot values are user-supplied production observations; code findings are from repository revision `495c52a`. Recheck them after a new deploy before using them as current counts.

### 3.1 Screener and universe coverage

- Screenshot shows `All (127)`, footer `127 / 123 Verified`, `1,153 active equities`, and as-of `2026-11-20` while the screenshot was taken on 2026-12-08.
- `main.py::_compute_screener_coverage` counts verified symbols on the common latest verified factor+OHLCV date. That is a same-date coverage measure.
- `FactorScreener.screen` has a low-completeness fallback that chooses each symbol’s latest factor date at or before the requested date (`src/quant/screener.py`, `max_dates` CTE). This can combine rows from different sessions in one grid, which plausibly explains candidates exceeding same-date coverage.
- UI loads 100-row chunks and combines them with its cache (`frontend/src/app/page.tsx`). Therefore API payload counts, rendered count, browser cache, same-date coverage, and per-symbol latest history must be reported separately.
- The latest common date in the user screenshot is stale. The scheduled EOD workflow is separate from Render/Vercel deployment; inspect its latest run, internal API result, snapshot commit, and factor generation before attributing the stale date to a frontend issue.
- Historical counts previously reported in phase documents (e.g., 9,716 eligible rows across 177 symbols) must not be conflated with same-session symbol coverage.

### 3.2 Forecast reliability

- Screenshot shows ML expected returns near `+267.51%` for 20D and `+851.45%` for 60D. Treat these values as invalid until their scale and lineage are demonstrated.
- `WalkForwardMLTrainer.extract_training_dataset` computes baseline features and then ranks each feature cross-sectionally by date into approximately `[0,1]` (`src/quant/ml_trainer.py`, around lines 349–363).
- `predict_for_symbol` currently constructs raw live values instead of applying the same cross-sectional transforms, combines stored feature weights in a dot product, and scales that score into expected return (around lines 988–1017). It is not visibly applying a serialized fitted model artifact at this point in the path.
- `predict_for_symbol` reads a `factors_daily` view/table and champion rows from `ml_training_runs`. The Phase 2 executable tournament in `src/ml/training/tournament.py` and the legacy `WalkForwardMLTrainer` / `ml_training_runs` path are separate. Prove which training pipeline writes the champion consumed by the UI; do not assume one tournament’s promotion gate controls the other.
- The UI also presents econometric forecast cones and ML return expectations together. They must be separate model products with distinct semantics, and implausible ML point estimates must fail closed rather than merely receive a nicer label.

### 3.3 Copilot grounding and continuity

The attached ICICIAMC transcript contains these conflicts:

- It answered that the current telemetry database had one symbol, despite the cockpit showing 127 candidates and 1,153 active equities. It may have answered from a narrow prompt context without a global-count tool.
- It quoted ₹2,861.6 while the cockpit showed ₹2,961.40. The answer later described November 20 equity data alongside December 8 macro data, then claimed technical figures shared a common date.
- It gave an expected future earnings window without clear evidence that an official scheduled date had been found.
- The ₹10,000 response is incomplete in the saved transcript.
- `GlobalCopilotHost` hosts a single global `CopilotDrawer`; `chatHistory` lives in component memory and is shared as the active symbol changes unless explicitly reset/partitioned. This is neither durable memory nor a database-wide unified knowledge graph.
- Direct QA receives history; the 3-agent committee path in `run_deliberation_stream` invokes `_stream_3_agent_committee` without passing history. Multi-turn consistency therefore differs by intent.

### 3.4 Session control and app shell

- `SessionUnlockGate` correctly owns unlock/session lifecycle but renders `Lock Session` as a fixed bottom-left overlay. It sits on top of content and competes with the screener’s bottom status strip.
- The app has a root-level session gate, while the cockpit and other pages own their own headers. Decide a shared shell/control owner so the button moves once and remains available across routes and mobile layouts.

### 3.5 Architecture, quality, and operations

- The root master plan previously claimed private portfolio/Telegram rows belonged in the public cloud snapshot and marked historical checks “Verified.” Those claims are stale and contradicted by the current public allowlist policy. This document supersedes them.
- `src/api/main.py` owns many endpoint concerns. Keep new domain logic in services/modules and leave API handlers as orchestration/serialization/auth boundaries.
- Unit/regression suites and static invariants exist, but only the workflow’s exact suite and live deployment/workflow evidence determine release status. Report the exact suite revision and run, not a prior run’s result.
- Cloud snapshot, runtime SQLite, durable private state, compressed archive, and model artifacts have different lifecycle guarantees. Keep those boundaries explicit in UI and operations.

---

## 4. System-Wide Contracts to Enforce

### 4.1 Data observation contract

Every price/factor/fundamental/news/catalyst/benchmark observation exposed to a user or model must carry, as applicable:

- `symbol` or instrument identity and market/series;
- `observed_at` or publication/availability time;
- `trading_date` or event date;
- source name and provenance class;
- price basis / adjustment basis where relevant;
- quality/settlement status;
- eligibility for live analytics, research/backtest, and training where relevant;
- whether it is observed, derived, estimated, missing, or stale;
- transformations, adjustment version, and lineage where relevant.

Do not infer missing metadata to make a row pass. Use [`price_policy.py`](/home/siddharth/Desktop/Market_Intelligence_Lab/src/data/price_policy.py) and `docs/MARKET_DATA_POLICY.md` as canonical policy owners.

### 4.2 Date and coverage contract

Use separate names and definitions:

- **Active universe:** current active EQ records in `securities_master`.
- **Same-session verified coverage:** distinct active EQ symbols with verified OHLCV **and** factors on one named trading session.
- **Latest-available coverage:** active EQ symbols with individually verified latest rows, including a per-symbol as-of date and age.
- **Screen candidates:** rows remaining after the screener’s scoring/completeness/criteria rules.
- **Returned page:** rows in one API chunk.
- **Displayed rows:** rows currently loaded and surviving browser filters.

Never label a mixed-date latest-available panel as one session. Either require the exact common session for the main ranked screen, or deliberately expose a mixed-date mode with per-row date/age, warnings, and a separately computed coverage metric.

### 4.3 Model output contract

Every forecast must return:

- explicit `as_of_date`, price used, and price source;
- horizon definition in trading sessions and calendar interpretation;
- output unit and meaning (absolute return, excess return, price target, probability, interval);
- model family, artifact/checksum/version, training data window, feature schema/transform version;
- out-of-sample sample count and evaluation period;
- benchmark, costs, calibration/error metrics, and uncertainty interval;
- valid/invalid status and machine-readable reason if withheld.

The UI must not render a point estimate as a confident target when these fields are absent or its magnitude fails plausibility checks.

### 4.4 Copilot evidence contract

- The LLM may explain or synthesize evidence; it must not invent database counts, prices, dates, ratios, or future event dates.
- Deterministic tools must supply exact global and symbol-specific counts, latest dates, prices, and calculation inputs.
- Every factual number in output should be backed by an evidence object with source, observation/publication date, and value.
- Distinguish `scheduled` (official notice), `estimated` (pattern-based), and `unknown` event dates.
- If sources disagree, present both values with source/time and abstain from asserting one as current.
- Truncation, timeout, and partial generation must be represented as incomplete; do not display a partial answer as completed research.

### 4.5 Security and durability contract

- No privileged key in a `NEXT_PUBLIC_*` variable, browser storage, bundle, or client logs.
- The API remains protected independently of the Vercel BFF; mutations and sensitive reads use the intended session/API policy.
- Public seed data never contains private user, portfolio, chat, telemetry, or credential values.
- A successful deploy does not imply successful hydration, snapshot validation, EOD ingest, model artifact availability, or durable state restore. Health and UI state must surface each separately.

---

## 5. Detailed Workstreams and Acceptance Gates

Workstreams include the surrounding systems needed to make a fix complete. They should be executed in order with reviewable checkpoints; changes inside one workstream should be implemented as an end-to-end slice.

### Workstream A — Establish deployed and local reality

**Objective:** Identify exactly which code/data/workflows produced the user-visible behavior.

**Inspect:**

1. `git rev-parse HEAD`, working tree, last Phase 4/Copilot/screener commit, and deployed Vercel and Render commit IDs if available.
2. GitHub Actions CI, EOD, ML, and news workflow run IDs/status/timestamps after the deployment commit.
3. Render health payload, hydration status, `latest_ohlcv_date`, `latest_factors_date`, freshness/degraded reason, and last successful sync time.
4. Read-only screener API result: active universe count, latest common verified date/count, latest-available verified count, candidate count, per-row date distribution, and cache headers/state if observable.
5. Read-only counts grouped by date/provenance/status/eligibility; never print credentials or private user content.
6. API response schema versus frontend `ScreenerResponse`, browser cache hydration, chunk merge, and footer labels.
7. Model output lineage for the exact ICICIAMC response: precomputed cache hit or live inference; `as_of_date`; model artifact/training run; feature vector; target units; and source table.
8. Copilot response evidence/context for the exact conflicting price and symbol count. Do not dump secrets or private prompts to logs.

**Acceptance:** produce a compact, timestamped baseline report that reconciles app screenshot counts against API values and distinguishes same-date coverage from mixed-date candidates. Identify exact source of the forecast shown. No DB/snapshot mutation.

### Workstream B — Repair the company universe and screener as a complete path

#### B1. Define and implement screen modes

1. Make the default ranked screener use one common, explicitly named verified session. No fallback to each symbol’s older date under a common-session label.
2. If the product needs a “latest available” view, implement it as a separate mode with per-row `trading_date`, `age_sessions`/age days, coverage status, and a visible mixed-date warning.
3. Use one canonical SQL predicate for price provenance/eligibility and a well-defined factor validity predicate. Require a factor row and verified OHLCV row for the same symbol/date.
4. Specify whether stale provisional `VENDOR_OBSERVED` data is acceptable for display, and mark it separately. It must not be treated as official settled research data.
5. Decide whether `active_universe_count` is all active securities or the supported product universe; expose both if those concepts differ.
6. Define same-session completeness thresholds as a product/data policy. Never switch silently to mixed dates simply because 98%/200-symbol threshold is unmet.

#### B2. Rebuild the missing verified coverage

1. Generate a **read-only** gap manifest per symbol: listing/delisting bounds, earliest/latest verified date, row count, missing sessions, factor coverage, source provenance, missing fields, and reason for exclusion.
2. Partition gaps into (a) officially recoverable, (b) vendor-only candidate requiring explicit policy, (c) delisted/listing-boundary, (d) genuinely unavailable, and (e) factor-computation gap.
3. Determine an authoritative historical source workflow and cost/quotas. Do not assume the existing archive is fully current or all symbols have raw prices.
4. Backfill into a disposable database first, via canonical writers and official provenance. Compare OHLCV rows against exchange/session invariants and corporate-action events.
5. Recompute factors only for eligible, point-in-time rows. Track factor-engine version and input row counts.
6. Produce before/after coverage counts by date and source. Do not update production until a separate reviewed migration/data-repair authorization.
7. Ensure EOD scheduled sync actually refreshes the market DB, factors, snapshot, and deployment consumer, and surfaces failures instead of committing a stale/empty snapshot as success.

#### B3. Align API, cache, and UI counts

1. API should return separate fields: `active_universe_count`, `same_session_verified_count`, `latest_available_count`, `total_candidates`, `returned_count`, `as_of_date`, `is_stale`, `coverage_note`, plus freshness provenance.
2. Each screen row should carry `trading_date`; mixed dates need age labels/badges.
3. All paginated, cached, gzip, empty, filtered, and no-data response paths must share the same schema and count semantics.
4. Browser chunk merge must never change the server candidate total into a different count or pair stale rows with fresh metadata. Cache key/TTL/invalidation must include session and metadata version.
5. UI labels must say what each numerator and denominator means. Do not show “verified” beside a client-filtered count unless that count is actually the verified population.
6. Add visible recovery actions: refresh, last successful update, why rows are missing, and a clear stale/partial state.

**Regression gates:**

- 3-symbol fixture: one same-session complete symbol, one valid older-only symbol, one unverified symbol. Default screen includes only the complete current-session symbol; latest-available mode includes older symbol with date/age; unverified symbol excluded.
- 100-row pagination: total, verified coverage, active universe, dates, stale note, and final merged UI count are consistent across first, middle, last, gzip, cache-hit, cache-miss, and browser refresh paths.
- Empty DB, no factors, stale snapshot, partial session, inactive/delisted symbol, watchlist-only symbol, and contaminated MV cases are covered.
- Snapshot export/hydration preserves only policy-valid rows and recomputed coverage metadata.

**Acceptance:** API counts reconcile to SQL fixture counts; UI shows no unexplained count mismatch; every row’s date is visible or inferable; same-session mode has no mixed dates; global data freshness reflects the latest successful EOD session.

### Workstream C — Rebuild ML forecast lineage and calibration

#### C1. Inventory serving pipeline

Trace each endpoint and UI surface:

1. `GET /api/v1/ml/forecast/{symbol}` → `WalkForwardMLTrainer.predict_for_symbol` → precomputed cache or database query → `CopilotDrawer` ML panel.
2. `/stocks/{symbol}/forecast` → `EconometricForecaster` → price/volatility confidence cone.
3. `src/ml/training/tournament.py` / `ModelTournament` and registry artifacts → any consumers.
4. `WalkForwardMLTrainer.run_training_tournament` → `ml_training_runs` champion selection → feature weights and `predict_for_symbol`.
5. GitHub `cloud_ml_tournament.yml` worker output → internal sync/snapshot → Render reads. Prove artifact and precomputed forecast version handoff.

Create a lineage matrix naming the actual train path, label path, feature transform, artifact, promotion gate, serving path, API, cache, and frontend consumer for each output. Identify duplicate paths and choose a canonical serving model.

#### C2. Enforce train/serve parity

1. Extract a versioned feature builder used by training and inference. It must use the same columns, units, missing-value handling, corporate-action price basis, point-in-time data, cross-sectional universe, and transformations.
2. If training uses cross-sectional percentile ranks, inference needs the same contemporaneous cross-sectional panel. If that panel is unavailable, do not substitute raw features: abstain or train a symbol-level model with an inferable transform.
3. Persist the fitted estimator and preprocessing pipeline with schema/version/checksum. A feature importance vector is explanation metadata, not a substitute for `model.predict`.
4. Remove unsafe fallback champion/model weights from user-facing returns. If artifact missing, transform mismatch, insufficient history, stale input, or model not promoted, return a structured unavailable/NOT_PROMOTED state.
5. Verify labels use adjusted total return, matured target boundaries, correct benchmark (`NIFTY 50 TRI` per policy), fees, and exact signal/entry/exit time. Audit both training stacks; a fix in `src/ml/training/tournament.py` does not automatically fix `src/quant/ml_trainer.py`.
6. Connect promotion gates to the actual deployed artifact. Require executable net returns, baseline comparison, purged target-date boundaries, coverage, multiple-testing-aware metric, calibration, and artifact checksum.
7. Include in forecasts: model and artifact ID, training end date, OOS window/sample count, target meaning, expected return units, excess return, interval/calibration, as-of price and date, stale flag, and promotion state.

#### C3. Plausibility and calibration gates

1. Establish empirical outcome distributions by horizon from held-out data and model family.
2. Test exact unit conversion: fractional returns ↔ percent ↔ bps ↔ price targets. Add type/name conventions that prevent mixing.
3. A deterministic plausibility gate must detect non-finite outputs, unit errors, transform mismatch, and values outside supported training/calibration range. It must withhold invalid outputs with a reason; it must not silently clip an invalid estimate and keep presenting it as valid.
4. Compare point forecasts to simple baselines and calibration curves. Report MAE/RMSE/directional and cross-sectional metrics appropriate to the task; do not use rank IC as an expected-return calibration metric.
5. Keep 5D, 20D, and 60D products consistent and explain why their magnitudes differ. Compare ML outputs to econometric/conformal intervals without implying the interval is a guarantee.
6. Validate portfolio impact with executable backtests before surfacing “strong alpha” or recommendation-like language.

**Regression gates:** synthetic rank-transformed training panel and same symbol inference produce identical feature vector; serialized artifact round-trip predicts the same values; scaler/order/missingness mismatches fail closed; no output can claim 267%/851% from the shown feature fixture; old/missing artifact, stale price, no champion, and weak OOS results produce unavailable/NOT_PROMOTED; horizons and unit conversions are hand-computed.

**Acceptance:** the UI calls an actual promoted artifact through one canonical model-serving path, or clearly states no valid ML forecast is available. No unrelated tournament can imply promotion for the model currently shown.

### Workstream D — Make Copilot evidence-grounded across all intents

#### D1. Build deterministic context tools

Provide typed tools for:

- global active/security/verified symbol counts and definitions;
- latest same-session and latest-available dates/coverage;
- symbol price and timestamp/source;
- fundamentals with period, publication/availability date, and consolidation basis;
- technical metrics with input series and calculation date;
- ML forecast with model/target/validation provenance;
- econometric/conformal range with horizon and calibration;
- official filings/catalysts with source URL, published date, event date, and evidence status;
- market regime/macro observations, each with independent date/source;
- portfolio/watchlist scope only when authenticated and explicitly requested.

Each tool should return typed evidence objects rather than preformatted prose. Tool failures must be explicit and must never be replaced with plausible fabricated values.

#### D2. Correct context assembly and conversations

1. Give all intent routes (direct Q&A, comparison, portfolio/watchlist, 3-agent debate, JSON fallback) the intended conversation history and symbol scope.
2. Choose conversation behavior: (a) one session-wide thread with symbol-aware turns and explicit context-reset behavior, or (b) independent per-symbol threads with a global macro thread. Do not silently carry unrelated symbol claims into a new symbol.
3. State scope to the model: “these are the available symbols in this result,” not “the database contains only this symbol,” unless a global-count tool confirms it.
4. Every agent in a committee gets the same frozen evidence bundle and its as-of metadata. Judge synthesizes citations/IDs from those records, not imagined sources.
5. Use structured response schema for `answer`, `claims`, `evidence_refs`, `as_of_by_domain`, `uncertainties`, `incomplete`, and optional calculations. Validate before rendering.
6. For investing calculations (e.g. ₹10,000 sizing), route arithmetic through deterministic position/fee calculator. Explain affordability, fees, concentration and assumptions; do not generate incomplete calculations.
7. For market-wide questions, use index/benchmark values and dates. Do not infer broad market direction from one company’s factors.
8. Future results: use official event dates where available. If only pattern or news estimate exists, label as estimate and cite source/time. Never phrase a guess as a scheduled date.
9. Add output completeness handling: max tokens, continuation, finish marker, and frontend incomplete/error state. Never mark a partial stream complete.
10. Retain private prompts and portfolio data only in private storage with documented retention. Never include them in public snapshots or diagnostics.

#### D3. Copilot evaluation set

Create deterministic tests for:

- multi-turn direct Q&A and multi-agent debate;
- changing symbol mid-conversation;
- asking total database symbol count versus current selected symbol;
- conflicting current prices and mixed freshness;
- global market question with no broad-market data;
- event date official versus estimated versus unknown;
- ₹10,000 trade sizing with known share price and fees;
- malformed/empty stream, stable server error, token timeout, and truncated answer;
- no model forecast/weak model/stale data;
- comparison with one missing symbol;
- malicious prompt trying to override system evidence or expose private state.

**Acceptance:** every numeric claim in fixture answers maps to a deterministic evidence record or is abstained; conflicting date/source values are not silently collapsed; symbol count answer matches an authoritative count tool; all intents preserve the selected conversation policy.

### Workstream E — Session UX and shared shell

1. Keep `SessionUnlockGate` responsible for unlock, check, expiry, and logout request only; move authenticated logout presentation into the shared application shell/header.
2. Put “Lock session” in the top-right hero/header action group near Copilot/account/system actions, not at the bottom of a content viewport.
3. Make the control available across `/`, `/portfolio`, `/backtest`, and `/stocks/*`, with mobile-safe menu placement and accessible focus/label.
4. Ensure logout clears authenticated frontend state, aborts in-flight protected requests, closes protected overlays, and routes to the unlock view. Session expiry should produce the same path.
5. Keep token out of local/session storage and client bundle; retain HttpOnly cookie semantics.
6. Test desktop, narrow mobile, keyboard-only, and expired-cookie states. Verify the button no longer overlaps screener footer, mobile nav, toast, or drawer controls.

**Acceptance:** logout is globally discoverable but not an overlay; session behavior and server authorization remain unchanged; every route presents a consistent shell.

### Workstream F — Stock inspector and research workflow coherence

1. Map each inspector card to its route, source tables, model, as-of date, cache, and empty/error behavior.
2. Establish one per-symbol header contract: current/last verified price, quote type (live/EOD), session date, price source, delay/stale age, and change reference.
3. Show observed fundamentals separately from sector estimates/imputations; expose standalone/consolidated period and publication date.
4. Show price chart action adjustments, source, and timeframe. Ensure chart line, header price, Copilot price, technical indicators, and forecast base price use compatible series/date.
5. Label ML estimate, econometric expected path, and confidence interval separately. Make horizons, units, and uncertainty visible and aligned.
6. Attach source/last-updated data to news, filing, catalyst, and earnings cards. Separate event announced date, event date, and inferred expected date.
7. Ensure each conclusion has a method/evidence pathway and does not imply certainty from a composite score alone.
8. Define primary product journey: discover → inspect → evidence → risk/uncertainty → save thesis/watchlist → review outcome. Remove or demote distracting duplicated widgets only after task-level evidence.

**Acceptance:** a user can follow the main research journey without seeing incompatible prices/dates or confusing estimates with facts. Empty, stale, partial, and provider-failure states are explicit.

### Workstream G — Fundamental, corporate action, and temporal integrity

1. Inventory writers/readers of quarterly/annual statements, `fundamental_factors_daily`, filings, shareholding, dividends, splits, bonuses, and adjustments.
2. Enforce `available_at <= as_of_date`, the required conservative lag, fiscal period, consolidation basis, and source for every feature used in historical research.
3. Never use latest/current company metadata to rewrite historical universe or sector membership. Apply point-in-time listing/delisting and instrument type to each date.
4. Reconcile raw bars, adjusted close, and dynamically versioned corporate action adjustments. Do not double-adjust when source already adjusted.
5. Verify all label builders (including legacy `WalkForwardMLTrainer`) use the agreed total-return target and matured target boundary.
6. Add split/dividend/bonus fixtures that prove labels, chart returns, and backtest exits do not invent jumps or erase real distributions.
7. Missing inputs remain NULL/unknown. Do not use fabricated zero, HLC3, constant ROE, or current metadata without provenance.

**Acceptance:** point-in-time fixtures fail if future financial data leaks; corporate-action fixtures match hand-calculated total returns across training, API, and backtests.

### Workstream H — Quant backtests, fees, and portfolio boundaries

1. Inventory each backtest endpoint and engine; choose canonical behavior for entry/exit, corporate actions, TRI benchmark, capital, weighting, turnover, rebalance, and missing/delisted bars.
2. Ensure portfolio backtester and ML tournament use consistent costs, slippage, liquidity/lot rules, and missing-session policy.
3. Keep strategy signals generated at close `t` separate from execution at `t+1` open where that is the approved ADR.
4. Validate statutory fee engine with hand-calculated buy/sell examples; DP charge should occur according to defined transaction behavior, not per synthetic bar.
5. Keep API `GET` handlers read-only. Research request and persisted backtest result should be explicit, auditable writes through POST/jobs.
6. Explain paper-trading ledger versus actual tradebook imports and manual records. No broker integration or automated live order execution is introduced.
7. Report coverage, benchmark, net/gross return, drawdown, fees, exposure, unresolved trades, and evaluation period for every run.

**Acceptance:** deterministic price fixtures reproduce NAV, fees, benchmark, missing bars, delisting, and trade count. No promotion or UI performance claim uses a non-executable overlapping-return proxy.

### Workstream I — Cloud recovery, snapshots, and scheduled operations

1. Maintain explicit table ownership: public market/reference/model metadata versus private user/portfolio/tradebook/telemetry state.
2. Check `PUBLIC_SNAPSHOT_ALLOWLIST`, required tables, checksum/schema metadata, per-table hashes/counts, and policy-valid OHLC/factor rows on export and hydration.
3. Test cold-start hydration with an empty disposable DB; validate migrations, foreign keys, allowlist, all expected public tables, model registry fallback, and degraded status.
4. Verify durable state restore ordering, auth/config names, remote failure reporting, encryption/key requirements, job/checkpoint tables, and concurrent write behavior.
5. For each GitHub scheduled workflow, verify secrets **by presence only**, permissions, concurrency, idempotency, timeout, retry, output artifact, sync result, and failure notification.
6. Ensure snapshot commit happens only after successful export and verification; avoid a green workflow that silently skips data updates.
7. Verify Render health reports DB refresh, hydration, snapshot metadata age, price/factor dates, model artifact availability, and durable-state status separately.
8. Verify Vercel BFF environment uses server-only variables; client bundle scans use sentinel secrets and backend URL sentinel.
9. Keep old private snapshot blobs in Git history as an explicit historical risk if already accepted; do not rewrite history without a separate user decision.

**Acceptance:** disposable recovery drill reproduces exact counts and schema; scheduled workflow has a real successful post-commit run; user can identify the last successful EOD session and any degraded subsystem in UI/API.

### Workstream J — CI, testing, dependency ownership, and code organization

1. Run the exact current GitHub CI command after the last source change, not an older locally passing bundle.
2. Include deterministic tests for all core policy, label, tournament, auth, snapshot/hydration, data freshness, coverage, and Copilot evidence contracts.
3. Ensure CI tests never touch production `data/market_lab.db`, live secrets, or network APIs unless marked opt-in.
4. Add migration cold-start tests from supported previous schema versions, with `PRAGMA user_version` and foreign-key checks.
5. Add frontend checks for TypeScript, Next build, client-bundle sentinel scan, route auth, API schema contract, and key UI state transitions.
6. Add one thin integration/E2E path for cockpit load → choose symbol → inspect → ask Copilot → receive evidence-grounded answer, and one backtest path. Prefer stable fixtures over live services.
7. Assign one owner for each duplicate domain path (ingestion, factor refresh, model training, model inference, forecast, snapshot). Remove duplicates only after zero-caller proof and migration plan.
8. Pin CI/runtime versions coherently; report warnings and known platform differences instead of ignoring them.
9. Keep invariant checker useful, but do not treat it as a substitute for runtime tests.

**Acceptance:** current branch passes the exact workflow with reproducible environment and no test silently skipped; production data hashes remain unchanged during CI.

### Workstream K — Documentation and operational runbook

1. Replace stale root/front-end README boilerplate with real architecture, local startup, offline mode, supported user journey, configuration key names, and deployment topology.
2. Mark historical phase reports as historical; link one current architecture/operations page and this master plan.
3. Document table ownership, snapshot vs durable state, model artifact lifecycle, environment variable names, and recovery procedure without values/secrets.
4. Document source/eligibility and freshness semantics in product language and code policy.
5. Add runbooks for: stale EOD data, snapshot checksum failure, failed hydration, no verified screen coverage, invalid model artifact, workflow auth failure, Copilot provider quota, and user-state restore failure.
6. Document what a successful Vercel deploy, Render deploy, CI run, EOD run, ML tournament, and news run each does—and does not—prove.

**Acceptance:** one operator can reproduce local setup, understand why a screen is partial, locate the relevant workflow, verify model lineage, and recover from a failed cold start without relying on an old chat transcript.

---

## 6. Cross-Engine Compatibility Matrix

The worker must maintain this matrix while implementing. A change to an upstream contract requires a specific downstream compatibility result, not an assumption.

| Changed contract | Must review/update |
|---|---|
| OHLCV source, basis, eligibility, or session filter | Ingestion writers, canonical upsert, factor computation, screener SQL, history/tearsheet/chart routes, labels, all backtests, ML training and inference, `.milz` pack/read, snapshot export, health/freshness, Copilot evidence tools, dashboard cache. |
| Fundamental availability/consolidation | Fundamental loaders, PIT joins, factor tables, ML feature construction, label/tournament evaluation, tearsheet, Copilot tools, company memo, snapshot schema. |
| Corporate-action treatment | History/chart, return/factor computation, forward labels, model evaluation, forecast base price, backtests, portfolio positions/tradebook attribution. |
| Screener count/date semantics | API fields in every response branch, materialized view generation/export, pagination, cache, browser merge, search/filter counts, footer/status display, tests and health. |
| Model feature/schema/promotion | All trainers, feature builders, serialized transforms/artifacts, registry, scheduled runner, internal sync, API inference cache, forecast endpoint, Copilot ML tool, UI labels and tests. |
| Copilot evidence shape | Every intent route, all agents, direct and fallback JSON/SSE, conversation history handling, response parser/UI, citations/evidence links, telemetry/privacy filters. |
| Auth/session lifecycle | Session route, root gate, shared shell, BFF proxy, every backend route/alias, cookies/origin/CSRF, SSE, browser storage, client bundle scan. |
| Snapshot/schema change | Export allowlist, metadata/checksum, migration, hydration allowlist, FK/user version, durable-state restore, cold-start tests, health status, CI. |
| Job schedule/worker change | Workflow trigger/concurrency/secrets/permissions, worker entrypoint, Render endpoint, idempotency/checkpoints, logs/telemetry, user-visible status, recovery and alert. |

---

## 7. Required End-to-End Scenarios

Run these against disposable test data and as production read-only observations where noted.

### Scenario 1: One market bar reaches the screen

1. A named provider supplies one dated bar with known raw/adjusted behavior.
2. Canonical writer classifies and records it with correct basis/status/provenance.
3. Conflict retry/upsert preserves or updates all flags atomically.
4. Factor computation uses only eligible same-date inputs.
5. Screener SQL returns/excludes it according to mode and exact date.
6. API and all cache/pagination paths preserve counts/date/provenance.
7. UI identifies its source/date/staleness and counts it in the correct measure.
8. Copilot tool sees the same price/date and either cites it or reports no evidence.

### Scenario 2: New/expanded symbol onboarding

1. Symbol resolver validates ticker and exchange identity.
2. Securities master updates listing/delisting/instrument/active fields.
3. Official/vendor history import is correctly classified; unsupported vendor history remains marked provisional.
4. Factor backfill recomputes only after enough eligible history exists.
5. Symbol moves from unsupported to latest-available to same-session coverage only when each gate actually passes.
6. Screener and stock page reveal coverage progress and date.

### Scenario 3: Model artifact to forecast card

1. A reproducible training run uses canonical PIT feature/label builders.
2. Every split purges labels that mature at/after test start.
3. Promotion evaluates executable, costed, benchmarked returns and minimum coverage.
4. Model, preprocessing transform, feature schema, metadata, and checksum are persisted.
5. Scheduled worker ships/syncs artifact or precompute with version and source dates.
6. API inference loads the same artifact/transform and validates input coverage.
7. Forecast cache is keyed by symbol, as-of date, and model version.
8. UI shows estimate meaning, horizon, validation, range, and stale/unavailable state.
9. Copilot repeats no number unless it receives the same provenance object.

### Scenario 4: Copilot multi-turn evidence

1. First user asks a company question; tool returns typed data with evidence references.
2. Follow-up resolves using history and current symbol without reusing stale price.
3. Change symbol; conversation policy is explicit, old-symbol facts remain labeled or isolated.
4. Ask global database count; global-count tool answers with definition/as-of, not selected symbol scope.
5. Ask a future filing date; tool distinguishes official scheduled evidence from estimate or unknown.
6. Provider failure or SSE cutoff yields stable error/incomplete status, not fabricated completion.

### Scenario 5: Cold start and recovery

1. Empty disposable DB receives a schema migration and validates snapshot checksum/schema.
2. Only public allowlisted snapshot tables restore; counts and hashes match.
3. Private durable state restores separately with encryption and correct ordering.
4. Missing snapshot/model artifact/remote state marks the right degraded subsystem.
5. `/health` and UI identify exact dates/reasons and never claim fresh/healthy defaults.

---

## 8. Prioritization and Release Gates

### P0 — Truth before polish

- Resolve common-date versus latest-available screener semantics and explain the 127/123 mismatch.
- Fix the train/serve feature mismatch and stop presenting implausible ML returns as valid.
- Reconcile quote/close/as-of data across inspector, Copilot, chart, and forecasts.
- Ensure Copilot global claims and calculations come from tools/evidence.

### P1 — Coherent operator and user experience

- Move Lock Session into the shared top header/hero.
- Show data age, source, model version, and missing/partial status in the main user journey.
- Ensure session scope, symbol switching, and multi-agent history work consistently.
- Show clear recovery for stale EOD data and workflow failures.

### P2 — Simplify and sustain

- Consolidate duplicate pipelines and API responsibilities based on caller inventory.
- Add release/E2E gates and current runbooks.
- Remove outdated docs/claims and trim panels that do not serve the primary research task.

### Release is blocked until

1. The API and UI agree on the same definitions for active universe, same-session verified coverage, latest-available coverage, candidates, and rows shown.
2. No ranked row silently uses an older date than the stated session.
3. Invalid ML inference cannot be rendered as an expected return or strong-alpha assertion.
4. Quote, base price, technical features, and forecast all expose dates/source and are reconciled.
5. Copilot’s deterministic counts/prices and event dates are grounded and testable; response completeness is represented.
6. Lock Session is not positioned over viewport content.
7. Data/Snapshot/Auth/model lifecycle tests and exact CI pass after final changes.
8. No test touched real database/snapshot; any deployment change is verified separately.

---

## 9. Recommended Execution Order

| Order | Workstream | Why now | Exit condition |
|---:|---|---|---|
| 0 | A — Deployment/data baseline | Pin each symptom to deployed commit, API, workflow, and data. | Timestamped baseline reconciles screenshot and actual API/database observations. |
| 1 | B1/B3 — Screener semantics and counts | Fix mixed-date presentation and establish valid count contract. | Common-session and latest-available modes differ explicitly; count tests/UI reconcile. |
| 2 | B2 — Verified coverage recovery plan | 123 of 1,153 same-session coverage cannot be solved by UI code. | Read-only gap manifest and disposable-source recovery proof; production repair separately reviewed. |
| 3 | C — ML train/serve and artifact path | Current extreme forecasts appear to arise from a feature-unit and inference-lineage defect. | Same transform/artifact used by train and serve; invalid outputs fail closed; displayed forecast validated. |
| 4 | D — Copilot evidence and thread behavior | Transcript demonstrates wrong scope, stale/mismatched price, event uncertainty, and incomplete output. | Evidence-grounding tests pass for all intents and symbol changes. |
| 5 | E — Shared session shell | Clear UI defect; small once the shared shell owner is selected. | Lock is top-level, responsive, and tested without changing auth semantics. |
| 6 | F/G/H — Inspector, PIT/fundamentals, backtests | These downstream areas consume shared data/model contracts. | End-to-end research journey and deterministic evaluation cases pass. |
| 7 | I/J/K — Operations, CI, docs | Keep the implementation fresh and recoverable after release. | Scheduled workflow success, recovery drill, exact CI, and current runbook. |

Workstreams 1 and 2 require strict provenance-preserving coverage work. Workstream 3 must not be addressed only by clamping percentages. Workstream 4 must not be addressed only by prompt wording. Workstream 5 is a UI move, but should reuse the shared authenticated app shell. Workstreams 6–7 verify the surrounding systems so upstream fixes survive in production.

---

## 10. Concrete First Task for Antigravity

Start with Workstream A and a narrow, read-only diagnosis. Return:

1. deployed commit and latest run outcomes for EOD, ML, CI, and news;
2. API and production health freshness values with timestamps;
3. SQL counts for active universe, same-session verified coverage, latest-available verified coverage, candidate output, and per-row date histogram;
4. explanation of the exact `127` candidates vs `123` same-session count based on actual dates/source rows;
5. exact forecast source (`precomputed` versus live), model/training run/artifact ID, inference feature vector/transform version, and calculation leading to screenshot return values;
6. Copilot tool/context evidence behind the quoted ₹2,861.6 and “one symbol” claims, without logging secrets/private content;
7. read-only confirmation that public snapshot/private durable state and deployed schema versions agree;
8. proposed code/test changes for Workstreams B and C as one integrated follow-up, with affected files and no production writes.

Do not stop at a high-level diagnosis if the source code can prove the cause. Do not start Workstream B data repair or mutate production data during this first task.

---

## 11. Reviewer Checklist

Before accepting any implementation, verify:

- [ ] Claim is tied to current source code and a reproducible test/query, not a historical phase report.
- [ ] Producer, policy, all readers, API, cache, UI, scheduled worker, and snapshot consumers were reviewed for the changed contract.
- [ ] Same-date and latest-available semantics are not mixed.
- [ ] Tests cover negative/partial/stale/error cases, not just happy path.
- [ ] Forecast uses fitted artifact and versioned transform rather than feature-importance proxies.
- [ ] LLM output numbers/events cite tool evidence and dates.
- [ ] Client caches cannot re-pair old results with new metadata.
- [ ] Auth/session checks exist at both BFF and backend where required.
- [ ] Snapshot and durable state remain correctly separated and private data stays private.
- [ ] Exact CI suite and frontend build passed at the final commit.
- [ ] Production database/snapshot were not changed without separate authorization.
- [ ] Deployment and scheduled-job success were verified independently.
- [ ] UI screenshots confirm desktop/mobile, stale, empty, loading, and failure states.
- [ ] No release report calls this “complete” while an acceptance gate is missing.

---

## 12. Glossary for Consistent Product Language

- **Active universe:** securities currently considered active by reference data; not a promise that usable data exists.
- **Same-session verified coverage:** count with eligible price and factor rows on exactly one common session.
- **Latest-available coverage:** count with a valid latest row per symbol, possibly with different dates; always show date/age.
- **Candidate:** row accepted by the screener’s current filters and score construction.
- **Returned/loaded/displayed:** API page, browser-loaded rows, and visible-after-filter rows are separate counts.
- **EOD / settled:** exchange session close after official settlement/data finalization; vendor observations are not automatically settled.
- **Raw exchange price:** immutable exchange-reported price basis; corporate-action analytical adjustment is a separate derived series.
- **Expected return:** calibrated conditional forecast with defined target, horizon, data date, and validation; never a guarantee.
- **Excess return:** asset/portfolio return minus a specifically named benchmark over aligned dates.
- **Rank IC:** cross-sectional ranking association; it is not a percent return forecast or an executable portfolio metric.
- **Promotion:** approved selection of a versioned model artifact after documented out-of-sample evaluation; a positive IC alone is insufficient.
- **Copilot evidence:** deterministic data/calculation record available to the LLM; generated prose is not itself evidence.
- **Fresh deployment:** code has been deployed; it does not necessarily mean current market data, factors, models, or durable state are fresh.

---

## 13. Change Log

- **2026-12-08:** Replaced stale root master-plan claims with current repository architecture, screenshot/transcript findings, and an integrated workstream plan. Baseline reviewed at `495c52a`; user-provided production observations are identified as such. No application code, market DB, snapshot, or deployment changed while drafting.
