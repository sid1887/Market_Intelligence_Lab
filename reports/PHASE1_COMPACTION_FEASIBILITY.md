# Phase 1 Disposable Compaction & MILZ Inner-Format Feasibility Study (C-12)

**Date:** `2026-12-20`
**Scripts:**
- [study_disposable_compaction.py](file:///home/siddharth/Desktop/Market_Intelligence_Lab/scripts/study_disposable_compaction.py) (read-only disposable SQLite study with 256-bit full row-value multiset hashes across all `73` tables)
- [prototype_milz_inner_reencode.py](file:///home/siddharth/Desktop/Market_Intelligence_Lab/scripts/prototype_milz_inner_reencode.py) (read-only lossless `MILZ0003` inner-format prototype across all `2,980` symbols / `2,932,380` rows)

**Protected Originals Verified Unchanged:** `data/market_lab.db`, `data/cloud_seed_snapshot.json.gz`, `data/archive/bhavcopy_15y.milz`, `data/pit_warehouse_manifest.json` (`originals_unchanged: true`)

---

## 1. Hot SQLite Database (`data/market_lab.db` — Target `< 380 MB`)

| Stage (Disposable Copy) | Size (MiB) | Delta vs. Original | Parity & Query-Plan Contract Status |
| :--- | ---: | ---: | :--- |
| Original (`freelist_pages = 0`, `duplicate_ohlcv_keys = 0`) | `607.96` | `—` | Baseline (`integrity_check = ok`, `73` tables / `1,684,178` rows hashed) |
| After `VACUUM` only | `573.04` | `-34.92 MiB` | All `5` plan contracts passed (identical plans to baseline) |
| **Safe-only:** drop `idx_ohlcv_symbol_date` & `idx_factors_symbol_date` + `VACUUM` | **`540.32`** | **`-67.64 MiB`** | **Full 256-bit length-prefixed IEEE-754 multiset hash match across `73` tables / `1,684,178` rows**; all `5` plan contracts passed (`2` equivalent index substitutions, `0` violations) |
| Diagnostic-only (NOT safe): also drop `idx_cd_id` + `VACUUM` | `534.68` | `-73.28 MiB` | **Excluded from safe savings** — `cd_by_id` fails contract (`NEW_TABLE_SCAN`, `LOST_INDEXED_SEARCH`, `LOST_COVERING_INDEX`, `MISSING_EXPECTED_INDEX`) |
| Core 3 tables only (no indexes, no other tables) | `390.68` | `—` | `quant_factors_daily` `162.12` + `ohlcv_daily` `127.62` + `corporate_disclosures` `100.94` |

### All-Stage `EXPLAIN QUERY PLAN` Contract Comparison (`5` Representative Lookups)

Each query is checked against an explicit contract enforcing indexed `SEARCH`, `COVERING INDEX` preservation, no `SCAN`, no `USE TEMP B-TREE`, and exact allowed index names (`scripts/study_disposable_compaction.py` exits non-zero if `after_vacuum` or `after_safe_drops` violates any contract).

| Query | Baseline | After `VACUUM` Only | After Safe Drops (`idx_ohlcv_symbol_date`, `idx_factors_symbol_date`) + `VACUUM` | After Diagnostic `idx_cd_id` Drop |
| :--- | :--- | :--- | :--- | :--- |
| `ohlcv_sym_latest` (`ORDER BY DESC LIMIT 1`) | `idx_ohlcv_sym_date_desc` | Identical (`ok: true`) | Identical (`ok: true`) | Identical (`ok: true`) |
| `ohlcv_sym_range_asc` (`BETWEEN ... ORDER BY ASC`) | `idx_ohlcv_sym_date_desc` | Identical (`ok: true`) | Identical (`ok: true`) | Identical (`ok: true`) |
| `qf_sym_latest` (`ORDER BY DESC LIMIT 1`) | `idx_factors_symbol_date` | Identical (`ok: true`) | `idx_qf_sym_date_desc` (`ok: true`, equivalent substitution) | `idx_qf_sym_date_desc` (`ok: true`) |
| `qf_sym_range_asc` (`BETWEEN ... ORDER BY ASC`) | `idx_factors_symbol_date` | Identical (`ok: true`) | `idx_qf_sym_date_desc` (`ok: true`, equivalent substitution) | `idx_qf_sym_date_desc` (`ok: true`) |
| `cd_by_id` (`WHERE id=1`) | `COVERING INDEX idx_cd_id` | Identical (`ok: true`) | Identical (`ok: true`) | **`SCAN corporate_disclosures` (`ok: false`)** |

### What This Proves vs. What It Does NOT Prove
- **Proves:**
  - `VACUUM` + dropping `idx_ohlcv_symbol_date` and `idx_factors_symbol_date` reduces the disposable copy from **`607.96` → `540.32 MiB` (`-67.64 MiB`)** with **exact row-value multiset hash equality** (length-prefixed, type-tagged, big-endian IEEE-754 `float64` bits) across all **`73` tables / `1,684,178` rows**.
  - All `5` representative lookup shapes keep indexed `SEARCH` (and `COVERING INDEX` on `cd_by_id`) with zero `TEMP B-TREE` sort/group operations at both `after_vacuum` and `after_safe_drops`.
  - Dropping `idx_cd_id` genuinely regresses `cd_by_id` and is excluded from safe savings.
  - All `4` protected originals (`data/market_lab.db`, `data/cloud_seed_snapshot.json.gz`, `data/pit_warehouse_manifest.json`, `data/archive/bhavcopy_15y.milz`) have identical SHA-256 before and after.
- **Does NOT prove:**
  - Zero regression for *every* possible ad-hoc SQL query outside the `5` contracted lookup shapes (e.g., queries relying on ASC-order scan cache locality vs. DESC reverse-scan throughput under concurrent production load).
  - Wall-clock production latency parity (only `EXPLAIN QUERY PLAN` access paths were checked on the disposable copy).
  - Achievement of the `< 380 MB` hot-DB target: the raw B-tree pages of just the 3 core tables (`390.68 MiB`) exceed `380.0 MiB` before adding any index or auxiliary table.

### SQLite Conclusion
- **Safe lossless savings (contract-verified):** **`67.64 MiB`** (`607.96 → 540.32 MiB`).
- **`idx_cd_id` must be kept** unless `corporate_disclosures.id` is migrated to `INTEGER PRIMARY KEY`.
- **Phase 1 / C-12 remain `Partial`:** reaching `< 380 MB` requires an authorized retention/cold-archiving decision.

---

## 2. Cold Archive (`data/archive/bhavcopy_15y.milz` — Target `35–42 MiB`)

### Outer Wrapper Recompression (Diagnostic Only)
- Original (`MILZ0002`): `68.14 MiB` (`71,453,308` bytes).
- Outer `zlib` level 9: `68.04 MiB`; outer `lzma` preset 6: `68.00 MiB`.
- **Qualification:** Wrapping the already-compressed `MILZ0002` stream shows little savings (`< 0.2%`), which does **not** prove inner-block entropy is saturated. Actual inner-format re-encoding below disproves saturation.

### Lossless Inner-Format Prototype (`MILZ0003` — All `2,980` Symbols / `2,932,380` Rows)

Current `MILZ0002` stores row-interleaved (`AoS`) 61-byte records compressed per symbol with `zlib(level=6)`. The prototype tests columnar (`SoA`), delta/residual encoding (with `int32` fast-path and `int64` overflow fallback), raw IEEE-754 `uint64` XOR on `adj_factor_cum`, and byte-shuffling. **Every variant passed bit-exact round-trip verification across all `2,980` symbols and `2,932,380` rows** (including raw `uint64` bit views of `float64` columns).

| Variant (Per-Symbol Chunked, O(1) Seek Preserved) | Size (MiB) | Delta vs. `68.14 MiB` | Reduction | Encode | Full Decode | Median Seek | Peak Enc / Dec | Target `35–42 MiB` |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: |
| `aos_zlib6_baseline` (`MILZ0002`) | `68.14` | `0.00` | `0.00%` | `9.31s` | `1.31s` | `0.984ms` | `1.57 / 1.85 MiB` | No |
| `soa_raw_zlib6` | `57.80` | `-10.34` | `15.17%` | `7.47s` | `1.50s` | `0.986ms` | `1.54 / 2.06 MiB` | No |
| `soa_delta_compact_zlib6` | `50.46` | `-17.68` | `25.95%` | `6.63s` | `2.59s` | `1.271ms` | `1.71 / 2.05 MiB` | No |
| `soa_delta_compact_zlib9` | `48.61` | `-19.53` | `28.66%` | `22.89s` | `2.63s` | `1.254ms` | `1.71 / 2.04 MiB` | No |
| `soa_delta_compact_bz2_9` | `49.77` | `-18.38` | `26.97%` | `10.00s` | `5.24s` | `5.741ms` | `8.32 / 2.06 MiB` | No |
| `soa_delta_compact_lzma3` | **`47.68`** | **`-20.47`** | **`30.03%`** | `12.71s` | `3.91s` | `3.537ms` | `32.21 / 6.09 MiB` | **No (`+5.68 MiB`)** |

### Archive Conclusion & Migration / Versioning Notes
1. **Real lossless savings are substantial (`25.95%–30.32%`)** with zero new dependencies:
   - **`soa_delta_compact_zlib6`** (`50.46 MiB`, `-17.68 MiB`) is *faster to encode* than `MILZ0002` (`6.63s` vs `9.31s`), keeps `1.271ms`–`4.891ms` seek and `~2–3.25 MiB` peak decode RAM.
   - **`soa_delta_compact_lzma3`** (`47.68 MiB`, `-20.47 MiB`) achieves `30.03%` reduction per-symbol using stdlib `lzma`.
2. **Multi-symbol super-blocks (`scripts/prototype_milz_superblocks.py`) do NOT unlock `35–42 MiB`:**
   - Tested `B=8, 16, 32, 64` across `zlib6`, `zlib9`, `bz2_9`, and `lzma3` (bit-exact across all `2,980` symbols / `2,932,380` rows; no optional `zstandard`/`lz4` installed).
   - `zlib6` super-blocks slightly *regressed* size (`50.47 → 50.52–50.54 MiB`) because sequential symbol chunks exceed `zlib`'s 32 KiB window.
   - Best super-block (`superblock_lzma3_B8`) reached **`47.49 MiB`** (`+5.49 MiB` above `42 MiB`), while raising cold seek latency from `3.88ms` (`zlib6 B=1`) to `8.35ms` (`56.16ms` at `B=64`) and peak decode RAM from `3.13 MiB` to `13.80–37.44 MiB`.
   - **Conclusion:** Lossless stdlib codecs alone cannot meet `35–42 MiB`. Reaching `35–42 MiB` requires either an optional dependency (`zstd` + dictionary), quantized/derived `turnover` precision, or an authorized revision of the `35–42 MiB` target to `~48–51 MiB`.
3. **Versioning / Compatibility:**
   - Implemented in [`MilzV2Engine`](file:///home/siddharth/Desktop/Market_Intelligence_Lab/src/storage/milzv2_engine.py#L76-L620) with `MILZ0002` preserved as the default writer, dual-version `MILZ0002`/`MILZ0003` reads, CRC32 + SHA-256 verification, and atomic `migrate_v2_to_v3` (`11 passed in 0.83s` in `tests/test_phase1_milz_prototype.py`).

---

## 3. Cloud Seed Snapshot (`data/cloud_seed_snapshot.json.gz`)

- Current on-disk size: **`2.4 MiB`** (below the `< 4.5 MB` target).
- SHA-256 unchanged: `38c923ca37f43940c024bad356e9e044b6894afbc6ebf771664afcf5690d3191`.
