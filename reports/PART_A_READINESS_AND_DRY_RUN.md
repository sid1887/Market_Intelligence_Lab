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

### 2.2 Root Cause & Impact of `no such column: eps_growth_yoy`
In `src/api/routes_internal.py` (`export_state`, lines `232–253`):
```sql
SELECT symbol, roe_pct, opm_pct, debt_to_equity, ttm_pe, eps_growth_yoy, trading_date
FROM quant_factors_daily
```
- `eps_growth_yoy` exists on `fundamental_factors_daily` (`src/storage/schema.sql:166`), **not** on `quant_factors_daily`.
- `pd.read_sql_query` raises `sqlite3.OperationalError: no such column: eps_growth_yoy`, which is caught at `routes_internal.py:252` with a warning log and forces `latest_fundamentals = []` (`0` rows).
- **Actual Impact:** Every `GET /api/v1/internal/export-state` call from `scripts/cloud_worker.py` (`bootstrap_worker_db`, line `259`) silently drops all fundamental metrics (`roe_pct`, `opm_pct`, `debt_to_equity`, `ttm_pe`, `eps_growth_yoy`) during EOD worker state bootstrap. Fixing this query (reading from `fundamental_factors_daily` or dropping the missing column on `quant_factors_daily`) is a clean follow-up alongside Part A.

---

## 3. Reproducible Part A Disposable Dry-Run (`scripts/dry_run_part_a_readiness.py`)

Executed against a consistent `sqlite3.Connection.backup` clone of `data/market_lab.db` in `/tmp/parta_dry_run/market_lab_parta.db` (`duration_sec = 1142.41s`):
1. **Official Ingestion (`data/raw/bhavcopies/2026`, `115` zips `2026-06-08..2026-11-20`):**
   - `parsed_official_bars = 119,330` (`inserted_or_updated = 119,330`, `ignored_by_conflict = 0`, `quarantined = 0`).
   - Upgraded `VENDOR_ADJUSTED` rows across `1,141` active `EQ` symbols to `EXCHANGE_OFFICIAL / final_settled / RAW_EXCHANGE`.
2. **Factor Recomputation (`VectorizedFactorCalculator.compute_for_all_parallel`):**
   - Recomputed `quant_factors_daily` across all `1,153` active `EQ` symbols.
3. **Before vs After Metrics (Disposable DB):**

| Metric | Before | After (2026 Cached Zips) | Delta |
| :--- | ---: | ---: | ---: |
| Research-eligible `ohlcv_daily` rows / symbols | `9,716` / `177` | **`119,335` / `1,142`** | `+109,619` / `+965` |
| Research-eligible `quant_factors_daily` rows / symbols | `9,716` / `177` | **`119,335` / `1,142`** | `+109,619` / `+965` |
| `pure_official_lookback(21)` rows / symbols | `6,929` / `126` | **`96,583` / `1,127`** | `+89,654` / `+1,001` |
| `pure_official_lookback(50)` rows / symbols | `3,463` / `110` | **`64,391` / `1,088`** | `+60,928` / `+978` |
| `pure_official_lookback(61)` rows / symbols | `2,294` / `102` | **`52,784` / `1,042`** | `+50,490` / `+940` |
| `pure_official_lookback(200)` rows / symbols | `0` / `0` | **`0` / `0`** | Needs `2024-11..2026-06` NSE fetch |

4. **Candidate Snapshot & Cold-Start Hydration Verification:**
   - `export_cloud_snapshot(..., max_ohlcv_days=120)` produced `/tmp/parta_dry_run/cloud_seed_candidate.json.gz` at **`5.328 MiB`** (`5,586,423` bytes) — **exceeds the `< 4.5 MB` target** at `120` days; `max_ohlcv_days=60` (or `45`, matching `full_spectrum_harvester.py`) is required to keep the runtime seed `< 4.5 MB`.
   - `hydrate_from_snapshot` into a fresh `cold_start_hydrated.db` returned `True`, hydrated `119,335` research-eligible OHLCV rows (`1,142` symbols) and `5,644` research-eligible factor rows (`1,131` symbols, `2026-11-16..2026-11-20`), and **preserved pre-existing `MUTABLE_USER_TABLES`** (`portfolio_accounts` & `user_watchlists` verified intact).
5. **Real ML Preflight (`scripts/train_and_package_champions.py:run_and_verify`):**
   - **Candidate Snapshot (`HYDRATED_SNAPSHOT`, `verified_factor_count=5,644`, `nifty50_tri_count=96`):**
     - `NO_VERIFIED_FACTORS` blocker **cleared**.
     - `5D`: `ElasticNet` (`rank_ic = 0.0235`, `54,479` samples) -> `NOT_PROMOTED`.
     - `20D`: `HistGradientBoosting` (`rank_ic = 0.0230`, `25,208` samples) -> `NOT_PROMOTED`.
     - `60D`: **`INSUFFICIENT_DATA:TRAINABLE_ROWS_0`** — because `export_cloud_snapshot` hardcodes `LIMIT 10` factor days (`src/storage/cloud_snapshot.py:144`), leaving `0` factor rows with `>= 60` future trading sessions in the snapshot.
   - **Full Disposable DB (`EXISTING_DB`, `verified_factor_count=119,335`, `nifty50_tri_count=498`):**
     - All 3 horizons (`5D`, `20D`, `60D`) **passed preflight** and ran `WalkForwardMLTrainer`: `5D` `ElasticNet` (`rank_ic = 0.0235`, `54,479` samples), `20D` `HistGradientBoosting` (`rank_ic = 0.0286`, `ic_ir = 0.72`, `hit_rate_pct = 53.09%`, `25,208` samples) -> overall `NOT_PROMOTED` (short `115`-session official span `2026-06-08..2026-11-20`, `0` `200`-session lookbacks).

---

## 4. Durable Snapshot & ML Hydration Architecture Finding

- **Render Runtime Seed (`data/cloud_seed_snapshot.json.gz`):** Must remain **`< 4.5 MB`** (`max_ohlcv_days=45..60`), refreshed via `export_cloud_snapshot` + `verify_exported_snapshot_metadata`, and persisted to the authorized durable store (or git snapshot commit) so Render cold starts hydrate verified OHLCV + latest factors while `DurableStateManager` / `hydrate_from_snapshot` preserve `MUTABLE_USER_TABLES`.
- **ML Tournament Hydration (`cloud_ml_tournament.yml`):** Currently runs `--snapshot-path data/cloud_seed_snapshot.json.gz`, which caps `quant_factors_daily` at `10` days (`LIMIT 10`). Even after full Part A backfill, `60D` training on a clean GitHub runner requires either hydrating from a dedicated historical ML warehouse/Azure Blob artifact (`mil-durable-state`) or increasing factor history in an ML-specific snapshot separate from the `< 4.5 MB` Render seed.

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

### 5.4 Acceptance Criteria
- `PRAGMA integrity_check = ok`, `0` FK violations, protected archive (`bhavcopy_15y.milz`) unchanged unless separately authorized.
- `pure_official_lookback(200) > 0` across active `EQ` universe; `NIFTY 50 TRI` current through latest settled session.
- Render `/api/v1/screener` `same_session_verified_count >= 50%` of `1,153` active `EQ` symbols (`is_stale = false`).
- `cloud_seed_snapshot.json.gz` `< 4.5 MB`, `verified_factor_count > 0`, `verify_exported_snapshot_metadata` passes.
- `train_and_package_champions.py` preflight passes `5D`, `20D`, and `60D` without `INSUFFICIENT_DATA` before ML promotion dispatch.

### 5.5 Exact Authorizations Required
1. **Authorize Production Part A Backfill:** Permission to mutate `data/market_lab.db` via official NSE Bhavcopy + `NIFTY 50 TRI` + factor recomputation.
2. **Authorize Durable Snapshot Publication:** Permission to overwrite/publish `data/cloud_seed_snapshot.json.gz` (and/or Azure durable store) and fix `routes_internal.py:233` (`eps_growth_yoy`).
3. **Authorize ML Tournament Dispatch:** Separate approval after preflight passes on `5D/20D/60D` to run `cloud_ml_tournament.yml` and promote qualifying artifacts.
