# Phase 1: `MILZ0003` Compatibility & Migration Design

**Status:** Design & Prototype Ready (Read-Only) — **Production Migration Gated**  
**Tracked Archive Preserved:** `data/archive/bhavcopy_15y.milz` remains `MILZ0002` (`68.14 MiB`, `2,980` symbols / `2,932,380` rows).

---

## 1. Current `MILZ0002` vs `MILZ0003` Compatibility Gap

- [`MilzV2Engine`](file:///home/siddharth/Desktop/Market_Intelligence_Lab/src/storage/milzv2_engine.py#L36-L257) writes and reads `MAGIC_V2 = b"MILZ0002"` with `HEADER_STRUCT = struct.Struct("<8sIQ")` (`magic`, `toc_compressed_len`, `toc_offset`).
- Each symbol chunk in `MILZ0002` stores row-interleaved (`AoS`) 61-byte [`DTYPE_RECORD`](file:///home/siddharth/Desktop/Market_Intelligence_Lab/src/storage/milzv2_engine.py#L44-L57) structs compressed with `zlib(level=6)` and verified by `zlib.crc32(raw_bytes)` stored in the compressed JSON TOC (`[offset, compressed_len, count, crc32, max_epoch_days]`).
- Both [`MilzV2Engine.read_toc`](file:///home/siddharth/Desktop/Market_Intelligence_Lab/src/storage/milzv2_engine.py#L140-L150) and [`MilzV2Engine.read_symbols`](file:///home/siddharth/Desktop/Market_Intelligence_Lab/src/storage/milzv2_engine.py#L152-L200) explicitly fail closed if `magic != b"MILZ0002"`, raising `ValueError("Unsupported archive magic: ...")`.
- [`prototype_milz_inner_reencode.py`](file:///home/siddharth/Desktop/Market_Intelligence_Lab/scripts/prototype_milz_inner_reencode.py) proved bit-exact round-trip parity across all `2,980` symbols / `2,932,380` rows using columnar (`SoA`) + delta/XOR encoding (`soa_delta_compact_zlib6`: `50.46 MiB`, `-25.95%`; `soa_delta_compact_lzma3`: `47.68 MiB`, `-30.03%`), but cannot be deployed until reader compatibility, checksums, and atomic replacement are implemented and authorized.

---

## 2. Version Detection & Dual-Version Reader Contract

1. **8-Byte Magic Header Dispatch:**
   - Keep `HEADER_STRUCT = struct.Struct("<8sIQ")` (`20` bytes) at offset `0` for both `b"MILZ0002"` and `b"MILZ0003"` so `read_toc()` and `read_symbols()` inspect `magic = header[:8]` before decoding the TOC or chunks.
   - Dispatch table:
     - `b"MILZ0002"` → existing `AoS` `zlib` chunk decoder (`_decode_chunk_v2`).
     - `b"MILZ0003"` → columnar `SoA` delta/XOR chunk decoder (`_decode_chunk_v3`), parameterized by per-TOC `codec` metadata (`zlib6` or `lzma3`).
     - Any other 8-byte magic → fail closed with `ValueError(f"Unsupported archive magic: {magic!r}")`.
2. **Backward-Compatible Reads:**
   - Existing `MILZ0002` archives, test fixtures, and cloud snapshots continue to read identically without requiring immediate re-encoding.
   - `read_symbols()` returns the exact same `pd.DataFrame` schema and column dtypes regardless of whether the backing file is `MILZ0002` or `MILZ0003`.

---

## 3. Checksum Verification (Per-Chunk & Archive-Level)

1. **Chunk-Level Integrity (`CRC32`):**
   - Store `expected_crc = zlib.crc32(canonical_aos_bytes)` in the `MILZ0003` TOC entry (`[offset, compressed_len, count, crc32, max_epoch_days, codec_id]`).
   - On decode, reconstruct the `DTYPE_RECORD` array and verify `zlib.crc32(arr.tobytes()) == expected_crc`; raise `IOError` on mismatch (matching `MILZ0002` fail-closed semantics).
2. **Archive-Level Integrity (`SHA-256`):**
   - During migration, compute `SHA-256` of the entire `MILZ0003` file after writing and record it alongside the decoded row-count and per-symbol record equality check in the migration manifest.
   - Never delete or overwrite the source `MILZ0002` until full archive verification passes.

---

## 4. Atomic Replacement & Interruption Recovery

1. **Same-Filesystem Staging:**
   - Write the candidate `MILZ0003` file to `<archive>.milz.tmp.<pid>` in the same directory (`data/archive/`) so the final swap is an atomic POSIX `rename(2)` via `os.replace()`.
   - Call `f.flush()` and `os.fsync(f.fileno())` before closing the `.tmp.<pid>` file.
2. **Pre-Swap Verification Gate:**
   - Reopen `<archive>.milz.tmp.<pid>` with the dual-version reader, verify `read_toc()` count matches source (`2,980` symbols), and verify bit-exact `DTYPE_RECORD` equality for every symbol (`2,932,380` rows) against the source `MILZ0002` archive.
   - If any check fails, unlink `<archive>.milz.tmp.<pid>` and abort with non-zero exit; the original `MILZ0002` remains untouched.
3. **Backup & Atomic Swap:**
   - Copy/hardlink the verified `MILZ0002` source to `<archive>.milz.v2.bak` (`fsync` directory), then execute `os.replace(tmp_path, target_path)`.
   - Run a post-swap smoke read (`read_toc()` + sample `read_symbols()`); if it fails, immediately restore via `os.replace(bak_path, target_path)`.
4. **Interruption Recovery:**
   - **Crash before `os.replace()`:** `<target>.milz` is still the intact `MILZ0002` archive; on next startup or retry, clean up stale `*.milz.tmp.*` files whose PID is no longer alive.
   - **Crash after `os.replace()`:** `<target>.milz` is already a complete, `fsync`-ed, verified `MILZ0003` archive; the dual-version reader handles it transparently. Retain `<archive>.milz.v2.bak` until a full post-migration verification window completes, then remove only under authorized cleanup.

---

## 5. Seek Performance & Target Tradeoffs

| Format / Codec | Size (MiB) | Encode | Full Decode | Median Seek | Peak Enc / Dec RAM | `35–42 MiB` Target |
| :--- | ---: | ---: | ---: | ---: | ---: | :---: |
| `MILZ0002` (`aos_zlib6`) | `68.14` | `9.31s` | `1.31s` | `0.984ms` | `1.57 / 1.85 MiB` | No |
| `MILZ0003` (`soa_delta_compact_zlib6`) | `50.46` | `6.63s` | `2.59s` | `1.271ms` | `1.71 / 2.05 MiB` | No (`+8.46 MiB`) |
| `MILZ0003` (`soa_delta_compact_lzma3`) | `47.68` | `12.71s` | `3.91s` | `3.537ms` | `32.21 / 6.09 MiB` | No (`+5.68 MiB`) |

- **O(1) Seek Preservation:** Because `MILZ0003` retains per-symbol chunk offsets in the compressed tail TOC, single-symbol seeks stay `O(1)` (`1.271ms` with `zlib6`, `3.537ms` with `lzma3`) with low decode memory (`2.05 MiB` / `6.09 MiB`).
- **Recommendation:** `soa_delta_compact_zlib6` (`50.46 MiB`, `1.271ms` seek, `2.05 MiB` decode RAM) is the safest drop-in operational profile if `O(1)` seek latency and Render `512 MB` RAM headroom are prioritized; `soa_delta_compact_lzma3` (`47.68 MiB`) saves an extra `2.78 MiB` at `3.54ms` seek. Neither reaches `35–42 MiB` without multi-symbol super-blocks, `zstd` + trained dictionary, or an authorized target revision.

---

## 6. Operations Requiring Production Authorization

1. **SQLite Safe Compaction (`data/market_lab.db`):** Authorized maintenance window to run the dry-run-verified drop of `idx_ohlcv_symbol_date` and `idx_factors_symbol_date` + `VACUUM` (`607.96 → 540.32 MiB`, preserving `idx_cd_id`), plus an authorized retention/cold-archiving policy if `< 380 MB` is still required.
2. **MILZ Archive Migration (`data/archive/bhavcopy_15y.milz`):** Decision on whether to authorize `MILZ0003` (`zlib6` `50.46 MiB` vs `lzma3` `47.68 MiB`), add multi-symbol super-blocks / `zstd` to pursue `35–42 MiB`, or revise the `35–42 MiB` target.

---

## 7. Implemented Versioned Reader/Writer & Disposable Conversion Verification

Implemented in [`MilzV2Engine`](file:///home/siddharth/Desktop/Market_Intelligence_Lab/src/storage/milzv2_engine.py#L76-L620) (`MAGIC_V2 = b"MILZ0002"` default for `build_archive`, `MAGIC_V3 = b"MILZ0003"` via `build_archive_v3` / `format_version=3` and `migrate_v2_to_v3`, dual-version `read_toc` / `read_symbol_records` / `read_symbols`, `cleanup_stale_temp_files`, and rollback on verification/smoke failure; `10 passed in 0.50s` in [test_phase1_milz_prototype.py](file:///home/siddharth/Desktop/Market_Intelligence_Lab/tests/test_phase1_milz_prototype.py)).

Full disposable copy conversion of `data/archive/bhavcopy_15y.milz` (`2,980` symbols / `2,932,380` rows, tracked original unchanged):

| Metric | `MILZ0002` (Baseline) | `MILZ0003` (`zlib6`, `migrate_v2_to_v3`) |
| :--- | ---: | ---: |
| **Size** | `71,453,308` B (`68.14 MiB`) | `52,910,092` B (`50.46 MiB`, `-25.95%`) |
| **SHA-256** | `6b2b666c...e72b7094` | `84f7edeb...30921df` |
| **Encode + `fsync` + Bit-Exact Verify** | `—` | `11.59s` (`5.87 MiB` peak RAM) |
| **Full Decode (Single Handle)** | `0.781s` (`1.62 MiB` peak) | `3.564s` (`3.25 MiB` peak) |
| **Random-Symbol Seek (50-sym median, incl. TOC)** | `4.721ms` | `4.891ms` |
| **Bit-Exact Field Equality** | `—` | `true` (`2,980` symbols / `2,932,380` rows) |

---

## 8. Multi-Symbol Super-Block Experiment ([prototype_milz_superblocks.py](file:///home/siddharth/Desktop/Market_Intelligence_Lab/scripts/prototype_milz_superblocks.py))

All `11` variants verified bit-exact across `2,980` symbols / `2,932,380` rows (`tracked_archive_unchanged: true`; no optional `zstandard`/`lz4` packages installed in `.venv`):

| Variant | Size (MiB) | Cold Seek (ms) | Repeated Uncached / Cached Seek (ms) | Peak Enc / Dec RAM (MiB) | Hits `35–42 MiB` |
| :--- | ---: | ---: | ---: | ---: | :---: |
| `per_symbol_zlib6 (B=1)` | `50.47` | `3.880` | `3.909 / 4.101` | `1.98 / 3.13` | No |
| `superblock_zlib6_B8` | `50.52` | `4.725` | `5.163 / 3.415` | `5.59 / 9.77` | No |
| `superblock_zlib6_B16` | `50.53` | `5.597` | `5.637 / 3.113` | `8.20 / 12.25` | No |
| `superblock_zlib6_B32` | `50.54` | `10.053` | `10.215 / 3.129` | `17.14 / 16.30` | No |
| `superblock_zlib9_B16` | `48.65` | `5.374` | `5.546 / 3.064` | `8.16 / 12.23` | No |
| `superblock_bz2_9_B16` | `48.27` | `16.827` | `16.727 / 3.381` | `15.32 / 12.22` | No |
| `superblock_lzma3_B8` | **`47.49`** | `8.348` | `8.288 / 3.147` | `36.62 / 13.80` | **No (`+5.49 MiB`)** |
| `superblock_lzma3_B16` | `47.54` | `12.122` | `10.579 / 3.037` | `39.22 / 16.26` | No |
| `superblock_lzma3_B32` | `47.59` | `26.949` | `26.236 / 3.022` | `48.07 / 20.24` | No |
| `superblock_lzma3_B64` | `47.67` | `56.158` | `56.135 / 3.195` | `58.35 / 37.44` | No |

**Decision Needed:** Multi-symbol super-blocks with stdlib codecs do not reach `<= 42 MiB` (best `47.49 MiB` at `B=8` `lzma3`, `+5.49 MiB` over target, `2.15x` slower cold seek and `4.4x` higher decode RAM than per-symbol `zlib6`). Either authorize per-symbol `MILZ0003` `zlib6` (`50.46 MiB`, `3.88ms–4.89ms` seek, `~3.2 MiB` RAM) and revise the `35–42 MiB` target, or authorize `zstandard` + dictionary / relaxed `turnover` precision.
