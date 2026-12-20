# Phase 1 Disposable Compaction Feasibility Study (C-12)

**Date:** `2026-12-20`
**Script:** `scripts/study_disposable_compaction.py` (read-only; runs on disposable copies in `tempfile.TemporaryDirectory()`)
**Protected Originals Verified Unchanged:** `data/market_lab.db`, `data/cloud_seed_snapshot.json.gz`, `data/archive/bhavcopy_15y.milz`, `data/pit_warehouse_manifest.json` (`originals_unchanged: true`)

---

## 1. Hot SQLite Database (`data/market_lab.db` — Target `< 380 MB`)

| Stage (Disposable Copy) | Size (MiB) | Delta vs. Original | Lossless / Parity |
| :--- | ---: | ---: | :--- |
| Original (`freelist_pages = 0`, `duplicate_ohlcv_keys = 0`) | `607.96` | `—` | Baseline (`integrity_check = ok`) |
| After `VACUUM` only | `573.04` | `-34.92 MiB` | `100%` row, provenance, & query-plan parity |
| After dropping 3 indexes (`idx_cd_id`, `idx_ohlcv_symbol_date`, `idx_factors_symbol_date`) + `VACUUM` | `534.68` | `-73.28 MiB` | `100%` row & provenance parity (**query-plan caveat below**) |
| Core 3 tables only (no indexes, no other tables) | `390.68` | `—` | `quant_factors_daily` `162.12`, `ohlcv_daily` `127.62`, `corporate_disclosures` `100.94` |

### Key Findings
1. **No free pages or duplicate OHLCV keys:** `freelist_pages = 0`, `duplicate_ohlcv_keys = 0`.
2. **Strictly safe index drops (zero query-plan regression):**
   - `idx_ohlcv_symbol_date` (`20.76 MiB`) — duplicated by `idx_ohlcv_sym_date_desc` (`20.77 MiB`); `EXPLAIN QUERY PLAN` for `ohlcv_sym_latest` remains `SEARCH ohlcv_daily USING INDEX idx_ohlcv_sym_date_desc (symbol=?)`.
   - `idx_factors_symbol_date` (`18.37 MiB`) — duplicated by `idx_qf_sym_date_desc` (`18.35 MiB`); `EXPLAIN QUERY PLAN` for `qf_sym_latest` remains `SEARCH quant_factors_daily USING INDEX idx_qf_sym_date_desc (symbol=?)`.
   - **Query-plan catch on `idx_cd_id`:** dropping `idx_cd_id` causes `SELECT id FROM corporate_disclosures WHERE id=1` to fall back to `SCAN corporate_disclosures`. Keep `idx_cd_id` unless `corporate_disclosures.id` is migrated to `INTEGER PRIMARY KEY`.
3. **Why `< 380 MB` is NOT achievable losslessly via `VACUUM` + index drops alone:**
   - Even **without a single index or auxiliary table**, the raw B-tree pages of just the 3 core tables (`quant_factors_daily` `162.12 MiB` + `ohlcv_daily` `127.62 MiB` + `corporate_disclosures` `100.94 MiB`) total **`390.68 MiB`**, already above `380.0 MiB`.
   - Reaching `< 380 MB` requires an **authorized** data-retention / cold-archiving decision (e.g., archiving historical `corporate_disclosures` raw text or pre-horizon `quant_factors_daily` rows) or schema/storage migration.

---

## 2. Cold Archive (`data/archive/bhavcopy_15y.milz` — Target `35–42 MiB`)

| Variant | Size | Bytes |
| :--- | ---: | ---: |
| Original (`MILZ0002`) | `68.14 MiB` | `71,453,308` |
| Outer recompression (`zlib` level 9) | `68.04 MiB` | `—` |
| Outer recompression (`lzma` preset 6) | `68.00 MiB` | `—` |

### Key Findings
- Outer stream recompression saves only `0.10–0.14 MiB` (`< 0.2%`), proving the inner `MILZ0002` binary blocks are already entropy-saturated.
- Reaching **`35–42 MiB`** losslessly requires re-encoding per-symbol chunks inside `MILZ0002` using delta/columnar packing and/or a stronger inner codec (e.g., `zstd`/`lzma`) — an authorized archive-format migration, not a post-hoc wrapper pass.

---

## 3. Cloud Seed Snapshot (`data/cloud_seed_snapshot.json.gz`)

- Current on-disk size: **`2.4 MiB`** (corrects the stale `1.5 MiB` figure previously listed in `OVERHAUL_PROGRESS_LEDGER.md`), still well below the `< 4.5 MB` target.
- SHA-256 unchanged: `38c923ca37f43940c024bad356e9e044b6894afbc6ebf771664afcf5690d3191`.

---

## 4. Top Database Objects (by `dbstat` size)

| Object | Size (MiB) |
| :--- | ---: |
| `quant_factors_daily` | `162.12` |
| `ohlcv_daily` | `127.62` |
| `corporate_disclosures` | `100.94` |
| `idx_ohlcv_status_date` | `26.71` |
| `idx_ohlcv_eq_date_turnover` | `21.67` |
| `idx_ohlcv_sym_date_desc` | `20.77` |
| `idx_ohlcv_symbol_date` | `20.76` |
| `idx_factors_symbol_date` | `18.37` |
| `idx_qf_sym_date_desc` | `18.35` |
| `idx_qf_pit_active` | `15.52` |
| `idx_factors_date` | `15.40` |
| `idx_cd_sym_broadcast_desc` | `7.15` |
