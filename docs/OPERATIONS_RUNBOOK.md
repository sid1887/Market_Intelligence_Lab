# Market Intelligence Lab — Operations & Recovery Runbook

**Authoritative Architecture Plan:** [MIL_ENGINEERING_MASTER_PLAN.md](../MIL_ENGINEERING_MASTER_PLAN.md)
**Data Policy:** [MARKET_DATA_POLICY.md](./MARKET_DATA_POLICY.md)
**ML Evaluation Spec:** [ML_EVALUATION_SPEC.md](./ML_EVALUATION_SPEC.md)

---

## 1. Deployment Topology & What Each Check Proves

| Component | Host / Trigger | What a Green Run Proves | What It Does **Not** Prove |
|---|---|---|---|
| **Vercel Frontend + BFF** | Git push to `main` | Next.js build, BFF proxy, and `SessionUnlockGate` UI compiled & deployed | Backend data freshness, factor coverage, or ML model validity |
| **Render API (`mil-quant-backend`)** | Git push to `main` (`render.yaml`) | FastAPI service started (`CLOUD_LIGHTWEIGHT_MODE=true`), hydrated, and passes `/health` | That EOD market prices or ML artifacts were refreshed today |
| **CI (`ci.yml`)** | Push / PR to `main` | Static AST invariants (`check_code_invariants.py`), hermetic pytest suites (`MIL_OFFLINE_TEST_MODE=1`), `tsc --noEmit`, `next build` | Live NSE/yfinance ingestion or production DB state |
| **EOD Sync (`cloud_eod_sync.yml`)** | Scheduled GitHub Action | EOD ingestion, factor recomputation, and public snapshot export ran | Unless snapshot commit & Render hydration succeed, live UI remains on prior session |
| **ML Tournament (`cloud_ml_tournament.yml`)** | Scheduled GitHub Action | Runs `scripts/run_alpha_v3_tournament.py` (`TwoStageTournamentRunner`) and commits `tournament_summary.json` / `precomputed_forecasts.json` | Does **not** run `WalkForwardMLTrainer` or ship `ml_champion_{h}d.joblib` + `.sha256` to Render; live ML serving remains fail-closed (`NOT_PROMOTED` / `UNAVAILABLE`) until those artifacts are trained, promoted, and deployed |

---

## 2. Storage Ownership & Lifecycle Boundaries

- **Public Seed Snapshot (`data/cloud_seed_snapshot.json.gz`)**: Exports only `PUBLIC_SNAPSHOT_ALLOWLIST` (18 public market, reference, and model-registry tables) with schema/checksum metadata and policy-filtered `ohlcv_daily` / `quant_factors_daily` / `screener_latest_mv` rows. Never contains user, portfolio, tradebook, chat, or telemetry tables.
- **Runtime SQLite (`data/market_lab.db`)**: Local/container WAL database hydrated from snapshot on cold start (`src/storage/hydration.py`) and migrated via numbered migrations (`src/storage/migrations.py`, through `0025_ml_trial_ledger`, `PRAGMA user_version = 25`).
- **Durable Private State (`src/storage/durable_state.py`)**: Persists private mutable tables (`user_watchlists`, `portfolio_*`, `real_*`, `copilot_*`, `llm_usage_telemetry`) and encrypted tradebook to configured remote backends (`azure_blob`, `github_repo`).
- **Model Artifacts (`data/models/`)**: Champion `.joblib` estimators + `.sha256` checksums (`ml_champion_{h}d.joblib`, `ml_champion_{h}d.sha256`) with `FEATURE_SCHEMA_VERSION = "v2_xs_rank_8f"`.

---

## 3. Environment Variables (Names Only — Never Commit Values)

- **Backend Auth & Session**: `MIL_API_KEY`, `MIL_UI_ACCESS_TOKEN`, `MIL_INTERNAL_SYNC_TOKEN`, `MIL_OFFLINE_TEST_MODE`
- **Frontend BFF (Server-Only)**: `MIL_API_BASE_URL` / `API_BASE_URL`, `MIL_API_KEY`, `MIL_UI_ACCESS_TOKEN`, `MIL_SESSION_SECRET` (never prefix with `NEXT_PUBLIC_`)
- **Durable State & Encryption**: `MIL_AZURE_STORAGE_CONNECTION_STRING` (or Azure SAS/container vars), `MIL_TRADEBOOK_ENCRYPTION_KEY`
- **LLM Providers**: `GROQ_API_KEY`, `GEMINI_API_KEY`

---

## 4. Incident Runbooks

### 4.1 Stale EOD Data (`STALE_OHLCV_*` / `STALE_FACTORS_*` in `/health`)
1. Check `GET /health` for `latest_ohlcv_date`, `latest_factors_date`, `ohlcv_age_days`, `degraded_reasons`.
2. Inspect the latest `Daily EOD OHLCV & Factors Sync` (`cloud_eod_sync.yml`) run in GitHub Actions.
3. Verify `screener` coverage (`active_universe_count`, `same_session_verified_count`, `latest_available_count`) — do **not** relax `src/data/price_policy.py` to admit `VENDOR_ADJUSTED` or unverified rows.

### 4.2 Snapshot Checksum or Hydration Failure
1. Check `/health` `hydration_status` and Render logs for `storage.hydration` errors.
2. Validate `data/cloud_seed_snapshot.json.gz` in a disposable DB via `hydrate_from_snapshot(DatabaseManager(tmp_db), ...)`.
3. Never regenerate `data/cloud_seed_snapshot.json.gz` from a contaminated DB; verify `PUBLIC_SNAPSHOT_ALLOWLIST` and `sql_verified_live_analytics_filter` pass before committing.

### 4.3 Partial Screener Coverage (`same_session_verified_count < active_universe_count`)
1. Default `screen_mode="common_session"` strictly shows symbols with verified OHLCV + non-orphaned factors on the common latest session.
2. Use `screen_mode="latest_available"` (UI `Latest Available` toggle) to inspect older verified symbols with explicit `trading_date (-Nd)` age badges.
3. Run a read-only gap manifest on `ohlcv_daily` grouped by `(source, provenance_class, data_status, price_basis, is_eligible_for_live_analytics)` before any backfill.

### 4.4 Invalid or Withheld ML Forecast (`NOT_PROMOTED` / `UNAVAILABLE` / `WITHHELD`)
1. `WalkForwardMLTrainer.predict_for_symbol` fails closed when: no `is_champion = 1` row exists, `ml_champion_{h}d.joblib`/`.sha256` is missing or mismatches, cross-sectional panel `< 5` verified symbols, or `validate_forecast_plausibility` rejects out-of-range/implausible outputs.
2. Re-run `WalkForwardMLTrainer.run_training_tournament()` on verified data to produce matched `.joblib` + `.sha256` artifacts.

### 4.5 Copilot Provider Quota / Stream Errors
1. Check authenticated `GET /api/v1/copilot/usage` (via BFF `/api/copilot/usage`) for Groq/Gemini request headroom and `CopilotKnowledgeDistiller.get_distillation_stats()`.
2. Backend SSE `stage: "error"` emits `error_code: "COPILOT_STREAM_ERROR"` without leaking stack traces; `CopilotDrawer.tsx` unlocks UI state and falls back to `/api/copilot/deliberate` on network/proxy cutoff.

### 4.6 Local Startup (Offline / Hermetic)
```bash
# Backend (hermetic offline mode)
MIL_OFFLINE_TEST_MODE=1 PYTHONPATH=. ./.venv/bin/uvicorn src.api.main:app --reload --port 8000

# Frontend
cd frontend && npm run dev

# Verification gate
./.venv/bin/python scripts/check_code_invariants.py
MIL_OFFLINE_TEST_MODE=1 PYTHONPATH=. ./.venv/bin/pytest tests/test_phase4_recovery_and_freshness.py --tb=short -q
cd frontend && npx tsc --noEmit && npm run build
```
