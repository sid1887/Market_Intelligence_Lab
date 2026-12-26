# MIL Overhaul Release Readiness Review & Ordered Runbook

**Date:** `2026-12-24`  
**Local Baseline:** Clean `main` (`20+` local commits ahead of `origin/main` `eb3ea1d`; unpushed)  
**Defect Registry:** `41` defined defects (`A-01..A-14`, `B-01..B-14`, `C-01..C-13`) — **`24` Done (Local)**, **`17` Partial**, **`0` local defect-level code/test gaps**  
**Protected Originals Verified Unchanged:** `data/market_lab.db`, `data/cloud_seed_snapshot.json.gz`, `data/pit_warehouse_manifest.json`, `data/archive/bhavcopy_15y.milz`
**Post-Release Reconciliation (`2026-12-26`, `c85377c+`):** `origin/main` is `c6e2519` (GitHub CI `#55` & EOD `#19` `51813732708` passed; Render `mil-quant-backend` live on `c6e2519`). Locally, `cloud_ml_tournament.yml` is wired to `scripts/fetch_research_snapshot.py` + `data/research_snapshot_manifest.json` (`PENDING_PART_A_AUTHORIZATION`) + `--require-research-snapshot` (no silent fallback to the 10-day runtime seed), and the complete **12-shard** CI matrix passed (`543 passed, 2 skipped, 0 failed`, `MAX_WALL = 32.23s`). In the disposable rehearsal, `5D`/`20D` completed evaluation (`NOT_PROMOTED`) while `60D` (`31,459` rows, `36` dates) was skipped at `ml_trainer.py:885` (`n_dates < 50`). **Decision:** **GO** for authorized production Part A backfill & snapshot publication; **HOLD** ML promotion until `n_dates >= 50` on all 3 horizons. See `reports/PART_A_READINESS_AND_DRY_RUN.md`.

---

## 1. Closure of Local Phase 1 Investigation (`C-12`)

1. **Recommended Archive Candidate (`MILZ0003` per-symbol `zlib6`):**
   - Implemented in [`MilzV2Engine`](file:///home/siddharth/Desktop/Market_Intelligence_Lab/src/storage/milzv2_engine.py#L76-L620) with `MILZ0002` preserved as the default writer, dual-version `MILZ0002`/`MILZ0003` reads, chunk `CRC32` + archive `SHA-256` verification, and atomic `migrate_v2_to_v3` (`11 passed in 0.83s` in [test_phase1_milz_prototype.py](file:///home/siddharth/Desktop/Market_Intelligence_Lab/tests/test_phase1_milz_prototype.py)).
   - Disposable full-archive conversion: `68.14 MiB` (`71,453,308` B) → **`50.46 MiB` (`52,910,092` B, `-25.95%`)**, bit-exact across all `2,980` symbols / `2,932,380` rows, `11.59s` migrate+verify, `4.891ms` median seek (incl. TOC open), `3.25 MiB` peak decode RAM, zero new dependencies, and `turnover` precision preserved intact.
   - Multi-symbol super-blocks (`scripts/prototype_milz_superblocks.py`, `B=8..64`) max out at `47.49 MiB` (`lzma3 B=8`) while degrading cold seek (`3.88ms → 8.35–56.16ms`) and decode RAM (`3.13 → 13.80–37.44 MiB`), saving only `0.19 MiB` over per-symbol `lzma3` (`47.68 MiB`). **Per-symbol `MILZ0003` `zlib6` (`50.46 MiB`) is therefore the practical migration candidate.**
   - **Target Status:** The `35–42 MiB` archive target remains **explicitly unmet** (`+8.46 MiB` for `zlib6`, `+5.49 MiB` best stdlib lossless) pending a target revision or `zstd`+dictionary authorization. `MILZ0002` remains the production default.
2. **Safe SQLite Compaction (`scripts/dry_run_sqlite_compaction.py`):**
   - Disposable backup dry-run (`idx_cd_id` preserved, drops `idx_ohlcv_symbol_date` + `idx_factors_symbol_date` + `VACUUM`): `607.96 → 540.32 MiB` (`-67.64 MiB`), full 256-bit row-value multiset hash parity across `73` tables / `1,684,178` rows, all `5` query-plan contracts passing, and exact rollback DDL emitted.
   - **Target Status:** The `< 380 MB` hot-DB target remains **explicitly unmet** (raw 3-table B-tree floor is `390.68 MiB`) pending an authorized retention/cold-archiving policy.

---

## 2. Phase 0–7 Remaining Gate Matrix

| Phase | Local Engineering | Remaining Gate(s) | Evidence Already Proven | Dependency | Owner | Exact Completion Condition |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| **Phase 0** — Security, routing, concurrency | Complete (`0` gaps) | Live Render/Vercel auth & routing smoke | `test_phase0_security_and_routing.py`, `test_phase3_security_boundary.py`, BFF cookie lifecycle tests | Live Deploy + `MIL_UI_ACCESS_TOKEN` | Operator / Render | Deploy commits; verify authenticated & unauthenticated `/api/*` + `/internal/*` responses in prod |
| **Phase 1** — Storage compaction & archive (`C-12`) | Complete (`0` gaps) | Authorized SQLite compaction (`540.32 MiB`) + `<380 MB` retention decision; authorized `MILZ0003` `zlib6` (`50.46 MiB`) migration + `35–42 MiB` target decision | `dry_run_sqlite_compaction.py` (`73` tables / `1.68M` rows parity, `5` plans), `milzv2_engine.py` (`11` tests), `bhavcopy_15y` disposable conversion (`2.93M` rows bit-exact) | Maintainer Authorization + Maintenance Window | Maintainer / Operator | Approve maintenance window; run safe SQLite compaction + verify; decide `35–42 MiB` / `<380 MB` targets; migrate archive if authorized |
| **Phase 2** — Acquisition & data truth (`A-02`, `A-13`) | Complete (`0` gaps) | Part A `market_lab.db` backfill (`458,596` recoverable), live NSE shareholding harvest, EOD/TRI sync, fresh cloud seed snapshot | `b2_full_504_dry_run.json`, `test_a13_shareholding_harvester.py` (`6` tests), `test_phase1_market_data_truth.py` | Prod DB Write Auth + Live NSE / EOD Access | Operator | Execute Part A backfill + `SHAREHOLDING_HARVEST`; verify `0` synthetic/vendor leaks and fresh `cloud_seed_snapshot.json.gz` |
| **Phase 3** — Quant math, fees, backtests (`A-08`, `A-09`) | Complete (`0` gaps) | `A-08` `HOLD_CASH` live calibration & post-Part-A DB backtest reconciliation | `test_fee_engine.py`, `test_portfolio_backtester.py`, `test_workstream_a08_conformal_session_level_grouping`, `T+1` NAV & CA tests | Part A Prod Backfill | Operator / Quant | Re-run conformal calibration & backtest reconciliation after Part A; confirm `HOLD_CASH` calibrated |
| **Phase 4** — Unified ML & artifact handoff (`A-05`, `A-06`) | Complete (`0` gaps) | Resolve `NOT_PROMOTED` champion artifact blocker; live `regime_hmm`/`spillover_graph` backfill; `/internal/sync-champion-artifacts` delivery | `train_and_package_champions.py` preflight/fault tests, `test_ml_lifecycle.py` (`7` tests), `SystemLogsDrawer.tsx` freshness badge | Part A Prod Backfill + Live Artifact Secret | Operator / GitHub Actions | Run `cloud_ml_tournament.yml` after Part A; either promote passing model or confirm deterministic baseline active with fresh run date |
| **Phase 5** — Frontend optimization & shell (`B-07`, `B-09..B-13`) | Complete (`0` gaps) | Live Vercel/Render SSE & SW push (`B-09`, `B-10`); live tab-waterfall, 60fps scroll, 120Hz pointer/heap, & CWV (`B-07`, `B-11`, `B-12`, `B-13`) | `9` Node unit tests (`sse_client`, `sw_update`, `copilot_sanitizer`), `42` Playwright Desktop/Mobile E2E, `npm run build` (`87.7 kB` shared) | Live Deploy + Target Hardware | Operator / QA | Verify live SSE reconnect & SW update on Vercel; profile 60fps/120Hz/heap/LCP/INP/CLS on target device |
| **Phase 6** — New product features (`A-14`, `B-02`, `B-03`, `B-10`) | Complete (`0` gaps) | Live Groq/Gemini `<900ms` p95 Copilot DAG benchmark & live transcript sanity check | `test_production_truth_and_copilot_integrity.py`, `copilotSanitizer.ts`, `offline_and_a11y.spec.ts` | Live LLM Keys + Render Deploy | Operator | Run live FINEORG/RELIANCE Copilot check; verify `0` leaked reasoning & `<900ms` p95 stage timings |
| **Phase 7** — CI/CD & release gates (`C-04`, `C-05`, `C-09`, `C-13`) | Complete (`0` gaps) | Post-push GitHub Actions 11-shard CI run (`C-13`); live Render worker, `/internal/sync`, & durable EOD snapshot persistence (`C-04`, `C-05`, `C-09`) | `83/105` CI files (`518` verified full-matrix IDs, `517 passed, 1 skipped`), 2 sequential local runs `<=38.07s` (`<45s`), `check_code_invariants.py`, `test_phase12_dual_cloud_state.py` | Git Push + Live Render / GitHub / Azure | Maintainer / Operator | Push `main`; confirm all 11 CI shards + `frontend-quality` + `frontend-e2e` green on GitHub; verify live Render durable sync |

---

## 3. Deployment Configuration Audit (Verified vs. Unverified from Repo)

| Surface | Repository Evidence | Auto-Deploy Behavior on `push` to `main` | Required Operator Check (Unverified from Repo) |
| :--- | :--- | :--- | :--- |
| **Render (`render.yaml`)** | `mil-quant-backend` (`type: web`, `plan: free`, `--workers 1`, `healthCheckPath: /api/v1/health`, `CLOUD_LIGHTWEIGHT_MODE: "true"`, `ENABLE_EMBEDDED_SCHEDULER: "false"`, `14` `sync: false` secrets) | **`autoDeploy` is omitted (defaults to `true` in Render Blueprints)** — pushing `main` triggers Render deploy **before `ci.yml` finishes** unless overridden in Render dashboard. | **Unverified from repo:** Render dashboard Auto-Deploy mode (`After CI Checks Pass` vs `On Commit`), live values of `14` `sync: false` secrets, and whether `MIL_ARTIFACT_SYNC_SECRET` (used by `/internal/sync-champion-artifacts`) is configured alongside `MIL_INTERNAL_SYNC_SECRET`. |
| **Vercel (Frontend)** | **No `vercel.json` or `frontend/vercel.json` in repo** | **Unverified from repo** — standard Vercel Git integration auto-deploys every push to the tracked production branch unless gated by an Ignored Build Step or PR workflow. | **Unverified from repo:** Vercel dashboard Production Branch, Ignored Build Step (`ci.yml` gate), `MIL_UI_ACCESS_TOKEN` / backend proxy env vars, and preview-vs-production promotion settings. |
| **GitHub Actions (`.github/workflows/*.yml`)** | `ci.yml` runs on `push` (`main`), `pull_request` (`main`), `workflow_dispatch`; `cloud_eod_sync.yml`, `cloud_ml_tournament.yml`, `cloud_news_radar.yml`, `render_keepalive.yml` run on `schedule` / `workflow_dispatch` only. | `ci.yml` runs on `push` & `pull_request`; operational workflows do **not** run on `push`. | Verify branch protection (`Require status checks to pass before merging`) and GitHub Actions secrets before eventual push. |

---

## 4. Ordered Release Runbook (Stages 0–7)

> **User Data Protection Rule:** Never reset, overwrite, or truncate `portfolio_accounts`, `watchlist`, `copilot_memory`, `durable_jobs`, or `paper_*` user tables during any stage. Always stop active writers, checkpoint WAL (`PRAGMA wal_checkpoint(TRUNCATE)`), and verify a read-only backup + SHA-256 checksum before mutating `data/market_lab.db` or `data/archive/bhavcopy_15y.milz`.

### Stage 0 — Pre-Push Local Gate & Dashboard Pre-Configuration
- **Prerequisites:** Clean working tree on `main`, no unverified edits.
- **Steps:**
  1. Run `.venv/bin/python scripts/check_code_invariants.py && git diff --check`.
  2. Verify `sha256sum` of `data/market_lab.db`, `data/cloud_seed_snapshot.json.gz`, `data/pit_warehouse_manifest.json`, and `data/archive/bhavcopy_15y.milz`.
  3. Confirm `MIL_OFFLINE_TEST_MODE=1` is **not** set in production env configs (`render.yaml` / Vercel).
  4. **Manual Dashboard Verification (Required, Unverified from Repo):** Before pushing any branch or PR, verify in the **Render dashboard** (Auto-Deploy mode: `After CI Checks Pass` or paused, branch = `main`, `14` `sync: false` secrets + `MIL_ARTIFACT_SYNC_SECRET` populated) and **Vercel dashboard** (Production Branch = `main`, Ignored Build Step / `ci.yml` gate, preview-branch policy, and proxy/auth env vars). Do **not** assume a PR prevents Render/Vercel deployment without confirming these dashboard settings.
- **Stop Condition:** Any invariant failure, dirty worktree, unexpected hash mismatch, or unverified Render/Vercel dashboard auto-deploy settings.
- **Rollback:** Fix locally before pushing.

### Stage 1 — PR-Gated CI Verification & Push (`C-13` / Phase 7)
- **Prerequisites:** Stage 0 passed (including confirmed Render/Vercel dashboard settings); maintainer approves `git push`.
- **Steps:**
  1. **Recommended (PR-first, after Stage 0 dashboard verification):** Push local commits to a release branch and open a PR to `main` (`ci.yml` `pull_request` runs); merge to `main` only after all `11` backend shards, `frontend-quality`, and `frontend-e2e` pass.
  2. **If pushing `main` directly:** Confirm Stage 0 dashboard auto-deploy gating (`After CI Checks Pass` / paused) is active, run `git push origin main`, and wait for all `ci.yml` jobs to turn green before allowing Render/Vercel production deploys.
- **Stop Condition:** Any shard failure, timeout, or premature production deploy triggered before `ci.yml` passes.
- **Rollback:** Revert offending commit on `main` (or close PR); if Render/Vercel auto-deployed prematurely, immediately roll back both dashboards to the previous healthy release.

### Stage 2 — Render & Vercel Deployment + Live Proxy / SSE / Auth Checks (`B-04`, `B-09`, `B-10`, `C-04`, `C-11`)
- **Prerequisites:** Stage 1 `ci.yml` green on GitHub Actions.
- **Steps:**
  1. Allow/trigger backend (`Render`) and frontend (`Vercel`) deployments for the CI-verified commit.
  2. Verify `/api/v1/health`, `/api/auth/session`, `/api/v1/stocks/FINEORG/bundle`, and `/api/v1/events/stream` (SSE `Last-Event-ID` reconnect).
  3. Verify `DurableJobWorker` startup/shutdown logs (`flush_sync()` on shutdown, `C-09`).
- **Stop Condition:** HTTP `5xx` on health/bundle, auth bypass, SSE drop without reconnect, or `RSS > 450 MB`.
- **Rollback:** Roll back Render and Vercel deployments to the previous healthy release; verify `/api/v1/health` and `DurableStateManager` restore on the rolled-back instance.

### Stage 3 — Durable EOD Storage & Stale Snapshot Verification (`C-05`, `C-09`)
- **Blocker Addressed:** Checked-in `data/cloud_seed_snapshot.json.gz` (`2.4 MiB`, schema `24`, data through `2026-11-20`) is intentionally stale until regenerated after Part A.
- **Prerequisites:** Stage 2 healthy; durable state store (`AZURE_STORAGE_CONNECTION_STRING` / `GITHUB_STATE_REPO`) verified active so user tables (`portfolio_accounts`, `watchlist`, `copilot_memory`) are preserved.
- **Steps:**
  1. Confirm `DurableStateManager` restore succeeded (`282+` rows across user tables) before any seed/sync.
  2. Keep `/internal/sync` chunked commit mode active; block snapshot export if any chunk fails (`partial_sync`).
- **Stop Condition:** Any user-table row loss or `partial_sync` chunk failure.
- **Rollback:** Stop active sync writers (`cloud_eod_sync.yml` / `/internal/sync`) and restore user state from the latest verified durable store snapshot (`DurableStateManager`) before retrying.

### Stage 4 — Part A Backfill, Alias Migration, Live Shareholding & Factor Recompute (`A-02`, `A-03`, `A-08`, `A-13`)
- **Prerequisites:** Stages 2–3 healthy; verified SHA-256 backup of `data/market_lab.db`; separate authorization for production DB write.
- **Steps:**
  1. Run authorized Part A OHLCV/TRI backfill (`458,596` recoverable rows) + alias migration + `SHAREHOLDING_HARVEST` (`A-13` live NSE).
  2. Recompute `quant_factors_daily` (`A-03` PIT fundamentals) and `HOLD_CASH` conformal calibration (`A-08`).
  3. Regenerate `data/cloud_seed_snapshot.json.gz` and sync EOD state (`/internal/sync`).
- **Stop Condition:** `PRAGMA integrity_check != ok`, any `EXCHANGE_OFFICIAL` overwrite by vendor data, or `SYNTHETIC_SEED_QUARANTINED` leakage.
- **Rollback:** Stop all active writers (`ENABLE_EMBEDDED_SCHEDULER=false`, pause `cloud_eod_sync.yml` / `DurableJobWorker`), flush/remove any orphaned `-wal`/`-shm` after verifying pre-backfill backup SHA-256 + `PRAGMA integrity_check == ok`, restore `data/market_lab.db` via `os.replace(verified_backup, data/market_lab.db)`, and replay/restore `MUTABLE_USER_TABLES` from `DurableStateManager` so no user state is lost.

### Stage 5 — ML Tournament & Champion Artifact Delivery (`A-05`, `A-06`)
- **Blocker Addressed:** Clean snapshot currently yields `NOT_PROMOTED` (insufficient matured OOS history / below HAC DSR hurdle), leaving deterministic baseline as active champion.
- **Prerequisites:** Stage 4 completed (`NIFTY 50 TRI` & `quant_factors_daily` current).
- **Steps:**
  1. Dispatch `cloud_ml_tournament.yml` (or `scripts/train_and_package_champions.py`).
  2. If a candidate passes all purged CV / HAC DSR / Sharpe hurdles, deliver artifact via `/internal/sync-champion-artifacts` (`MIL_ARTIFACT_SYNC_SECRET`).
  3. If `NOT_PROMOTED`, verify deterministic baseline remains active champion and `/api/v1/models/tournament` displays accurate `age_days` / freshness badge.
- **Stop Condition:** `RUNTIME_FAULT` in tournament preflight or unverified/checksum-mismatched artifact.
- **Rollback:** Keep deterministic baseline active (`model_registry` active pointer unchanged).

### Stage 6 — Live Latency, Hardware & CWV Verification (`A-14`, `B-07`, `B-11`, `B-12`, `B-13`)
- **Prerequisites:** Stages 2–5 complete.
- **Steps:**
  1. Benchmark live Copilot DAG (`A-14`, target `<900ms` p95) and inspect FINEORG/RELIANCE responses for zero reasoning leakage and source/date consistency.
  2. Profile target-device `60fps` screener scroll/sort (`B-11`), `120Hz` pointer + heap snapshots (`B-12`), portfolio tab waterfall (`B-07`), and production CWV LCP/INP/CLS (`B-13`).
- **Stop Condition:** Any reasoning-text leak, `>= 500` error, or severe memory growth across route transitions.
- **Rollback:** Disable affected feature flag / roll back frontend or Copilot release.

### Stage 7 — Authorized Storage Maintenance Window (`Phase 1` / `C-12`)
- **Blockers Addressed:** `data/market_lab.db` (`607.96 MiB` vs `< 380 MB` target) and `data/archive/bhavcopy_15y.milz` (`68.14 MiB` `MILZ0002` vs `35–42 MiB` target) both miss original size targets losslessly.
- **Prerequisites:** Maintainer authorization for maintenance window + explicit decision on unmet targets; verified SHA-256 backups of `data/market_lab.db` and `data/archive/bhavcopy_15y.milz`.
- **Steps:**
  1. **SQLite Safe Compaction:** Stop writers, run dry-run-verified drop of `idx_ohlcv_symbol_date` and `idx_factors_symbol_date` + `VACUUM` (preserving `idx_cd_id`), verify `PRAGMA integrity_check == ok` and all `5` query-plan contracts (`607.96 → 540.32 MiB`). Apply cold-archiving/retention policy only if separately authorized to reach `< 380 MB`.
  2. **Archive Migration (if authorized):** Convert `data/archive/bhavcopy_15y.milz` via `MilzV2Engine.migrate_v2_to_v3(..., keep_backup=True)` using recommended per-symbol **`MILZ0003` `zlib6`** (`68.14 → 50.46 MiB`, `-25.95%`, `O(1)` seek). Retain `.v2.bak` through post-migration smoke check.
- **Stop Condition:** Any integrity/parity/CRC/query-plan failure.
- **Rollback:**
  - **SQLite:** Stop all active writers first (`DurableJobWorker`, API writers, scheduled sync). Either execute Option A online `CREATE INDEX` DDL from `dry_run_sqlite_compaction.py`, or Option B `os.replace(verified_backup, data/market_lab.db)` (after verifying backup SHA-256 + `PRAGMA integrity_check == ok` and clearing stale `-wal`/`-shm`), then reconcile `MUTABLE_USER_TABLES` from `DurableStateManager`.
  - **Archive:** Stop archive readers/writers, run `os.replace(data/archive/bhavcopy_15y.milz.v2.bak, data/archive/bhavcopy_15y.milz)`, and verify `read_toc()` + `read_symbol_records()` + `.v2.bak` SHA-256 match.

---

## 5. Decisions Requiring Explicit Maintainer Authorization

1. **PR-Gated vs. Direct `main` Push (`Stages 0–1`):** Authorize `git push` (`21+` local commits) and confirm whether to use a PR-first merge or configure Render (`After CI Checks Pass`) + Vercel auto-deploy gating before pushing `main`.
2. **Part A Production Backfill & Snapshot Regen (`Stage 4`):** Authorize write execution against `data/market_lab.db` and regeneration of `data/cloud_seed_snapshot.json.gz`.
3. **SQLite `< 380 MB` Retention Policy (`Stage 7`):** Authorize safe compaction (`607.96 → 540.32 MiB`) and decide whether to revise `< 380 MB` or authorize cold-archiving/pruning of historical rows.
4. **MILZ `35–42 MiB` Target & `MILZ0003` `zlib6` Migration (`Stage 7`):** Authorize migrating `data/archive/bhavcopy_15y.milz` to per-symbol `MILZ0003` `zlib6` (`50.46 MiB`, turnover precision intact) and revising the `35–42 MiB` target (or authorizing `zstd`+dictionary).
