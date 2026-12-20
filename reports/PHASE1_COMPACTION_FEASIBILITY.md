# Phase 1 Disposable Compaction & MILZ Inner-Format Feasibility Study (C-12)

**Date:** `2026-12-20`
**Scripts:**
- [study_disposable_compaction.py](file:///home/siddharth/Desktop/Market_Intelligence_Lab/scripts/study_disposable_compaction.py) (read-only disposable SQLite study with 256-bit full row-value multiset hashes across all `73` tables)
- [prototype_milz_inner_reencode.py](file:///home/siddharth/Desktop/Market_Intelligence_Lab/scripts/prototype_milz_inner_reencode.py) (read-only lossless `MILZ0003` inner-format prototype across all `2,980` symbols / `2,932,380` rows)

**Protected Originals Verified Unchanged:** `data/market_lab.db`, `data/cloud_seed_snapshot.json.gz`, `data/archive/bhavcopy_15y.milz`, `data/pit_warehouse_manifest.json` (`originals_unchanged: true`)

---

## 1. Hot SQLite Database (`data/market_lab.db` — Target `< 380 MB`)

| Stage (Disposable Copy) | Size (MiB) | Delta vs. Original | Parity & Query-Plan Status |
| :--- | ---: | ---: | :--- |
| Original (`freelist_pages = 0`, `duplicate_ohlcv_keys = 0`) | `607.96` | `—` | Baseline (`integrity_check = ok`, `73` tables hashed) |
| After `VACUUM` only | `573.04` | `-34.92 MiB` | `100%` row/provenance parity; no query-plan change |
| **Safe-only:** drop `idx_ohlcv_symbol_date` & `idx_factors_symbol_date` + `VACUUM` | **`540.32`** | **`-67.64 MiB`** | **Full 256-bit row-value multiset hash match across all `73` tables**; zero query-plan regression |
| Diagnostic-only (NOT safe): also drop `idx_cd_id` + `VACUUM` | `534.68` | `-73.28 MiB` | **Excluded from safe savings** — `cd_by_id` regresses to `SCAN corporate_disclosures` |
| Core 3 tables only (no indexes, no other tables) | `390.68` | `—` | `quant_factors_daily` `162.12` + `ohlcv_daily` `127.62` + `corporate_disclosures` `100.94` |

### Baseline vs. Post-Change `EXPLAIN QUERY PLAN` Comparison

| Query | Baseline | After Safe Drops (`idx_ohlcv_symbol_date`, `idx_factors_symbol_date`) | After Unsafe `idx_cd_id` Drop (Diagnostic Only) |
| :--- | :--- | :--- | :--- |
| `ohlcv_sym_latest` | `SEARCH ohlcv_daily USING INDEX idx_ohlcv_sym_date_desc (symbol=?)` | `SEARCH ohlcv_daily USING INDEX idx_ohlcv_sym_date_desc (symbol=?)` (`regressed: false`) | Same (`regressed: false`) |
| `qf_sym_latest` | `SEARCH quant_factors_daily USING INDEX idx_factors_symbol_date (symbol=?)` | `SEARCH quant_factors_daily USING INDEX idx_qf_sym_date_desc (symbol=?)` (`regressed: false`) | Same (`regressed: false`) |
| `cd_by_id` | `SEARCH corporate_disclosures USING COVERING INDEX idx_cd_id (id=?)` | `SEARCH corporate_disclosures USING COVERING INDEX idx_cd_id (id=?)` (`regressed: false`) | **`SCAN corporate_disclosures` (`regressed: true`)** |

### SQLite Conclusion
- **Safe lossless savings (no query-plan regression):** **`67.64 MiB`** (`607.96 → 540.32 MiB`).
- **`idx_cd_id` must be kept** unless `corporate_disclosures.id` is migrated to `INTEGER PRIMARY KEY`.
- **`< 380 MB` is NOT achievable losslessly via `VACUUM` + safe index drops alone**, because the raw B-tree pages of just the 3 core tables (`390.68 MiB`) exceed `380.0 MiB` before adding any index or auxiliary table.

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
1. **Real lossless savings are substantial (`25.95%–30.03%`)** with zero new dependencies:
   - **`soa_delta_compact_zlib6`** (`50.46 MiB`, `-17.68 MiB`) is *faster to encode* than `MILZ0002` (`6.63s` vs `9.31s`), keeps `1.271ms` median seek and `~2 MiB` peak decode RAM.
   - **`soa_delta_compact_lzma3`** (`47.68 MiB`, `-20.47 MiB`) achieves the best lossless size tested (`-30.03%`) using stdlib `lzma`.
2. **The `35–42 MiB` target is NOT yet met** by lossless per-symbol stdlib codecs alone (`47.68 MiB` is `5.68 MiB` above `42 MiB`). Remaining size is driven by per-symbol framing, exact IEEE-754 `turnover` bits, and full `volume`/`delivery_qty`/`trades_count` entropy. Hitting `35–42 MiB` requires either multi-symbol super-blocks (trading random-access seek latency/memory), optional `zstd` dependency + trained dictionary, or an authorized archive target revision.
3. **Versioning / Compatibility:**
   - Existing `MilzV2Engine` (`MAGIC_V2 = b"MILZ0002"`) explicitly rejects `b"MILZ0003"` with `ValueError("Unsupported archive magic: ...")` (verified in `tests/test_phase1_milz_prototype.py`).
   - Any authorized production migration to `MILZ0003` should write a new magic (`b"MILZ0003"`), keep `MILZ0002` read support for backward compatibility, and verify full row-by-row SHA/CRC parity before replacing the archive.

---

## 3. Cloud Seed Snapshot (`data/cloud_seed_snapshot.json.gz`)

- Current on-disk size: **`2.4 MiB`** (below the `< 4.5 MB` target).
- SHA-256 unchanged: `38c923ca37f43940c024bad356e9e044b6894afbc6ebf771664afcf5690d3191`.
