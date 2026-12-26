# Part A Controlled Production Execution Package

**Release Baseline:** `d0ad7c6+` (`9f2bcef` code/test baseline + execution package; `main` ahead of `origin/main` `c6e2519`, clean working tree)
**12-Shard Local CI Evidence (`9f2bcef`):** `544 passed, 2 skipped, 0 failed`, `SUM_WALL = 425.48s`, `MAX_WALL = 92.98s` (**Timing Exceptions:** `phase7-tournament = 92.98s` and `phase10-multimodal = 60.07s` exceed `60s`; remaining `10` shards `<= 34.10s`; GitHub-hosted CI timing pending push)
**Protected Originals (Pre-Execution SHA-256):**
- `data/market_lab.db`: `7de5ed626202b1596482c06998b656b1233b542ab633f5864055f32542986cbe`
- `data/cloud_seed_snapshot.json.gz`: `38c923ca37f43940c024bad356e9e044b6894afbc6ebf771664afcf5690d3191`
- `data/pit_warehouse_manifest.json`: `1ff3e7fa3582673f424b0b589b20afebc926fa701cb1682d462c1856dc6bcf1e`
- `data/archive/bhavcopy_15y.milz`: `6b2b666c1e7dd85297113fce0afc7ed20321016cfd4f5b2875f12c2ce72b7094`

---

## 1. Data Ownership, Transfer Routes & Render Persistence

| Store / Artifact | Ownership & Location | Persistence Across Render Restart | Route from Repaired Warehouse |
| :--- | :--- | :--- | :--- |
| **Authoritative Part A Warehouse** | Local `data/market_lab.db` (`608 MiB`) + `data/archive/bhavcopy_15y.milz` (`68.14 MiB`) + `data/raw/bhavcopies/` (`1,303` zips) | Local persistent disk (not directly mounted on Render) | Built on `/tmp/mil_parta_staging/market_lab_staging.db`, then atomically swapped onto `data/market_lab.db` |
| **Render Runtime Market DB** | Ephemeral SQLite inside `mil-quant-backend` container | **Ephemeral** — reset to `data/cloud_seed_snapshot.json.gz` on every Render restart (`/internal/sync` deltas are lost on restart unless persisted to snapshot) | Hydrated at cold start from `data/cloud_seed_snapshot.json.gz` (`< 4.5 MB`, `max_ohlcv_days=45, max_factor_days=10`) + incremental `/api/v1/internal/sync` |
| **Render Mutable User State** | `MUTABLE_USER_TABLES` (`24` tables) | **Durable** — synced by `DurableStateManager` (`src/storage/durable_state.py`) to Azure Blob `mil-durable-state` (with GitHub failover) | Preserved across Render restarts and local DB cutover via `export_mutable_state()` / `restore_mutable_state()` |
| **ML Research Dataset** | Azure Blob `mil-durable-state/cloud_research_snapshot.json.gz` + `data/research_snapshot_manifest.json` | **Durable** in Azure Blob Storage | Exported from repaired warehouse via `export_research_snapshot(..., max_ohlcv_days=750, max_factor_days=500, research_only=True)`, consumed by `cloud_ml_tournament.yml` |

---

## 2. Proven Backup & WAL-Safe Restore Procedure

**Measured Disposable Rehearsal (`/tmp/parta_restore_rehearsal`, `2026-12-26`):**
- `sqlite3.Connection.backup` of full `608 MiB` `market_lab.db` + `PRAGMA integrity_check` + `PRAGMA foreign_key_check`: **`13.408s`** (`687,745` OHLCV rows).
- WAL-safe restore (capture post-backup `export_mutable_state()`, remove `-wal`/`-shm` sidecars with zero active writers, atomic `os.replace`, verify `integrity_check = ok` & `0` FK errors, re-apply `restore_mutable_state()` across `24` `MUTABLE_USER_TABLES`): **`10.602s`**, **`687,745 == 687,745` OHLCV rows**, **`post_backup_acct_preserved = True`** (`497,853` → `497,874` user-state bytes).

**Publication Rollback Contract (Datasets + Manifest):**
- **Runtime Seed:** Restore `/tmp/mil_backup_${TS}/cloud_seed_snapshot.json.gz.bak` to `data/cloud_seed_snapshot.json.gz` (or `git checkout <prev_sha> -- data/cloud_seed_snapshot.json.gz`).
- **Research Dataset & Manifest:** Before uploading a new `cloud_research_snapshot.json.gz`, copy any existing Azure blob to `cloud_research_snapshot.prev_${TS}.json.gz`; rollback copies `prev_${TS}` back to `cloud_research_snapshot.json.gz` AND runs `git checkout <prev_sha> -- data/research_snapshot_manifest.json` (currently `PENDING_PART_A_AUTHORIZATION`) so dataset and manifest stay matched.

---

## 3. Staged Execution Checklist & Separate Approval Gates

### Approval A — Backup & Staged Part A Backfill *(Execute Locally; Zero Render Impact)*
**Estimated Resource Scope:** `~1.5–2.0 GiB` free `/tmp` disk; `~15s` backup + `~25–45 min` staging fetch/recompute (with live app untouched) + `~15–30s` cutover downtime.

1. **Stage A0 (Backup — Local):**
   ```bash
   TS=$(date -u +%Y%m%dT%H%M%SZ)
   mkdir -p /tmp/mil_backup_${TS} /tmp/mil_parta_staging
   .venv/bin/python -c "
   import hashlib, sqlite3
   from pathlib import Path
   from src.storage.database import DatabaseManager
   from src.storage.durable_state import DurableStateManager, MUTABLE_USER_TABLES
   src = sqlite3.connect('file:data/market_lab.db?mode=ro', uri=True)
   bak = sqlite3.connect('/tmp/mil_backup_${TS}/market_lab.db.bak')
   src.backup(bak); src.close()
   assert bak.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
   assert bak.execute('PRAGMA foreign_key_check').fetchall() == []
   bak.close()
   db = DatabaseManager('data/market_lab.db')
   user_gz = DurableStateManager(db).export_mutable_state()
   Path('/tmp/mil_backup_${TS}/user_state_initial.json.gz').write_bytes(user_gz)
   print('STAGE_A0_OK', 'user_bytes:', len(user_gz), 'tables:', len(MUTABLE_USER_TABLES))
   "
   cp data/cloud_seed_snapshot.json.gz /tmp/mil_backup_${TS}/cloud_seed_snapshot.json.gz.bak
   sha256sum /tmp/mil_backup_${TS}/market_lab.db.bak /tmp/mil_backup_${TS}/user_state_initial.json.gz data/market_lab.db data/archive/bhavcopy_15y.milz > /tmp/mil_backup_${TS}/checksums.sha256
   ```
   - **Stop if:** `integrity_check != ok`, FK errors > 0, or `user_state_initial.json.gz` fails to write.

2. **Stage A1 (Staged Backfill & Factor Recomputation — Staging Copy Only, Zero Downtime):**
   - Clone `/tmp/mil_backup_${TS}/market_lab.db.bak` → `/tmp/mil_parta_staging/market_lab_staging.db`.
   - Ingest `312` cached `2024`+`2026` Bhavcopy zips (`271,641` confirmed official bars) + fetch `417` missing `2024-10-21..2026-12-11` & `~9` post-`2026-12-11` sessions (`~450k–490k` estimated bars) via `NSEArchiveFetcher` + `upsert_ohlcv_records_with_stats`.
   - Fetch `34 + ~9 = ~43` missing `NIFTY 50 TRI` sessions (`> 2026-10-23`) via `IndexClient`.
   - Recompute `quant_factors_daily` via `VectorizedFactorCalculator.compute_for_all_parallel()`.
   - Reconcile accepted/quarantined/rejected rows, `EXCHANGE_OFFICIAL` provenance, `NIFTY 50 TRI` alignment, `21/50/61/200` lookbacks, and `_assess_horizon_trainability` (`5D`, `20D`, `60D`).
   - **Stop if:** `integrity_check != ok`, `pure_official_lookback(200) == 0`, `NIFTY 50 TRI` stale, or `feasible_folds == 0` on `5D`, `20D`, or `60D`.

3. **Stage A2 (Atomic Cutover — `~15–30s` Local Writer Halt):**
   - Stop any local `uvicorn`/worker holding `data/market_lab.db`.
   - Export latest live user state (`/tmp/mil_backup_${TS}/user_state_pre_cutover.json.gz`), remove `data/market_lab.db-wal` and `data/market_lab.db-shm`, `os.replace` verified `/tmp/mil_parta_staging/market_lab_staging.db` → `data/market_lab.db`, re-apply `restore_mutable_state()`, verify `PRAGMA integrity_check = ok` and `0` FK errors.
   - **Rollback A (if cutover fails):** Capture current `export_mutable_state()`, remove `-wal`/`-shm`, `os.replace` `market_lab.db.bak` → `data/market_lab.db`, re-apply `restore_mutable_state()`.

> **STOP & REVIEW GATE (Between Approval A and Approval B):** Review Stage A1/A2 reconciliation, `21/50/61/200` lookbacks, `NIFTY 50 TRI` max date, and `5D/20D/60D` preflight before requesting Approval B.

---

### Approval B — Snapshot Publication, Push & Deployment
1. **Export & Verify Dual Snapshots:**
   - Runtime seed: `export_cloud_snapshot(db, 'data/cloud_seed_snapshot.json.gz', max_ohlcv_days=45, max_factor_days=10)` → verify `< 4.5 MB` and scratch `hydrate_from_snapshot` preserves `MUTABLE_USER_TABLES`.
   - Research snapshot: `export_research_snapshot(db, '/tmp/cloud_research_snapshot.json.gz', max_ohlcv_days=750, max_factor_days=500)` → verify `verify_research_snapshot_file` and clean-runner `_assess_horizon_trainability` on `5D`, `20D`, `60D`.
2. **Publish & Push:**
   - Back up any existing `mil-durable-state/cloud_research_snapshot.json.gz` → `cloud_research_snapshot.prev_${TS}.json.gz`, upload new `cloud_research_snapshot.json.gz`, then update `data/research_snapshot_manifest.json` (`status="READY"`, `dataset_version`, `sha256`, `metadata_checksum`).
   - Commit & `git push origin main`; verify GitHub Actions 12-shard CI and Render `mil-quant-backend` `/health` + `/api/v1/screener` (`same_session_verified_count >= 50%` of `1,153`).
   - **Rollback B:** Restore `cloud_seed_snapshot.json.gz.bak`, restore `cloud_research_snapshot.prev_${TS}.json.gz`, and `git checkout <prev_sha> -- data/research_snapshot_manifest.json`.

---

### Approval C — ML Tournament Execution
1. Dispatch `.github/workflows/cloud_ml_tournament.yml` (`fetch_research_snapshot.py` + `train_and_package_champions.py --require-research-snapshot`).
2. **Stop / Gate:** Accept `NOT_PROMOTED` if evaluation thresholds are unmet; preserve active champions in `model_horizon_deployments` when no candidate is promoted; promote only if `5D/20D/60D` pass `gate_passed`.

---

## 4. Remaining Blockers Before Production
1. Maintainer **Approval A** to execute Stage A0–A2 against `data/market_lab.db`.
2. Live NSE fetch availability for the `417` missing `2024+` OHLCV sessions (`2024-10-21..2026-12-11` + post-`2026-12-11`) and `~43` missing `NIFTY 50 TRI` sessions (`> 2026-10-23`).
3. Post-push GitHub Actions verification of `9f2bcef`+ (`phase7-tournament` `92.98s` and `phase10-multimodal` `60.07s` local timing exceptions).
