# Part A Verified Historical Data Readiness Audit & Disposable Dry-Run

**Date:** `2026-12-26`  
**Baseline Commit:** `a567217` (`1` commit ahead of `origin/main` `c6e2519`; CI `#55` & EOD `#19` `51813732708` passed on `c6e2519`)  
**Scope:** Workstream Part A (`A-02`, `A-03`, `A-08`, `A-13`, `C-05`, `C-09`) — Read-only audit, root-cause diagnostics, reproducible disposable dry-run (`scripts/dry_run_part_a_readiness.py`), durable snapshot strategy, and production execution/rollback plan.  
**Safety:** Zero mutations to `data/market_lab.db`, `data/cloud_seed_snapshot.json.gz`, `data/pit_warehouse_manifest.json`, or `data/archive/bhavcopy_15y.milz` (all 4 SHA-256 hashes verified unchanged before and after). No commits pushed, no workflows dispatched, no models promoted.

---

## 1. Read-Only Readiness Audit

### 1.1 Hydrated Durable Snapshot (`data/cloud_seed_snapshot.json.gz`, dated `2026-12-12`)
Hydrated into an isolated disposable DB (`/tmp/parta_audit_*/hydrated.db`) via `hydrate_from_snapshot`:
- **`ohlcv_daily` (by provenance):**
  - `EXCHANGE_OFFICIAL / final_settled / NSE_BHAVCOPY_ARCHIVE`: `9,621` rows, `176` symbols (`2026-06-08 .. 2026-11-20`)
  - `EXCHANGE_OFFICIAL / VERIFIED / NSE_BHAVCOPY_ARCHIVE`: `90` rows, `45` symbols (`2026-10-29 .. 2026-10-30`)
  - `EXCHANGE_OFFICIAL / VERIFIED / nse_bhavcopy`: `5` rows, `1` symbol (`2026-10-29 .. 2026-11-04`)
  - `VENDOR_OBSERVED / provisional_vendor / yfinance_expander`: `25,075` rows, `1,141` symbols (`2026-11-09 .. 2026-12-11`) — **excluded from research/training**
  - **Research-eligible OHLCV (`sql_verified_research_filter`):** `9,716` rows, `177` symbols (`2026-06-08 .. 2026-11-20`)
- **`index_daily` (`NIFTY 50`):**
  - `PRI`: `125` rows (`2026-06-08 .. 2026-12-04`)
  - `TRI`: `96` rows (`2026-06-08 .. 2026-10-23`) — **stale after `2026-10-23`**
- **`corporate_actions` / `corporate_action_adjustments`:** `6,985` rows (`390` symbols, `1994-06-03 .. 2026-11-20`) / `4,599` rows (`385` symbols, `1995-10-04 .. 2026-11-20`)
- **`shareholding_patterns`:** `475` rows, `475` symbols, `source='yfinance_pit'`, `period_end_date='2026-10-01'`, `eligible_from_date='2026-10-22'` (`0` `NSE_SHAREHOLDING_OFFICIAL` rows)
- **`fundamental_factors_daily`:** `1,388` rows, `1,153` symbols (`2024-10-23 .. 2026-11-22`)
- **`quant_factors_daily`:** `11,381` rows, `1,141` symbols (`2026-11-30 .. 2026-12-11`) — **all `11,381` rows sit on `VENDOR_OBSERVED` OHLCV dates**:
  - Research-eligible factor rows: **`0`** (`0` symbols)
  - `pure_official_lookback(21/50/61/200)`: **`0` / `0` / `0` / `0`**
  - Result: `train_and_package_champions.py` fails closed with `INSUFFICIENT_DATA:NO_VERIFIED_FACTORS`.

### 1.2 Local Warehouse (`data/market_lab.db`, Read-Only) & Cold Archive (`data/archive/bhavcopy_15y.milz`)
- **`data/market_lab.db` (`ohlcv_daily`):**
  - `EXCHANGE_OFFICIAL`: `10,300` (`NSE_BHAVCOPY_ARCHIVE`, `182` syms, `2026-06-08..2026-11-20`), `3,415` (`exchange_eod`, `1,141` syms, `2026-12-01..2026-12-04`), `374` (`nse_mcp`, `1` sym, `2024-11-28..2026-06-05`), `90` (`NSE_BHAVCOPY_ARCHIVE VERIFIED`, `45` syms), `5` (`nse_bhavcopy VERIFIED`, `1` sym).
  - `VENDOR_ADJUSTED` (**excluded by `sql_verified_research_filter`**): `284,319` (`NSE_BHAVCOPY_ARCHIVE`, `2,891` syms, `2026-06-08..2026-11-20`), `314,153` (`exchange_eod`, `1,143` syms, `2024-11-28..2026-12-01`), `44,510` (`nse_bhavcopy`, `122` syms), `17,596` (`nse_mcp`, `49` syms), `121` (`cm_udiff`), `91` (Zomato alias), `1` (`INTERNAL_SYNC`, plus `1` `QUARANTINED`).
  - `VENDOR_OBSERVED`: `5,699` (`yfinance_expander provisional_vendor`, `1,141` syms, `2026-12-07..2026-12-11`), `1,985` (`yfinance_reconciled`), `1,016` (`yfinance`).
  - `YFINANCE_BACKFILL` / `THIRD_PARTY_PROXY`: `4,066` / `3`.
  - **Research-eligible OHLCV:** `9,716` rows, `177` symbols (`2026-06-08 .. 2026-11-20`).
- **`data/market_lab.db` (`quant_factors_daily`):** `688,114` total rows (`2,977` symbols, `2024-11-28..2026-12-11`), of which **`9,716` rows (`177` symbols)** join to research-eligible OHLCV:
  - `pure_official_lookback(21)`: `6,929` rows (`126` symbols)
  - `pure_official_lookback(50)`: `3,463` rows (`110` symbols)
  - `pure_official_lookback(61)`: `2,294` rows (`102` symbols)
  - `pure_official_lookback(200)`: **`0` rows (`0` symbols)**
- **`data/market_lab.db` (`index_daily` `NIFTY 50`):** `PRI` `4,721` rows (`2007-09-17..2026-12-11`); `TRI` `498` rows (`2024-10-21..2026-10-23`).
- **`data/archive/bhavcopy_15y.milz`:** `2,980` symbols, `2,932,380` rows (`2011-01-03..2026-12-01` for long-listed names); 5-symbol sample (`HAL, HDFCBANK, INFY, RELIANCE, TCS`) shows `17,817 / 17,839` rows tagged `VENDOR_ADJUSTED` vs `16` `EXCHANGE_OFFICIAL` and `6` `DELAYED_VENDOR`.
- **`data/raw/bhavcopies/`:** `1,303` cached official NSE Bhavcopy `.zip` archives on disk (`2020-01..2024-10` and `2026-06-08..2026-11-20`). Gap `2024-11..2026-06-05` and post-`2026-11-20` sessions require authorized `NSEArchiveFetcher` fetch during production Part A.

---

## 2. Live Render Diagnostics (`same_session_verified_count = 1` & `eps_growth_yoy` Warning)

### 2.1 Why Live Screener Reports `1 / 1,153` Same-Session Verified Symbols
In `src/api/main.py` (`_compute_screener_coverage`, lines `703–788`):
- `latest_date` is `MAX(q.trading_date)` across `quant_factors_daily q JOIN ohlcv_daily o` satisfying `sql_verified_live_analytics_filter("o")`.
- `same_session_verified_count` counts distinct active `EQ` symbols that have a `quant_factors_daily` row on that exact `latest_date` (`2026-12-24` on Render), whereas `latest_available_count` (`1,144`) counts symbols with a row on `q.trading_date <= latest_date`.
- EOD `#19` synced `1,227` OHLCV bars and `150` factor rows, leaving only **`1` symbol (`HAL`)** with a `quant_factors_daily` row on `2026-12-24` (while `1,144` symbols remain on earlier dates `<= 2026-12-24`). Consequently `common_session` mode returns `1` row and `is_stale = True` (`1 < 1153 * 0.5`).

### 2.2 Root Cause & Fix of `no such column: eps_growth_yoy`
In `src/api/routes_internal.py` (`export_state_endpoint`, lines `229–295`) and `scripts/cloud_worker.py` (`bootstrap_worker_db`, lines `249–282`):
- `quant_factors_daily` has `roe_pct`, `opm_pct`, `debt_to_equity`, `ttm_pe`, `trading_date`, **not** `eps_growth_yoy` (which lives on `fundamental_factors_daily` in `src/storage/schema.sql:166`).
- **Fixed locally:** `routes_internal.py` now queries `quant_factors_daily` for `roe_pct/opm_pct/debt_to_equity/ttm_pe` and separately queries `fundamental_factors_daily` (guarded by `sqlite_master` existence check) for `eps_growth_yoy` and fallback metrics, merging by `symbol` without discarding metrics when `fundamental_factors_daily` is absent or empty. `cloud_worker.py` now updates `quant_factors_daily` without `eps_growth_yoy` and updates `fundamental_factors_daily.eps_growth_yoy` separately.
- **Verified by:** `test_internal_export_state_fundamentals_eps_growth_yoy_and_missing_fallback` and `test_runtime_snapshot_preserves_fundamentals_and_user_tables` in `tests/test_phase12_dual_cloud_state.py`.

---

## 3. Reproducible Part A Disposable Dry-Run (`scripts/dry_run_part_a_readiness.py`)

Executed against a consistent `sqlite3.Connection.backup` clone of `data/market_lab.db` in `/tmp/parta_dry_run/market_lab_parta.db` (`duration_sec = 1432.38s`):
1. **Cached Official Bhavcopy Inventory (`data/raw/bhavcopies/`, `1,303` zips total):**
   - `2020`: `250` zips (`cm01JAN2020bhav.csv.zip..cm31DEC2020bhav.csv.zip`)
   - `2021`: `248` zips (`cm01JAN2021bhav.csv.zip..cm31DEC2021bhav.csv.zip`)
   - `2022`: `248` zips (`cm03JAN2022bhav.csv.zip..cm30DEC2022bhav.csv.zip`)
   - `2023`: `245` zips (`cm02JAN2023bhav.csv.zip..cm29DEC2023bhav.csv.zip`)
   - `2024`: `197` zips (`cm01JAN2024bhav.csv.zip..BhavCopy_NSE_CM_0_0_0_20241018_F_0000.csv.zip`)
   - `2026`: `115` zips (`BhavCopy_NSE_CM_0_0_0_20260608_F_0000.csv.zip..BhavCopy_NSE_CM_0_0_0_20261120_F_0000.csv.zip`)
   - **Missing `2024+` sessions vs `NIFTY 50 PRI` (`2024-01-01..2026-12-11`):** `417` sessions (`2024-10-21..2026-06-05` and `2026-11-23..2026-12-11`, plus post-`2026-12-11` EOD sessions through `2026-12-24`) require NSE download during authorized production Part A.
2. **Official Ingestion (`312` zips: `2024` + `2026`) & Exact Row Reconciliation:**
   - `before_research_eligible = 9,716` (`177` symbols)
   - `input_parsed_raw = 271,641` (`duplicate_in_input = 0`, `ignored_by_conflict = 0`, `quarantined = 0`)
   - `updated_existing_official_keys = 9,711`, `untouched_preexisting_official_keys = 5`, `inserted_new_keys = 261,930`
   - `expected_final_research_eligible = 9,716 + 261,930 = 271,646` == `actual_final_research_eligible = 271,646` (`exact_match = true`).
3. **Factor Recomputation (`VectorizedFactorCalculator.compute_for_all_parallel`):**
   - Recomputed `quant_factors_daily` across all `1,153` active `EQ` symbols.
4. **Before vs After Metrics (Disposable DB):**

| Metric | Before | After (`2024` + `2026` Cached Zips) | Delta |
| :--- | ---: | ---: | ---: |
| Research-eligible `ohlcv_daily` rows / symbols | `9,716` / `177` | **`271,646` / `1,147`** | `+261,930` / `+970` |
| Research-eligible `quant_factors_daily` rows / symbols | `9,716` / `177` | **`271,646` / `1,147`** | `+261,930` / `+970` |
| `pure_official_lookback(21)` rows / symbols | `6,929` / `126` | **`248,769` / `1,135`** | `+241,840` / `+1,009` |
| `pure_official_lookback(50)` rows / symbols | `3,463` / `110` | **`216,299` / `1,104`** | `+212,836` / `+994` |
| `pure_official_lookback(61)` rows / symbols | `2,294` / `102` | **`204,232` / `1,092`** | `+201,938` / `+990` |
| `pure_official_lookback(200)` rows / symbols | `0` / `0` | **`77,889` / `780`** | `+77,889` / `+780` |

5. **Separated Runtime Seed vs Research Snapshot Hydration:**
   - **Runtime seed (`export_cloud_snapshot(..., max_ohlcv_days=45, max_factor_days=10)`):** **`2.954 MiB`** (`< 4.5 MB` target = `true`), preserves `MUTABLE_USER_TABLES` (`portfolio_accounts`, `user_watchlists`) and `fundamental_factors_daily` (`eps_growth_yoy` verified).
   - **Research snapshot (`export_research_snapshot(..., max_ohlcv_days=750, max_factor_days=500)`):** **`18.77 MiB`**, `research_only=True` (`EXCHANGE_OFFICIAL` only); hydrated cleanly into an empty runner DB (`HYDRATED_RESEARCH_SNAPSHOT`, `verified_symbol_count=1,147`, `verified_factor_count=271,646`, `nifty50_tri_count=498`).
6. **Real ML Preflight & Evaluation (`scripts/train_and_package_champions.py:run_and_verify` with `--research-snapshot-path`):**
   - `5D` and `20D` completed `WalkForwardMLTrainer` evaluation (`NOT_PROMOTED`), while `60D` was **skipped** inside `run_training_tournament` (`31,459` rows across `36` unique dates `< 50` required; `tournament_status = PARTIAL_INSUFFICIENT_DATA` after the preflight alignment fix):
     - `5D`: `Ridge`, `rank_ic = 0.0332`, `samples = 70,596` (`93` dates) → `evaluation_status = COMPLETED`, `NOT_PROMOTED`
     - `20D`: `Ridge`, `rank_ic = 0.0861`, `ic_ir = 1.68`, `hit_rate_pct = 55.15%`, `top_decile_spread_bps = 209.5`, `samples = 41,869` (`76` dates, `2026-06-08..2026-09-22`) → `evaluation_status = COMPLETED`, `NOT_PROMOTED`
     - `60D`: `31,459` rows, `36` dates (`2026-06-08..2026-07-28`, `NIFTY 50 TRI`) → `evaluation_status = SKIPPED_INSUFFICIENT_DATA` (`UNIQUE_DATES_36_LT_50`) → `NOT_PROMOTED`

   - **60D Minimum Continuous Official Data Requirement (Batch 2):**
     - `NIFTY 50 TRI` in `data/market_lab.db` covers `2024-10-21..2026-10-23` (`498` rows, including `200` sessions in `2026-01-01..2026-10-23`). Cached `2020..2024-10-18` Bhavcopy zips have `0` overlap with `NIFTY 50 TRI` and therefore cannot extend `60D` labeled dates.
     - With `n_folds=5` and `embargo=60`, `WalkForwardMLTrainer` requires `n_dates >= 73` distinct `60D`-labeled dates for `>= 1` feasible fold (`fold_size = n_dates // 6`, `test_start_idx = fold_size + 60 < n_dates`), which requires **`133` continuous sessions** (`73 + 60`) of aligned `EXCHANGE_OFFICIAL` OHLCV + `NIFTY 50 TRI` — i.e., `37` additional aligned sessions beyond the current `96`-session `2026-06-08..2026-10-23` overlap (e.g., `2026-04-10..2026-06-05`, where `NIFTY 50 TRI` is already present, or `2026-10-26..2026-12-16` TRI + OHLCV). All `417` missing sessions are **not** required for the minimum `60D` evaluation, though full Part A recovery remains required for multi-year `60D` OOS/DSR promotion.

---

## 4. Workflow Integration, Authoritative Sources & Rehearsal Results

### 4.1 Scheduled ML Workflow Integration (`.github/workflows/cloud_ml_tournament.yml`)
- **Manifest & Fetcher:** [`data/research_snapshot_manifest.json`](file:///home/siddharth/Desktop/Market_Intelligence_Lab/data/research_snapshot_manifest.json) + [`scripts/fetch_research_snapshot.py`](file:///home/siddharth/Desktop/Market_Intelligence_Lab/scripts/fetch_research_snapshot.py) fetch `cloud_research_snapshot.json.gz` from `AZURE_STORAGE_CONNECTION_STRING` (`milstatearchive74b8/mil-durable-state`) or `MIL_RESEARCH_SNAPSHOT_URL`, verifying `dataset_version`, file `sha256`, and embedded `__metadata__.checksum` before hydration.
- **Fail-Closed Contract (No Silent Runtime Fallback):** `cloud_ml_tournament.yml` now passes `--research-snapshot-path /tmp/mil_research_snapshot.json.gz --research-manifest-path data/research_snapshot_manifest.json --require-research-snapshot` (removing `--snapshot-path data/cloud_seed_snapshot.json.gz`). With the checked-in `PENDING_PART_A_AUTHORIZATION` manifest, `fetch_research_snapshot.py` exits `2` (`RESEARCH_SNAPSHOT_UNCONFIGURED`) and `train_and_package_champions.py --require-research-snapshot` fails closed as `INSUFFICIENT_DATA` (`is_runtime_fault=True`) without falling back to the 10-day runtime seed.
- **Authoritative Sources by Consumer:**
  - **Render Cold-Start Serving:** `data/cloud_seed_snapshot.json.gz` (`< 4.5 MB`, `max_ohlcv_days=45, max_factor_days=10`), preserving `MUTABLE_USER_TABLES` via `hydrate_from_snapshot`.
  - **GitHub ML Tournament (`cloud_ml_tournament.yml`):** Azure Blob `mil-durable-state/cloud_research_snapshot.json.gz` pinned by `data/research_snapshot_manifest.json` (`research_only=True`, `max_ohlcv_days=750, max_factor_days=500`).

### 4.2 Exact Workflow CLI Rehearsal & 60D Discrepancy Resolution (`5D / 20D / 60D` on Fresh Runner DB)
Executed `fetch_research_snapshot.py` + `train_and_package_champions.py --require-research-snapshot` against disposable `/tmp/parta_dry_run/cloud_research_candidate.json.gz` (`SHA-256: 0c887e49...`, `verified_symbol_count=1,147`, `verified_factor_count=271,646`, `nifty50_tri_count=498`):

| Horizon | Preflight Rows / Unique Dates | Date Range | Best Model | OOS Rank IC | IC IR | Hit Rate | Top-Decile Spread | Actual Execution & Gate Verdict |
| :--- | ---: | :--- | :--- | ---: | ---: | ---: | ---: | :--- |
| **5D** | `70,596` / `93` dates (`1,102` syms) | `2026-06-08..2026-10-15` | `Ridge` | `0.0332` | `0.53` | `52.19%` | `26.6 bps` | **Evaluated** → `NOT_PROMOTED` (insufficient OOS/DSR span) |
| **20D** | `41,869` / `76` dates (`1,065` syms) | `2026-06-08..2026-09-22` | `Ridge` | `0.0861` | `1.68` | `55.15%` | `209.5 bps` | **Evaluated** → `NOT_PROMOTED` (insufficient OOS/DSR span) |
| **60D** | `31,459` / **`36` dates** (`957` syms, `NIFTY 50 TRI`) | `2026-06-08..2026-07-28` | `—` | `—` | `—` | `—` | `—` | **Skipped inside `run_training_tournament`** at [`ml_trainer.py:885`](file:///home/siddharth/Desktop/Market_Intelligence_Lab/src/quant/ml_trainer.py#L883-L886) (`n_dates=36 < n_folds*10=50`) → `NOT_PROMOTED` |

- **Why the earlier report (`94cadf1`) appeared inconsistent:** `60D` passed `train_and_package_champions.py` preflight (`31,459 >= 100` rows), so `trainable_horizons = [5, 20, 60]`; `WalkForwardMLTrainer.run_training_tournament` then evaluated `5D` and `20D` (`n_dates >= 50`) while silently skipping `60D` (`36 < 50`) and returning `tournament_status = "COMPLETED"`, `status = "NOT_PROMOTED"`.

### 4.3 Confirmed vs Estimated Production Scope
- **Confirmed locally recoverable (on disk in `data/raw/bhavcopies/`):** `271,641` official bars (`261,930` new + `9,711` upgrades) across `312` cached `2024`+`2026` zips (plus `991` `2020..2023` zips if deeper history is needed).
- **Confirmed missing OHLCV sessions requiring NSE download:** `417` sessions (`2024-10-21..2026-12-11` vs `NIFTY 50 PRI`), plus `~9` post-`2026-12-11` EOD sessions through `2026-12-24` (estimated `~450k–490k` official bars).
- **Confirmed missing `NIFTY 50 TRI` sessions:** `34` sessions in `market_lab.db` (`2026-10-26..2026-12-11`), plus `~9` post-`2026-12-11` sessions (`~43` total).

---

## 5. Production Execution Sequence, Scope, Rollback & Acceptance Criteria

### 5.1 Estimated Scope
- **OHLCV Backfill:** ~`458,596` recoverable `EXCHANGE_OFFICIAL` bars across `~504+` sessions (`2024-11-28..2026-12-24`) using `NSEArchiveFetcher` (cached `2026-06..2026-11` + NSE fetch for `2024-11..2026-06` and `2026-11-21..2026-12-24`).
- **Benchmark TRI:** `IndexClient` fetch for `NIFTY 50 TRI` (`2026-10-24..2026-12-24`, `~43` missing sessions).
- **Factors & Fundamentals:** `VectorizedFactorCalculator.compute_for_all_parallel` across `1,153` active `EQ` symbols + `NSE_SHAREHOLDING_OFFICIAL` harvest + fix `routes_internal.py:233` `eps_growth_yoy` query.
- **Snapshot & Sync:** `export_cloud_snapshot(..., max_ohlcv_days=45..60)` (`< 4.5 MB`) + `verify_exported_snapshot_metadata` + authorized push/upload + Render sync.

### 5.2 Production Execution Sequence (Requires Maintainer Authorization)
1. **Backup:** Online SQLite backup of `data/market_lab.db` + SHA-256 checksums of `market_lab.db`, `cloud_seed_snapshot.json.gz`, `pit_warehouse_manifest.json`, and `bhavcopy_15y.milz`; export `DurableStateManager` user-state backup before any DB swap.
2. **Stage A1 (Official OHLCV & TRI):** Run authorized `NSEArchiveFetcher` + `upsert_ohlcv_records_with_stats` (`EXCHANGE_OFFICIAL / final_settled / RAW_EXCHANGE`) for `2024-11-28..2026-12-24`, and `IndexClient` for `NIFTY 50 TRI` through latest settled session.
3. **Stage A2 (CA & Factors):** Run `CorporateActionsManager` adjustment check + `VectorizedFactorCalculator.compute_for_all_parallel` for all `1,153` active `EQ` symbols.
4. **Stage A3 (Snapshot & Durable Publish):** Export candidate snapshot (`max_ohlcv_days=45..60`, verify `< 4.5 MB` and `verify_exported_snapshot_metadata`), verify cold-start hydration on a scratch DB, then publish to durable runtime store / authorized git commit.
5. **Stage A4 (Render Sync & ML Preflight):** Sync verified bars/factors to Render (resolving `1/1,153` same-session coverage), then run `train_and_package_champions.py` preflight against the full historical store before dispatching `cloud_ml_tournament.yml`.

### 5.3 Backup & Rollback Plan
- **DB Rollback:** Restore pre-Part-A SQLite online backup (`market_lab.db.bak_<ts>`) and verify `PRAGMA integrity_check = ok` and SHA-256 match.
- **User State Preservation:** `MUTABLE_USER_TABLES` are never truncated by `hydrate_from_snapshot`; restore from `DurableStateManager` pre-cutover export if any schema/table anomaly occurs.
- **Snapshot Rollback:** Revert `data/cloud_seed_snapshot.json.gz` (or Azure Blob object version) to prior `38c923ca...` and re-run `hydrate_from_snapshot` on a scratch DB.

### 5.4 Minimum Production Dataset Acceptance Criteria
- `PRAGMA integrity_check = ok`, `0` FK violations, protected archive (`bhavcopy_15y.milz`) unchanged unless separately authorized.
- `pure_official_lookback(21/50/61/200) > 0` across active `EQ` universe (`>= 780` symbols at `200d` already proven on disposable `2024+2026`); `NIFTY 50 TRI` aligned through latest settled session.
- Render `/api/v1/screener` `same_session_verified_count >= 50%` of `1,153` active `EQ` symbols (`is_stale = false`).
- `cloud_seed_snapshot.json.gz` `< 4.5 MB`, `verified_factor_count > 0`, `verify_exported_snapshot_metadata` passes, `MUTABLE_USER_TABLES` preserved.
- `research_snapshot_manifest.json` populated (`dataset_version`, `sha256`, `metadata_checksum`) and `train_and_package_champions.py --require-research-snapshot` passes `_assess_horizon_trainability` (`>= 200` rows, `>= 50` distinct labeled dates, `>= 1` feasible walk-forward fold) for **all three horizons (`5D`, `20D`, `60D`)** with `tournament_status = COMPLETED` (minimum `>= 133` continuous aligned OHLCV + TRI sessions for `60D` fold feasibility) before any promotion decision.

## 6. Approval A Staging Close-Out (`4fb187e`, `2026-12-26`)
- **Command & Reproducibility:** `.venv/bin/python scripts/run_parta_staging.py` (commit `4fb187e`, reading `data/market_lab.db` read-only + `data/raw/bhavcopies/2024` & `2026`, writing persistent backup to `/home/siddharth/Desktop/mil_parta_backups/parta_20261226T060643Z/` and staging artifacts to `/tmp/mil_parta_staging/`), followed by `MIL_ALLOW_LIVE_INGEST=1` close-out (`config/settings.json` unchanged in git).
- **Skipped Factor Symbol (`1 / 1,153`):** `AMARAJABAT` (`Amara Raja Energy & Mobility Ltd.`, renamed `ARE&M` on NSE, `ohlcv_count = 0`). Confirmed `research_eligible_ohlcv_missing_factors = 0` (zero eligible official OHLCV rows lack factors).
- **Post-`2026-12-11` OHLCV & TRI Recovery (Staging Only):**
  - `IndexClient.sync_index_history('Nifty 50', '2026-10-24', '2026-12-26')`: `43` `NIFTY 50 TRI` + `43` `PRI` records synced (`0` rejected) → `NIFTY 50 TRI` = `541` rows (`2024-10-21..2026-12-24`).
  - `NSEArchiveFetcher` (`2026-12-14..2026-12-24`, `9` sessions): `10,009` `EXCHANGE_OFFICIAL` bars (`0` conflicts, `0` quarantined) → total `research_eligible_ohlcv` = **`659,279` rows, `1,147` symbols (`2024-01-01..2026-12-24`)**.
  - `pure_official_lookbacks`: `21d = 636,330` (`1,147` syms), `50d = 603,207` (`1,127` syms), `61d = 590,840` (`1,117` syms), `200d = 445,074` (`995` syms).
- **Final Staging Snapshots:** Runtime seed **`2.892 MiB`** (`< 4.5 MB`, `MUTABLE_USER_TABLES` preserved); Research snapshot **`42.526 MiB`** (`SHA-256: 8b1554c567aba04b8dbf8cee3b28d49d50c97ad3b175921ac7a349dd80ca1d2f`, `metadata_checksum: ff6bc4da6da2266a6e8b2aa2c925c9f8056987b0651adfec2a3db186df011548`).
- **Actual `5D / 20D / 60D` Trainer on Fresh Hydrated DB (`tournament_status = COMPLETED`, `status = NOT_PROMOTED`):**

| Horizon | Date Range | Samples / Symbols | Best Model | OOS Rank IC | IC IR | Hit Rate | Top-Decile Spread | Verdict |
| :--- | :--- | ---: | :--- | ---: | ---: | ---: | ---: | :--- |
| **5D** | `2024-10-21..2026-11-06` | `365,362` / `1,119` (`508` dates, `5` folds) | `Ridge` | `0.0395` | `0.36` | `52.12%` | `+55.8 bps` | `COMPLETED` → `NOT_PROMOTED` |
| **20D** | `2024-10-21..2026-09-23` | `322,842` / `1,090` (`478` dates, `5` folds) | `HistGradientBoosting` | `0.0052` | `0.06` | `49.11%` | `-27.8 bps` | `COMPLETED` → `NOT_PROMOTED` |
| **60D** | `2024-10-21..2026-06-01` | `221,209` / `975` (`398` dates, `5` folds) | `ElasticNet` | `-0.0076` | `-0.08` | `49.14%` | `-43.3 bps` | `COMPLETED` → `NOT_PROMOTED` |
