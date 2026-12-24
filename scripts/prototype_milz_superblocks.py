"""
Read-only multi-symbol super-block prototype for Phase 1 / C-12 archive sizing.

Evaluates whether grouping N sorted symbols into shared stdlib-compressed
super-blocks (using MilzV2Engine's lossless SoA + delta/XOR encoding) reaches
the 35-42 MiB target while preserving practical random-symbol seek latency.

Never mutates data/archive/bhavcopy_15y.milz or any protected original.
"""

from __future__ import annotations

import bz2
import json
import lzma
import random
import statistics
import struct
import tempfile
import time
import tracemalloc
import zlib
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np

from src.storage.milzv2_engine import HEADER_STRUCT, MilzV2Engine, _sha256_file

SRC_ARCHIVE = Path("data/archive/bhavcopy_15y.milz")
MAGIC_SB = b"MILZSB03"


def build_superblock_archive(
    symbol_records: List[Tuple[str, np.ndarray]],
    out_path: Path,
    *,
    block_size: int,
    compress_fn: Callable[[bytes], bytes],
) -> Dict[str, Any]:
    """Encode sorted (symbol, DTYPE_RECORD) pairs into multi-symbol super-blocks."""
    if block_size < 1:
        raise ValueError(f"block_size must be >= 1, got {block_size}")

    blocks_meta: List[List[int]] = []
    sym_toc: Dict[str, List[int]] = {}
    cursor = HEADER_STRUCT.size

    with open(out_path, "wb") as f:
        f.write(b"\x00" * HEADER_STRUCT.size)
        for block_id, start in enumerate(range(0, len(symbol_records), block_size)):
            group = symbol_records[start : start + block_size]
            parts: List[bytes] = []
            local_cursor = 0
            for sym, arr in group:
                crc = zlib.crc32(arr.tobytes())
                enc = MilzV2Engine._encode_soa_delta_compact(arr)
                parts.append(enc)
                sym_toc[sym] = [block_id, local_cursor, len(enc), len(arr), crc]
                local_cursor += len(enc)
            comp = compress_fn(b"".join(parts))
            f.write(comp)
            blocks_meta.append([cursor, len(comp)])
            cursor += len(comp)

        toc_obj = {"b": blocks_meta, "s": sym_toc}
        toc_bytes = zlib.compress(json.dumps(toc_obj, separators=(",", ":")).encode("utf-8"), level=6)
        f.write(toc_bytes)
        f.seek(0)
        f.write(HEADER_STRUCT.pack(MAGIC_SB, len(toc_bytes), cursor))
        f.flush()

    return {
        "blocks": len(blocks_meta),
        "symbols": len(sym_toc),
        "bytes": out_path.stat().st_size,
    }


def read_superblock_symbol(
    archive_path: Path,
    symbol: str,
    *,
    decompress_fn: Callable[[bytes], bytes],
    block_cache: Optional[Dict[int, bytes]] = None,
) -> np.ndarray:
    """Decode one symbol from a super-block archive, optionally reusing block_cache."""
    with open(archive_path, "rb") as f:
        hdr = f.read(HEADER_STRUCT.size)
        if len(hdr) != HEADER_STRUCT.size:
            raise IOError("Truncated super-block header")
        magic, toc_len, toc_offset = HEADER_STRUCT.unpack(hdr)
        if magic != MAGIC_SB:
            raise ValueError(f"Unexpected super-block magic: {magic!r}")
        f.seek(toc_offset)
        toc_obj = json.loads(zlib.decompress(f.read(toc_len)).decode("utf-8"))
        meta = toc_obj["s"].get(symbol)
        if not meta:
            return np.empty(0, dtype=MilzV2Engine.DTYPE_RECORD)
        block_id, local_off, local_len, cnt, expected_crc = meta
        if block_cache is not None and block_id in block_cache:
            block_raw = block_cache[block_id]
        else:
            file_off, comp_len = toc_obj["b"][block_id]
            f.seek(file_off)
            block_raw = decompress_fn(f.read(comp_len))
            if block_cache is not None:
                block_cache[block_id] = block_raw
        sym_raw = block_raw[local_off : local_off + local_len]
        arr = MilzV2Engine._decode_soa_delta_compact(sym_raw, cnt)
        if zlib.crc32(arr.tobytes()) != expected_crc:
            raise IOError(f"Super-block CRC mismatch for {symbol}")
        return arr


def decode_and_verify_all_superblocks(
    archive_path: Path,
    expected_records: Dict[str, np.ndarray],
    *,
    decompress_fn: Callable[[bytes], bytes],
) -> int:
    """Stream-decode every super-block once and verify bit-exact equality for all symbols."""
    total_rows = 0
    with open(archive_path, "rb") as f:
        hdr = f.read(HEADER_STRUCT.size)
        magic, toc_len, toc_offset = HEADER_STRUCT.unpack(hdr)
        if magic != MAGIC_SB:
            raise ValueError(f"Unexpected super-block magic: {magic!r}")
        f.seek(toc_offset)
        toc_obj = json.loads(zlib.decompress(f.read(toc_len)).decode("utf-8"))

        by_block: Dict[int, List[Tuple[str, List[int]]]] = {}
        for sym, meta in toc_obj["s"].items():
            by_block.setdefault(meta[0], []).append((sym, meta))

        for block_id, items in sorted(by_block.items()):
            file_off, comp_len = toc_obj["b"][block_id]
            f.seek(file_off)
            block_raw = decompress_fn(f.read(comp_len))
            for sym, (_, local_off, local_len, cnt, expected_crc) in items:
                arr = MilzV2Engine._decode_soa_delta_compact(block_raw[local_off : local_off + local_len], cnt)
                if zlib.crc32(arr.tobytes()) != expected_crc:
                    raise IOError(f"Super-block CRC mismatch for {sym}")
                MilzV2Engine._assert_records_bit_exact(expected_records[sym], arr, sym)
                total_rows += len(arr)
    return total_rows


def run_superblock_study(src_archive: Path = SRC_ARCHIVE) -> Dict[str, Any]:
    """Benchmark multi-symbol super-blocks vs per-symbol MILZ0003 zlib6 on a disposable copy."""
    if not src_archive.exists():
        raise FileNotFoundError(f"Source archive not found: {src_archive}")

    src_sha_before = _sha256_file(src_archive)
    expected_records: Dict[str, np.ndarray] = {}
    with open(src_archive, "rb") as f:
        magic, toc = MilzV2Engine._read_header_and_toc(f)
        for sym in sorted(toc.keys()):
            expected_records[sym] = MilzV2Engine._decode_symbol_chunk(f, magic, sym, toc[sym])

    sorted_items = sorted(expected_records.items(), key=lambda kv: kv[0])
    total_rows_expected = sum(len(arr) for _, arr in sorted_items)
    rng = random.Random(42)
    sample_syms = rng.sample([s for s, _ in sorted_items], min(50, len(sorted_items)))

    configs: List[Tuple[str, int, Callable[[bytes], bytes], Callable[[bytes], bytes]]] = [
        ("per_symbol_zlib6 (B=1)", 1, lambda b: zlib.compress(b, 6), zlib.decompress),
        ("superblock_zlib6_B8", 8, lambda b: zlib.compress(b, 6), zlib.decompress),
        ("superblock_zlib6_B16", 16, lambda b: zlib.compress(b, 6), zlib.decompress),
        ("superblock_zlib6_B32", 32, lambda b: zlib.compress(b, 6), zlib.decompress),
        ("superblock_zlib9_B16", 16, lambda b: zlib.compress(b, 9), zlib.decompress),
        ("superblock_zlib9_B32", 32, lambda b: zlib.compress(b, 9), zlib.decompress),
        ("superblock_bz2_9_B16", 16, lambda b: bz2.compress(b, 9), bz2.decompress),
        ("superblock_lzma3_B8", 8, lambda b: lzma.compress(b, preset=3), lzma.decompress),
        ("superblock_lzma3_B16", 16, lambda b: lzma.compress(b, preset=3), lzma.decompress),
        ("superblock_lzma3_B32", 32, lambda b: lzma.compress(b, preset=3), lzma.decompress),
        ("superblock_lzma3_B64", 64, lambda b: lzma.compress(b, preset=3), lzma.decompress),
    ]

    results: List[Dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="mil_sb_study_") as td:
        td_path = Path(td)
        for name, bsize, comp_fn, decomp_fn in configs:
            out_path = td_path / f"{name.replace(' ', '_')}.milz"

            tracemalloc.start()
            t0 = time.perf_counter()
            meta = build_superblock_archive(sorted_items, out_path, block_size=bsize, compress_fn=comp_fn)
            enc_s = time.perf_counter() - t0
            _, peak_enc = tracemalloc.get_traced_memory()
            tracemalloc.stop()

            tracemalloc.start()
            t0 = time.perf_counter()
            decoded_rows = decode_and_verify_all_superblocks(out_path, expected_records, decompress_fn=decomp_fn)
            dec_s = time.perf_counter() - t0
            _, peak_dec = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            assert decoded_rows == total_rows_expected

            # Cold seek latency (uncached per-symbol reads)
            cold_seeks_ms: List[float] = []
            for sym in sample_syms:
                ts = time.perf_counter()
                arr = read_superblock_symbol(out_path, sym, decompress_fn=decomp_fn)
                cold_seeks_ms.append((time.perf_counter() - ts) * 1000.0)
                MilzV2Engine._assert_records_bit_exact(expected_records[sym], arr, sym)

            # Repeated seek latency (uncached second pass vs cached-block pass)
            rep_uncached_ms: List[float] = []
            for sym in sample_syms:
                ts = time.perf_counter()
                _ = read_superblock_symbol(out_path, sym, decompress_fn=decomp_fn)
                rep_uncached_ms.append((time.perf_counter() - ts) * 1000.0)

            block_cache: Dict[int, bytes] = {}
            for sym in sample_syms:
                _ = read_superblock_symbol(out_path, sym, decompress_fn=decomp_fn, block_cache=block_cache)
            rep_cached_ms: List[float] = []
            for sym in sample_syms:
                ts = time.perf_counter()
                _ = read_superblock_symbol(out_path, sym, decompress_fn=decomp_fn, block_cache=block_cache)
                rep_cached_ms.append((time.perf_counter() - ts) * 1000.0)

            size_bytes = meta["bytes"]
            size_mib = round(size_bytes / (1024 * 1024), 2)
            results.append({
                "variant": name,
                "block_size": bsize,
                "blocks": meta["blocks"],
                "bytes": size_bytes,
                "mib": size_mib,
                "hits_35_42_mib_target": 35.0 <= size_mib <= 42.0,
                "encode_s": round(enc_s, 3),
                "full_decode_s": round(dec_s, 3),
                "cold_seek_median_ms": round(statistics.median(cold_seeks_ms), 3),
                "repeated_uncached_seek_median_ms": round(statistics.median(rep_uncached_ms), 3),
                "repeated_cached_seek_median_ms": round(statistics.median(rep_cached_ms), 3),
                "peak_encode_mib": round(peak_enc / (1024 * 1024), 2),
                "peak_decode_mib": round(peak_dec / (1024 * 1024), 2),
                "bit_exact_rows_verified": decoded_rows,
            })

    src_sha_after = _sha256_file(src_archive)
    assert src_sha_before == src_sha_after
    return {
        "source_archive": str(src_archive),
        "source_sha256": src_sha_before,
        "tracked_archive_unchanged": src_sha_before == src_sha_after,
        "symbols": len(sorted_items),
        "rows": total_rows_expected,
        "variants": results,
    }


if __name__ == "__main__":
    print(json.dumps(run_superblock_study(), indent=2))
