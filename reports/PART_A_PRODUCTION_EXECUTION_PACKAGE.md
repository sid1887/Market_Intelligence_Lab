# Part A Production Execution Package & Controlled Checklist

**Baseline Commit:** `9f2bcef` (`main`, `6` commits ahead of `origin/main` `c6e2519`, clean working tree)  
**Protected Originals (Pre-Execution SHA-256):**
- `data/market_lab.db`: `7de5ed626202b1596482c06998b656b1233b542ab633f5864055f32542986cbe`
- `data/cloud_seed_snapshot.json.gz`: `38c923ca37f43940c024bad356e9e044b6894afbc6ebf771664afcf5690d3191`
- `data/pit_warehouse_manifest.json`: `1ff3e7fa3582673f424b0b589b20afebc926fa701cb1682d462c1856dc6bcf1e`
- `data/archive/bhavcopy_15y.milz`: `6b2b666c1e7dd85297113fce0afc7ed20321016cfd4f5b2875f12c2ce72b7094`

**Status:** **Local preparation complete; awaiting explicit maintainer authorization.** No production DB mutation, snapshot publication, push, workflow dispatch, or model promotion has been executed.

---

## 1. Active Writers & Maintenance Window

- **Active Writers to Halt Before Cutover:**
  - Local `uvicorn` / FastAPI `DurableJobWorker` (if running locally against `data/market_lab.db`).
  - Scheduled `.github/workflows/cloud_eod_sync.yml` & `.github/workflows/cloud_ml_tournament.yml` (do not dispatch concurrently during Part A backfill).
  - Any ad-hoc local backfill/compaction scripts.
- **Estimated Maintenance Window:** `15–25 minutes` for local DB backup, official Bhavcopy/TRI backfill, parallel factor recomputation, dual snapshot export/verification, and rollback readiness.

---

## 2. Stop / Go Conditions

**STOP immediately and execute Rollback (Section 3) if ANY of the following occur:**
1. Pre-cutover SQLite online backup fails `PRAGMA integrity_check = ok`, `PRAGMA foreign_key_check` is non-empty, or `DurableStateManager` user-table export fails.
2. Post-backfill `ohlcv_daily` row count drops unexpectedly, `PRAGMA integrity_check != ok`, or `bhavcopy_15y.milz` SHA-256 changes unexpectedly.
3. Invalid provenance enters research-eligible rows (`provenance_class != 'EXCHANGE_OFFICIAL'` or `is_synthetic != 0`).
4. Runtime snapshot exceeds `4.5 MB` (`4,718,592` bytes) or scratch cold-start `hydrate_from_snapshot` fails or drops `MUTABLE_USER_TABLES`.
5. Research snapshot fails `verify_research_snapshot_file` (SHA-256 or `__metadata__.checksum` mismatch), or `_assess_horizon_trainability` reports `0` feasible folds on `5D`, `20D`, or `60D`.
   - *Note:* `133` continuous aligned OHLCV + `NIFTY 50 TRI` sessions is an optimistic minimum for **one** feasible `60D` fold (`n_dates >= 73`, `embargo = 60`, `n_folds = 5`); it does not guarantee 5 valid folds or promotion. `NOT_PROMOTED` is a valid evaluated outcome, and existing active champions in `model_horizon_deployments` must remain preserved whenever no candidate is promoted.

---

## 3. Single Production Execution & Rollback Checklist

### Stage 0 — Pre-Flight & Consistent Backup *(Approval: Maintainer Part A Authorization)*
1. **Verify clean git & zero local writers:**
   ```bash
   git status --short && lsof data/market_lab.db 2>/dev/null || true
   ```
   - *Expected:* clean tree, no active writers holding `data/market_lab.db`.
2. **Create consistent SQLite online backup, verify integrity, & export mutable user state:**
   ```bash
   TS=$(date -u +%Y%m%dT%H%M%SZ)
   mkdir -p /tmp/mil_prod_backup_${TS}
   .venv/bin/python -c "
   import sqlite3, json
   from pathlib import Path
   from src.storage.database import DatabaseManager
   from src.storage.durable_state import DurableStateManager, MUTABLE_USER_TABLES
   src = sqlite3.connect('file:data/market_lab.db?mode=ro', uri=True)
   dst = sqlite3.connect('/tmp/mil_prod_backup_${TS}/market_lab.db.bak')
   src.backup(dst); src.close()
   assert dst.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
   assert dst.execute('PRAGMA foreign_key_check').fetchall() == []
   counts = {t: dst.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0] for t in ['ohlcv_daily', 'quant_factors_daily', 'index_daily', 'corporate_actions', 'shareholding_patterns']}
   dst.close()
   db = DatabaseManager('data/market_lab.db')
   dsm = DurableStateManager(db)
   user_gz = dsm.export_state_bytes() if hasattr(dsm, 'export_state_bytes') else None
   print('BACKUP_OK', counts, 'USER_TABLES:', len(MUTABLE_USER_TABLES))
   "
   cp data/cloud_seed_snapshot.json.gz /tmp/mil_prod_backup_${TS}/cloud_seed_snapshot.json.gz.bak
   sha256sum /tmp/mil_prod_backup_${TS}/* data/market_lab.db data/cloud_seed_snapshot.json.gz data/archive/bhavcopy_15y.milz > /tmp/mil_prod_backup_${TS}/checksums.sha256
   ```
   - *Expected:* `BACKUP_OK`, `PRAGMA integrity_check = ok`, `0` FK errors.

### Stage 1 — Authorized Part A Official Backfill & Factor Recomputation
1. **Confirmed local cache + missing NSE OHLCV & TRI fetch:**
   - **Confirmed local cache (`data/raw/bhavcopies/`):** `312` `2024`+`2026` zips = `271,641` official bars (`261,930` new + `9,711` upgrades).
   - **Missing OHLCV sessions (NSE download required):** `417` sessions (`2024-10-21..2026-12-11` vs `NIFTY 50 PRI`) + `~9` post-`2026-12-11` EOD sessions through `2026-12-24` (`~450k–490k` estimated bars) via `NSEArchiveFetcher` + `upsert_ohlcv_records_with_stats(..., default_source='NSE_BHAVCOPY_ARCHIVE', auto_adjust=False)`.
   - **Missing `NIFTY 50 TRI` sessions:** `34` sessions (`2026-10-26..2026-12-11`) + `~9` post-`2026-12-11` sessions (`~43` total) via `IndexClient`.
   - **Factor recomputation & PIT validation:** `VectorizedFactorCalculator(db).compute_for_all_parallel()` across all `1,153` active `EQ` symbols (preserving PIT fundamental `filing_date`/`publication_date <= trading_date`).
2. **Verify post-backfill provenance & lookbacks:**
   ```bash
   .venv/bin/python -c "
   import sqlite3
   from src.data.price_policy import sql_verified_research_filter, sql_has_pure_official_lookback
   ro = sqlite3.connect('file:data/market_lab.db?mode=ro', uri=True)
   assert ro.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
   rf = sql_verified_research_filter('o')
   print('res_ohlcv:', ro.execute(f'SELECT COUNT(*), COUNT(DISTINCT symbol), MIN(trading_date), MAX(trading_date) FROM ohlcv_daily o WHERE {rf}').fetchone())
   for n in (21, 50, 61, 200):
       lb = sql_has_pure_official_lookback('o', 'is_eligible_for_backtest', n)
       print(f'lookback({n}):', ro.execute(f'SELECT COUNT(*), COUNT(DISTINCT q.symbol) FROM quant_factors_daily q JOIN ohlcv_daily o ON q.symbol=o.symbol AND q.trading_date=o.trading_date WHERE COALESCE(q.is_orphaned,0)=0 AND {rf} AND {lb}').fetchone())
   print('tri:', ro.execute(\"SELECT COUNT(*), MIN(trading_date), MAX(trading_date) FROM index_daily WHERE index_name='NIFTY 50' AND index_type='TRI'\").fetchone())
   "
   ```
   - *Expected:* `pure_official_lookback(200) > 0` (`>= 780` symbols), `NIFTY 50 TRI` current through latest settled session.

### Stage 2 — Snapshot Export, Clean Hydration & Preflight *(Approval: Maintainer Snapshot Publication Authorization)*
1. **Export runtime seed (`< 4.5 MB`) and research snapshot (`research_only=True`):**
   ```bash
   .venv/bin/python -c "
   from pathlib import Path
   from src.storage.database import DatabaseManager
   from src.storage.cloud_snapshot import export_cloud_snapshot, export_research_snapshot
   from scripts.fetch_research_snapshot import compute_file_sha256
   db = DatabaseManager('data/market_lab.db')
   rt = export_cloud_snapshot(db, output_path='data/cloud_seed_snapshot.json.gz', max_ohlcv_days=45, max_factor_days=10)
   rs = export_research_snapshot(db, output_path='/tmp/cloud_research_snapshot.json.gz', max_ohlcv_days=750, max_factor_days=500)
   assert Path(rt).stat().st_size < int(4.5 * 1024 * 1024), 'Runtime seed exceeds 4.5 MB!'
   print('RUNTIME_BYTES:', Path(rt).stat().st_size, 'RESEARCH_BYTES:', Path(rs).stat().st_size, 'RESEARCH_SHA256:', compute_file_sha256(Path(rs)))
   "
   ```
2. **Verify scratch cold-start hydration (`MUTABLE_USER_TABLES` preserved) & per-horizon preflight (`5D`, `20D`, `60D`):**
   - Run `hydrate_from_snapshot` on a scratch DB with pre-seeded `portfolio_accounts` & `user_watchlists` rows; verify both survive.
   - Run `_assess_horizon_trainability` on `/tmp/cloud_research_snapshot.json.gz` for `5D`, `20D`, and `60D` (`trainable=True`, `unique_dates >= 50`, `feasible_folds >= 1` on all 3 horizons).
3. **Publish research snapshot to Azure (`mil-durable-state/cloud_research_snapshot.json.gz`) and update `data/research_snapshot_manifest.json`** (`status="READY"`, `dataset_version`, `sha256`, `metadata_checksum`). Keep `data/research_snapshot_manifest.json` as `PENDING_PART_A_AUTHORIZATION` until the blob upload succeeds.

### Stage 3 — Push, Render Sync & ML Workflow Dispatch *(Approval: Separate Push / ML Authorization)*
1. Push release commits (`git push origin main`), verify GitHub Actions CI passes on `main`, and verify Render `mil-quant-backend` deploys and passes `/health` & `/api/v1/screener` (`same_session_verified_count >= 50%` of `1,153`).
2. Dispatch `.github/workflows/cloud_ml_tournament.yml` (`gh workflow run cloud_ml_tournament.yml`), verify `fetch_research_snapshot.py` passes checksum verification, and verify `champion_manifest.json` reports `tournament_status = "COMPLETED"` across `5D`, `20D`, and `60D` (accepting `NOT_PROMOTED` if thresholds are unmet).

### Stage 4 — Rollback Commands
- **Rollback local `data/market_lab.db` & `data/cloud_seed_snapshot.json.gz`:**
  ```bash
  cp /tmp/mil_prod_backup_${TS}/market_lab.db.bak data/market_lab.db
  cp /tmp/mil_prod_backup_${TS}/cloud_seed_snapshot.json.gz.bak data/cloud_seed_snapshot.json.gz
  .venv/bin/python -c "import sqlite3; c=sqlite3.connect('data/market_lab.db'); assert c.execute('PRAGMA integrity_check').fetchone()[0]=='ok'"
  ```
- **Rollback research manifest:** `git checkout -- data/research_snapshot_manifest.json` (restores `PENDING_PART_A_AUTHORIZATION`, causing `cloud_ml_tournament.yml` to fail closed without training on stale data).

---

## 4. Explicit Maintainer Authorizations Required
1. **Authorization A (Production Part A Backfill):** Approve Stage 0 backup + Stage 1 official OHLCV/TRI backfill & factor recomputation on `data/market_lab.db`.
2. **Authorization B (Snapshot Publication & Git Push):** Approve Stage 2 runtime/research snapshot publication (`data/cloud_seed_snapshot.json.gz`, `mil-durable-state/cloud_research_snapshot.json.gz`, `data/research_snapshot_manifest.json`) and Stage 3 `git push origin main` + Render sync.
3. **Authorization C (ML Tournament Dispatch):** Separate approval after Stage 2 preflight passes `5D/20D/60D` to dispatch `cloud_ml_tournament.yml` and evaluate promotion gates.
