# Market Intelligence Lab — Excellence Execution Plan

**Audience:** Gemini Antigravity / Hydrogen acting as the implementation agent  
**Purpose:** Move MIL from a broad, rapidly growing feature set to a dependable, coherent research product.  
**Operating principle:** Prove the data and measurements first; improve the user workflow second; add scope only after both are dependable.

## Mission

MIL has accumulated a wide set of capabilities across ingestion, screening, forecasting, ML, backtesting, portfolio tracking, and a large frontend. The next stage is not another feature phase. It is an evidence-led hardening and product-coherence phase.

Make the system trustworthy enough that a user can trace a displayed research conclusion back to its source data, understand its uncertainty, reproduce its evaluation, and know when the system cannot support a conclusion.

Treat prior milestone reports as historical evidence, not proof that the current code still satisfies their claims. Re-check the current implementation and CI before relying on a reported PASS.

## Critical issues to resolve

The initial review identified these concrete areas for investigation and correction:

1. **Price source, basis, settlement, and eligibility:** `src/pipeline/universe_ingestion.py` and `src/data/full_spectrum_harvester.py` ingest Yahoo Finance history. The live path labels bars `final_settled` and eligible for live analytics, backtests, and training. Price adjustment behavior is implicit in the history calls. The backfill upsert updates price and provenance fields but does not update the synthetic and eligibility flags on a conflict. Align these paths with ADR-0002, ADR-0003, and ADR-0012.
2. **Model evaluation metric validity:** `src/ml/training/tournament.py` forms per-signal-date means from 20-session forward outcomes and annualizes them using `sqrt(252/20)`. These outcomes overlap across dates. Establish whether this statistic is valid for the intended strategy; if not, replace it with portfolio-level returns built from executable, non-overlapping or correctly overlap-adjusted positions. Promotion must depend only on valid, reproducible metrics.
3. **Browser-visible credentials:** `frontend/src/lib/api/index.ts` reads `NEXT_PUBLIC_MIL_UI_ACCESS_TOKEN`, which would expose that value to browser users if configured. Review all frontend-to-backend routes and ensure privileged secrets stay server-side. Browser authentication must be an actual session or scoped user credential, not a public build-time secret.
4. **Cloud data freshness and recovery:** `render.yaml` runs a free lightweight service. `src/storage/durable_state.py` persists selected mutable user/model state, while the market database is restored from `data/cloud_seed_snapshot.json.gz`. Document and verify the different durability and freshness guarantees, including what a fresh deployment restores.
5. **Product focus and documentation:** the UI and backend cover many workflows, while top-level and frontend README material is stale. Identify the primary user journey, make it coherent and honest, and remove or defer low-value scope until reliability gates pass.

These are investigation targets, not permission to make an unreviewed data migration. First prove the impact on a copy and produce a remediation manifest.

## Rules for the implementation agent

- Read `AGENTS.md` files and applicable architecture decisions before editing. In particular, preserve the truth/provenance, raw-price immutability, TRI benchmark, point-in-time, CQRS, offline-core, and quarantine requirements in `docs/architecture/decisions/ADR-0001-truth-and-architecture-decisions.md`.
- Work in small, reviewable changes. Do not combine unrelated refactors with correctness fixes.
- Before each workstream, state the hypothesis, inspect every writer and reader in the affected data path, and identify existing tests and CI coverage.
- Add regression tests for confirmed defects. Use temporary databases and deterministic fixtures. Never run tests or migrations against the user's live `data/market_lab.db` unless explicitly requested.
- Do not use live market/network data as an implicit test dependency. Make any live integration check opt-in and label its provenance.
- Do not rewrite source data in place. Before any remediation: create a verified backup, dry-run the exact SQL or script, produce before/after counts and checksums, and preserve an audit trail. Stop after the dry-run report if the impact is broad or ambiguous.
- Do not claim a fix based only on a passing unit test. Tie every acceptance claim to a test, query, build result, reproducible report, or manual UI check.
- Do not add features during Phases 1–4 unless necessary to satisfy a listed acceptance criterion. Prefer deleting dead paths and reducing duplicated logic where safe.
- Do not print, commit, or copy secrets into reports, prompts, logs, or client bundles.
- Keep current user data and working tree changes safe. Do not reset, clean, or overwrite user work.

## Execution sequence

### Phase 0 — Establish the real baseline

**Objective:** Replace assumptions and stale milestone status with a concise current-state map.

**Work:**

1. Record the current commit, working-tree state, Python/Node versions, configured deployment entrypoints, and relevant CI jobs without exposing environment values.
2. Trace the critical paths end to end:
   - provider → raw observation → normalized OHLCV → factors/features → screener/forecast/backtest → API → UI;
   - point-in-time fundamentals and corporate actions → features and labels;
   - browser → Next route handler/rewrite → FastAPI auth → state mutation;
   - cloud snapshot and durable user state → startup hydration → user-visible freshness.
3. Inventory tests and identify gaps; do not infer coverage from test filenames alone.
4. Reconcile material differences between current behavior and ADRs/recent execution reports.
5. Create `docs/MIL_EXCELLENCE_BASELINE.md` with a component map, confirmed findings, severity, evidence links/line references, unknowns, and a prioritized risk register.

**Exit gate:** Every critical issue above is either confirmed with a minimal reproducer/evidence or explicitly downgraded with code-level reasoning. No production data is modified.

### Phase 1 — Make the market data layer truthful

**Objective:** A price row must communicate what it is, where it came from, what price basis it uses, and which uses it is safe for.

**Work:**

1. Define an explicit source/basis/quality contract for raw exchange bars, vendor-observed bars, adjusted series, provisional data, and synthetic/test fixtures. Separate `source`, `price_basis`, `settlement_status`, `provenance_class`, and purpose-specific eligibility where the existing schema conflates them.
2. Make vendor library behavior explicit in every history call. Do not silently mix adjusted and unadjusted OHLC. Keep ADR-0003 raw OHLC immutable; produce adjusted analytical series from versioned corporate-action data.
3. Decide whether vendor observations may be used for live displays, backtests, and training. Encode the decision in a single validation/policy layer and enforce it consistently in all ingestion writers and downstream readers.
4. Fix the backfill conflict path so an update cannot leave stale synthetic/eligibility metadata attached to refreshed prices. Ensure safer quarantine wins when provenance is uncertain.
5. Audit factor/screener/backtest/label SQL for purpose-specific eligibility, EQ-series filtering, point-in-time listing bounds, and corporate-action treatment.
6. Build a read-only reconciliation command that reports counts by source, price basis, status, eligibility, date range, and conflicts. It must support dry-run output and be safe on the production database.
7. Test with deterministic fixtures for: adjusted-vs-raw behavior; split/dividend boundaries; corrupt bars; stale metadata on upsert; source outage; partial universe; and quarantined data exclusion.

**Exit gate:** The same sample row has consistent provenance and eligibility from database through API. No vendor row is represented as an official exchange settlement. Reconciliation reports zero unexplained mismatches in test fixtures, and production reconciliation is report-only until separately reviewed.

### Phase 2 — Rebuild research validation around executable returns

**Objective:** Metrics used to compare or promote models must represent the strategy MIL could actually have run.

**Work:**

1. Write a short metric specification for each tournament output: prediction target, signal timestamp, entry price/time, exit rule, holding horizon, overlapping position policy, portfolio weighting, benchmark, fees, taxes, slippage, missing data, and annualization.
2. Trace label construction and confirm point-in-time features, publication lags, target maturity, TRI continuity, listing/delisting coverage, and corporate-action-adjusted returns.
3. Reproduce the current tournament Sharpe with a small deterministic fixture; demonstrate whether overlapping 20-session labels make the current calculation optimistic or otherwise invalid.
4. If invalid, replace the promotion metric with portfolio-level out-of-sample daily returns using ADR-0009 execution timing and costs. Explicitly define position overlap, capital constraints, turnover, and missing price handling. Do not silently substitute a different metric.
5. Retain purged/embargoed walk-forward splits, but audit the split boundaries against each label's `target_date`. Ensure each test prediction uses only features available at its signal timestamp and training labels mature before the test period.
6. Compare every candidate to a simple, executable baseline and report per-fold values, confidence/uncertainty, sample counts, and benchmark identity. Keep the existing multiple-testing/DSR safeguards only after checking their inputs match the new return series.
7. Gate promotion on the new metric definition, minimum sample coverage, baseline superiority, artifact integrity, and evaluation provenance. When evidence is insufficient, record `NOT_PROMOTED` with a reason.

**Exit gate:** A toy price path with known trades produces hand-checkable returns, fees, drawdown, and Sharpe. Overlapping labels cannot inflate the reported portfolio return. A model cannot be promoted from a metric that has not been computed from the canonical evaluation path.

### Phase 3 — Close the browser and API security boundary

**Objective:** A downloaded frontend bundle must not contain a credential that grants broad server access.

**Work:**

1. Search all `NEXT_PUBLIC_*`, local-storage tokens, cookies, direct backend URLs, API rewrites, and BFF routes. Document which requests are public reads, authenticated reads, and mutations.
2. Remove use of any `NEXT_PUBLIC_*` value as an authentication secret. Keep server API keys only in server runtime and proxy protected operations through route handlers.
3. Use a session mechanism with appropriate expiry and scope for browser access. Protect state-changing requests against cross-site request forgery; enforce origin checks and rate limits on costly operations.
4. Ensure direct backend exposure cannot bypass the frontend boundary. Restrict CORS and authenticate sensitive API routes independently at the backend.
5. Add tests for unauthenticated, invalid, expired, cross-origin, read-only, and authorized mutation cases. Verify secrets are absent from built client assets using a test fixture secret (never a real one).

**Exit gate:** No privileged secret appears in client output or browser storage. Every mutation and costly endpoint rejects unauthorized calls when deployed in production. Local-development bypass is explicit and cannot activate in cloud configuration.

### Phase 4 — Prove deployment recovery and data freshness

**Objective:** Users can tell what is durable, what is seeded, and how current the displayed data is.

**Work:**

1. Map each table/artifact to its storage owner: committed seed, ephemeral runtime SQLite, durable remote state, generated model artifact, or local-only file.
2. Add snapshot metadata (generation time, source database date range, row counts, schema version, checksum) and expose a clear data freshness/readiness state through the health API and UI.
3. Verify startup hydration, migrations, user-state restoration, model artifact availability, and snapshot schema compatibility on a disposable deployment-like environment.
4. Exercise restore and recovery for watchlists, portfolio state, job state, model registry, and encrypted tradebook state. Document failures and recovery steps.
5. Define backup retention and a pre-migration restore point. Do not include private data or credentials in the public seed snapshot.
6. Ensure a stale/missing snapshot produces an honest degraded state instead of a healthy-looking empty or outdated dashboard.

**Exit gate:** A cold-start/recovery drill is reproducible and documented. Health/readiness reflects hydration and market-data freshness, and the UI surfaces staleness without presenting it as live data.

### Phase 5 — Make the product feel excellent by narrowing the main journey

**Objective:** Make the primary research task clear, fast, and honest rather than adding more panels.

**Work:**

1. Choose one primary workflow: **discover → inspect evidence → understand risk/uncertainty → save a thesis/watchlist item → review outcome**. Keep order execution disabled and preserve the research-only scope.
2. Audit every screen in that workflow for loading, stale, partial, unavailable, and error states. Remove fabricated defaults and label cached data with its observation time.
3. Ensure each conclusion links to supporting price/fundamental/news data, source, as-of date, and method. Separate observed facts, calculated metrics, and model estimates in both labels and visual hierarchy.
4. Improve the screening-to-stock-inspection transition and keep the selected symbol stable through filters, sorting, and navigation.
5. Remove duplicate or low-value widgets that obscure the primary workflow. Avoid broad redesign until the workflow is mapped and reviewed at desktop and mobile widths.
6. Add an accessibility and interaction pass: keyboard navigation, visible focus, contrast, empty states, responsive tables/charts, and clear retry actions.

**Exit gate:** A new user can complete the primary research journey without guessing what is current, what is inferred, or why a stock appears. Every unavailable-data state remains usable and truthful. Validate with a small task-based review, not aesthetic opinion alone.

### Phase 6 — Simplify operations and documentation

**Objective:** Reduce the gap between what the project claims and what it currently runs.

**Work:**

1. Refresh root and frontend READMEs with real setup, environment configuration names (never values), architecture, supported workflows, offline mode, and known limitations.
2. Mark old phase reports as historical. Link them from a concise current-state index rather than treating the newest numbered phase as the current product specification.
3. Identify duplicate ingestion, factor, forecast, and API paths. For each, choose one canonical implementation or document the justified split; remove dead paths only with evidence of no callers.
4. Pin or constrain dependencies and runtime versions consistently across `pyproject.toml`, requirements files, lockfiles, and deployment. Remove dependency declarations that drift or are unused only after checking imports and deployment needs.
5. Update CI to run the hermetic correctness suites, frontend type/build checks, migration checks on disposable databases, and security bundle checks. Keep live network tests opt-in.
6. Add a short release checklist based on the gates above and include migration/snapshot compatibility in release review.

**Exit gate:** A developer can follow the README to a working local setup. CI checks the core correctness and security contracts without touching the production DB or requiring live providers.

## Suggested priority and sequencing

| Order | Workstream | Reason | Blocked by |
|---|---|---|---|
| 0 | Baseline and current-state map | Avoid repeating already-fixed work and catch stale claims | None |
| 1 | Market-data semantics and provenance | Every downstream score depends on these inputs | Baseline |
| 2 | Executable return evaluation and promotion | Prevent invalid model claims and unsafe promotion | Data contracts |
| 3 | Browser/API security | Close credential exposure and mutation bypasses | Baseline; can run alongside Phase 1 |
| 4 | Cloud recovery and freshness | Set reliable expectations for hosted use | Data/snapshot inventory |
| 5 | Primary user workflow | Build product confidence on reliable data | Phases 1–4 acceptance |
| 6 | Docs, CI, and simplification | Keep future development aligned with verified behavior | Findings from all phases |

Run Phase 3 security work in parallel with Phase 1 only if changes remain isolated. Do not begin broad UI feature work while Phases 1 and 2 have unresolved acceptance failures.

## Definition of excellence

MIL is ready to resume feature expansion when all of these are true:

- Data source, basis, freshness, and eligibility are traceable for every displayed or evaluated series.
- Backtests and model tournaments use a documented, executable portfolio return path with realistic costs and time alignment.
- Model promotion is reproducible and cannot pass on invalid, stale, or insufficient evidence.
- No privileged secret is shipped to the browser, and production mutations are protected at the backend.
- Cloud cold start and restore are tested, and stale data is visible to the user.
- The core research workflow is coherent, responsive, and honest about uncertainty and missing evidence.
- CI protects these properties using isolated fixtures and the documentation describes the current implementation.

## Required agent reporting format

At the end of each phase, report:

1. **What changed** — files and behavior, grouped by concern.
2. **Evidence** — exact tests, commands, sample outputs, and before/after counts.
3. **Data impact** — whether any data was written; backup path and checksums if applicable.
4. **Acceptance gates** — pass/fail with reasons; do not mark incomplete work complete.
5. **Open risks** — unresolved questions and the next smallest action.

Do not produce a large one-shot patch. Finish Phase 0, then work one phase at a time with a reviewable diff and evidence before advancing.
