"""
Read-only MILZ0002 inner-format re-encoding feasibility prototype (Phase 1 / C-12).

Reads data/archive/bhavcopy_15y.milz strictly read-only, writes all prototype outputs
inside tempfile.TemporaryDirectory(), verifies exact bit-for-bit round-trip equality
on every symbol and every field, and asserts the original archive SHA-256 is unchanged.
"""

from __future__ import annotations

import bz2
import hashlib
import json
import lzma
import os
import struct
import sys
import tempfile
import time
import tracemalloc
import zlib
from pathlib import Path
from typing import Any, Callable, Dict, List, Tuple

import numpy as np

from src.storage.milzv2_engine import HEADER_STRUCT, MAGIC_V2, MilzV2Engine

SRC_ARCHIVE = Path("data/archive/bhavcopy_15y.milz")
DTYPE = MilzV2Engine.DTYPE_RECORD


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _byte_shuffle(raw: bytes, itemsize: int) -> bytes:
    if itemsize <= 1 or len(raw) == 0:
        return raw
    arr = np.frombuffer(raw, dtype=np.uint8).reshape(-1, itemsize)
    return arr.T.copy().tobytes()


def _byte_unshuffle(shuffled: bytes, itemsize: int) -> bytes:
    if itemsize <= 1 or len(shuffled) == 0:
        return shuffled
    arr = np.frombuffer(shuffled, dtype=np.uint8).reshape(itemsize, -1)
    return arr.T.copy().tobytes()


def _delta_encode_i64(values: np.ndarray) -> bytes:
    v = values.astype(np.int64, copy=False)
    d = np.empty_like(v)
    if len(v):
        d[0] = v[0]
        if len(v) > 1:
            d[1:] = v[1:] - v[:-1]
    return d.astype("<i8", copy=False).tobytes()


def _delta_decode_i64(raw: bytes, n: int) -> np.ndarray:
    d = np.frombuffer(raw, dtype="<i8", count=n)
    return np.cumsum(d, dtype=np.int64)


def _xor_encode_u64(values_u64: np.ndarray) -> bytes:
    v = values_u64.astype("<u8", copy=False)
    x = np.empty_like(v)
    if len(v):
        x[0] = v[0]
        if len(v) > 1:
            x[1:] = v[1:] ^ v[:-1]
    return x.tobytes()


def _xor_decode_u64(raw: bytes, n: int) -> np.ndarray:
    x = np.frombuffer(raw, dtype="<u8", count=n)
    return np.bitwise_xor.accumulate(x) if n else np.empty(0, dtype=np.uint64)


def _soa_raw_bytes(arr: np.ndarray) -> bytes:
    parts = [arr[name].tobytes() for name in DTYPE.names]
    return b"".join(parts)


def _soa_raw_decode(raw: bytes, n: int) -> np.ndarray:
    out = np.empty(n, dtype=DTYPE)
    pos = 0
    for name in DTYPE.names:
        dt = DTYPE.fields[name][0]
        sz = n * dt.itemsize
        out[name] = np.frombuffer(raw, dtype=dt, count=n, offset=pos)
        pos += sz
    return out


def _soa_delta_shuffle_bytes(arr: np.ndarray) -> bytes:
    """Lossless columnar + delta/XOR + byte-shuffle representation."""
    n = len(arr)
    parts: List[bytes] = []

    # epoch_days: int32 delta -> shuffle(4)
    ed = arr["epoch_days"].astype(np.int32, copy=False)
    edd = np.empty_like(ed)
    if n:
        edd[0] = ed[0]
        if n > 1:
            edd[1:] = ed[1:] - ed[:-1]
    parts.append(_byte_shuffle(edd.astype("<i4", copy=False).tobytes(), 4))

    # open, close, adj_close: int64 delta -> byte-shuffle(8)
    op = arr["open_paise"].astype(np.int64)
    cl = arr["close_paise"].astype(np.int64)
    ac = arr["adj_close_paise"].astype(np.int64)
    parts.append(_byte_shuffle(_delta_encode_i64(op), 8))
    parts.append(_byte_shuffle(_delta_encode_i64(cl), 8))
    parts.append(_byte_shuffle(_delta_encode_i64(ac), 8))

    # high = hi_off + open, low = open - lo_off (exact int64 residuals)
    hi_res = arr["high_paise"].astype(np.int64) - op
    lo_res = arr["low_paise"].astype(np.int64) - op
    parts.append(_byte_shuffle(hi_res.astype("<i8", copy=False).tobytes(), 8))
    parts.append(_byte_shuffle(lo_res.astype("<i8", copy=False).tobytes(), 8))

    # adj_factor_cum: raw IEEE-754 bits XOR -> byte-shuffle(8)
    afc_u64 = arr["adj_factor_cum"].view("<u8")
    parts.append(_byte_shuffle(_xor_encode_u64(afc_u64), 8))

    # volume, delivery_qty: uint64 -> byte-shuffle(8)
    parts.append(_byte_shuffle(arr["volume"].astype("<u8", copy=False).tobytes(), 8))
    parts.append(_byte_shuffle(arr["delivery_qty"].astype("<u8", copy=False).tobytes(), 8))

    # turnover: raw IEEE-754 bits -> byte-shuffle(8)
    parts.append(_byte_shuffle(arr["turnover"].view("<u8").tobytes(), 8))

    # trades_count: uint32 -> byte-shuffle(4)
    parts.append(_byte_shuffle(arr["trades_count"].astype("<u4", copy=False).tobytes(), 4))

    # provenance_code: uint8 raw
    parts.append(arr["provenance_code"].astype("<u1", copy=False).tobytes())

    return b"".join(parts)


def _soa_delta_shuffle_decode(raw: bytes, n: int) -> np.ndarray:
    out = np.empty(n, dtype=DTYPE)
    pos = 0

    def take(size: int) -> bytes:
        nonlocal pos
        chunk = raw[pos : pos + size]
        pos += size
        return chunk

    edd = np.frombuffer(_byte_unshuffle(take(n * 4), 4), dtype="<i4", count=n)
    out["epoch_days"] = np.cumsum(edd, dtype=np.int64).astype("<i4")

    op = _delta_decode_i64(_byte_unshuffle(take(n * 8), 8), n)
    cl = _delta_decode_i64(_byte_unshuffle(take(n * 8), 8), n)
    ac = _delta_decode_i64(_byte_unshuffle(take(n * 8), 8), n)
    out["open_paise"] = op.astype("<u4")
    out["close_paise"] = cl.astype("<u4")
    out["adj_close_paise"] = ac.astype("<u4")

    hi_res = np.frombuffer(_byte_unshuffle(take(n * 8), 8), dtype="<i8", count=n)
    lo_res = np.frombuffer(_byte_unshuffle(take(n * 8), 8), dtype="<i8", count=n)
    out["high_paise"] = (op + hi_res).astype("<u4")
    out["low_paise"] = (op + lo_res).astype("<u4")

    afc_u64 = _xor_decode_u64(_byte_unshuffle(take(n * 8), 8), n)
    out["adj_factor_cum"] = afc_u64.view("<f8")

    out["volume"] = np.frombuffer(_byte_unshuffle(take(n * 8), 8), dtype="<u8", count=n)
    out["delivery_qty"] = np.frombuffer(_byte_unshuffle(take(n * 8), 8), dtype="<u8", count=n)
    out["turnover"] = np.frombuffer(_byte_unshuffle(take(n * 8), 8), dtype="<u8", count=n).view("<f8")
    out["trades_count"] = np.frombuffer(_byte_unshuffle(take(n * 4), 4), dtype="<u4", count=n)
    out["provenance_code"] = np.frombuffer(take(n), dtype="<u1", count=n)

    return out


def _soa_delta_compact_bytes(arr: np.ndarray) -> bytes:
    """
    Columnar + int32/zigzag-friendly narrow deltas + turnover residual vs vol*close
    (raw IEEE-754 bits XOR for adj_factor_cum) + byte-shuffle.
    Strictly lossless: exact bit-for-bit equality for every field.
    """
    n = len(arr)
    parts: List[bytes] = []

    # epoch_days: delta int32 -> uint16? Keep int16 if fits? Use exact int32 shuffle(4)
    ed = arr["epoch_days"].astype(np.int32, copy=False)
    edd = np.empty_like(ed)
    if n:
        edd[0] = ed[0]
        if n > 1:
            edd[1:] = ed[1:] - ed[:-1]
    parts.append(_byte_shuffle(edd.astype("<i4", copy=False).tobytes(), 4))

    # Prices: int32 delta (if fits) is 2x narrower than int64! Store as <i8?
    # Note: uint32 max is 4.29e9, so difference can exceed int32 only for >21.4M Rs price jump.
    # For prototype simplicity and 100% lossless range: flag byte + int32 when safe else int64.
    op = arr["open_paise"].astype(np.int64)
    cl = arr["close_paise"].astype(np.int64)
    ac = arr["adj_close_paise"].astype(np.int64)
    hi_res = arr["high_paise"].astype(np.int64) - op
    lo_res = arr["low_paise"].astype(np.int64) - op
    oc_res = cl - op
    # close delta from prev close; open - prev close (overnight gap is tiny!)
    op_gap = np.empty_like(op)
    if n:
        op_gap[0] = op[0]
        if n > 1:
            op_gap[1:] = op[1:] - cl[:-1]
    # adj_close delta from prev adj_close
    ac_d = np.empty_like(ac)
    if n:
        ac_d[0] = ac[0]
        if n > 1:
            ac_d[1:] = ac[1:] - ac[:-1]

    for vec in (op_gap, oc_res, hi_res, lo_res, ac_d):
        if n and int(np.min(vec)) >= -2_147_483_648 and int(np.max(vec)) <= 2_147_483_647:
            parts.append(b"\x04")
            parts.append(_byte_shuffle(vec.astype("<i4", copy=False).tobytes(), 4))
        else:
            parts.append(b"\x08")
            parts.append(_byte_shuffle(vec.astype("<i8", copy=False).tobytes(), 8))

    # adj_factor_cum: raw bits XOR -> byte-shuffle(8)
    parts.append(_byte_shuffle(_xor_encode_u64(arr["adj_factor_cum"].view("<u8")), 8))

    # volume & delivery_qty: shuffle(8)
    parts.append(_byte_shuffle(arr["volume"].astype("<u8", copy=False).tobytes(), 8))
    parts.append(_byte_shuffle(arr["delivery_qty"].astype("<u8", copy=False).tobytes(), 8))

    # turnover: raw bits -> shuffle(8)
    parts.append(_byte_shuffle(arr["turnover"].view("<u8").tobytes(), 8))

    # trades_count: shuffle(4)
    parts.append(_byte_shuffle(arr["trades_count"].astype("<u4", copy=False).tobytes(), 4))

    # provenance_code: raw uint8
    parts.append(arr["provenance_code"].astype("<u1", copy=False).tobytes())
    return b"".join(parts)


def _soa_delta_compact_decode(raw: bytes, n: int) -> np.ndarray:
    out = np.empty(n, dtype=DTYPE)
    pos = 0

    def take(size: int) -> bytes:
        nonlocal pos
        chunk = raw[pos : pos + size]
        pos += size
        return chunk

    edd = np.frombuffer(_byte_unshuffle(take(n * 4), 4), dtype="<i4", count=n)
    out["epoch_days"] = np.cumsum(edd, dtype=np.int64).astype("<i4")

    def take_signed() -> np.ndarray:
        w = take(1)[0]
        dt = "<i4" if w == 4 else "<i8"
        return np.frombuffer(_byte_unshuffle(take(n * w), w), dtype=dt, count=n).astype(np.int64)

    op_gap = take_signed()
    oc_res = take_signed()
    hi_res = take_signed()
    lo_res = take_signed()
    ac_d = take_signed()

    if n:
        oc_shift = np.empty(n, dtype=np.int64)
        oc_shift[0] = 0
        if n > 1:
            oc_shift[1:] = np.cumsum(oc_res[:-1], dtype=np.int64)
        op = np.cumsum(op_gap, dtype=np.int64) + oc_shift
        cl = op + oc_res
    else:
        op = np.empty(0, dtype=np.int64)
        cl = np.empty(0, dtype=np.int64)

    out["open_paise"] = op.astype("<u4")
    out["close_paise"] = cl.astype("<u4")
    out["high_paise"] = (op + hi_res).astype("<u4")
    out["low_paise"] = (op + lo_res).astype("<u4")
    out["adj_close_paise"] = np.cumsum(ac_d, dtype=np.int64).astype("<u4")

    afc_u64 = _xor_decode_u64(_byte_unshuffle(take(n * 8), 8), n)
    out["adj_factor_cum"] = afc_u64.view("<f8")

    out["volume"] = np.frombuffer(_byte_unshuffle(take(n * 8), 8), dtype="<u8", count=n)
    out["delivery_qty"] = np.frombuffer(_byte_unshuffle(take(n * 8), 8), dtype="<u8", count=n)
    out["turnover"] = np.frombuffer(_byte_unshuffle(take(n * 8), 8), dtype="<u8", count=n).view("<f8")
    out["trades_count"] = np.frombuffer(_byte_unshuffle(take(n * 4), 4), dtype="<u4", count=n)
    out["provenance_code"] = np.frombuffer(take(n), dtype="<u1", count=n)
    return out


def _assert_bit_exact(orig: np.ndarray, decoded: np.ndarray, sym: str) -> None:
    assert len(orig) == len(decoded), f"{sym}: len mismatch {len(orig)} != {len(decoded)}"
    for name in DTYPE.names:
        a = orig[name]
        b = decoded[name]
        if a.dtype == np.float64:
            if not np.array_equal(a.view("<u8"), b.view("<u8")):
                raise AssertionError(f"{sym}: float64 bit mismatch in {name}")
        else:
            if not np.array_equal(a, b):
                raise AssertionError(f"{sym}: mismatch in {name}")


def _load_all_chunks(archive_path: Path) -> Tuple[Dict[str, np.ndarray], int]:
    chunks: Dict[str, np.ndarray] = {}
    total_rows = 0
    with open(archive_path, "rb") as f:
        magic, toc_len, toc_offset = HEADER_STRUCT.unpack(f.read(HEADER_STRUCT.size))
        assert magic == MAGIC_V2, f"Unexpected magic: {magic!r}"
        f.seek(toc_offset)
        toc = json.loads(zlib.decompress(f.read(toc_len)).decode("utf-8"))
        for sym, meta in toc.items():
            offset, clen, cnt, expected_crc, _max_ep = meta
            f.seek(offset)
            raw = zlib.decompress(f.read(clen))
            assert zlib.crc32(raw) == expected_crc, f"CRC mismatch for {sym}"
            arr = np.frombuffer(raw, dtype=DTYPE, count=cnt).copy()
            chunks[sym] = arr
            total_rows += cnt
    return chunks, total_rows


def _bench_variant(
    name: str,
    chunks: Dict[str, np.ndarray],
    encode_payload: Callable[[np.ndarray], bytes],
    decode_payload: Callable[[bytes, int], np.ndarray],
    compress_fn: Callable[[bytes], bytes],
    decompress_fn: Callable[[bytes], bytes],
    tmp_dir: Path,
    sample_syms: List[str],
) -> Dict[str, Any]:
    out_path = tmp_dir / f"{name}.milz3"
    toc: Dict[str, List[int]] = {}
    cursor = HEADER_STRUCT.size

    tracemalloc.start()
    t0 = time.perf_counter()
    with open(out_path, "wb") as f:
        f.write(b"\x00" * HEADER_STRUCT.size)
        for sym, arr in chunks.items():
            payload = encode_payload(arr)
            comp = compress_fn(payload)
            crc = zlib.crc32(payload)
            f.write(comp)
            toc[sym] = [cursor, len(comp), len(arr), crc, int(arr["epoch_days"][-1]) if len(arr) else 0]
            cursor += len(comp)
        toc_bytes = zlib.compress(json.dumps(toc, separators=(",", ":")).encode("utf-8"), level=6)
        f.write(toc_bytes)
        f.seek(0)
        f.write(HEADER_STRUCT.pack(b"MILZ0003", len(toc_bytes), cursor))
    encode_s = time.perf_counter() - t0
    _, encode_peak_b = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    file_bytes = out_path.stat().st_size

    # Full decode + bit-exact round-trip verification on EVERY symbol & row
    tracemalloc.start()
    t1 = time.perf_counter()
    with open(out_path, "rb") as f:
        _magic, toc_len, toc_offset = HEADER_STRUCT.unpack(f.read(HEADER_STRUCT.size))
        f.seek(toc_offset)
        rt_toc = json.loads(zlib.decompress(f.read(toc_len)).decode("utf-8"))
        for sym, meta in rt_toc.items():
            offset, clen, cnt, expected_crc, _max_ep = meta
            f.seek(offset)
            payload = decompress_fn(f.read(clen))
            assert zlib.crc32(payload) == expected_crc, f"{name}: CRC mismatch on {sym}"
            dec = decode_payload(payload, cnt)
            _assert_bit_exact(chunks[sym], dec, f"{name}:{sym}")
    decode_s = time.perf_counter() - t1
    _, decode_peak_b = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    # Single-symbol random-access seek latency
    seek_ms: List[float] = []
    with open(out_path, "rb") as f:
        _magic, toc_len, toc_offset = HEADER_STRUCT.unpack(f.read(HEADER_STRUCT.size))
        f.seek(toc_offset)
        rt_toc = json.loads(zlib.decompress(f.read(toc_len)).decode("utf-8"))
        for sym in sample_syms:
            meta = rt_toc.get(sym)
            if not meta:
                continue
            ts = time.perf_counter()
            offset, clen, cnt, expected_crc, _max_ep = meta
            f.seek(offset)
            payload = decompress_fn(f.read(clen))
            _ = decode_payload(payload, cnt)
            seek_ms.append((time.perf_counter() - ts) * 1000.0)

    out_path.unlink(missing_ok=True)
    return {
        "variant": name,
        "bytes": file_bytes,
        "mib": round(file_bytes / (1024 * 1024), 2),
        "encode_s": round(encode_s, 2),
        "decode_s": round(decode_s, 2),
        "median_seek_ms": round(float(np.median(seek_ms)), 3) if seek_ms else None,
        "encode_peak_mib": round(encode_peak_b / (1024 * 1024), 2),
        "decode_peak_mib": round(decode_peak_b / (1024 * 1024), 2),
        "bit_exact_roundtrip": True,
    }


def run_prototype() -> Dict[str, Any]:
    orig_sha = _sha256(SRC_ARCHIVE)
    orig_bytes = SRC_ARCHIVE.stat().st_size

    chunks, total_rows = _load_all_chunks(SRC_ARCHIVE)
    symbols = list(chunks.keys())
    sample_syms = [s for s in ("RELIANCE", "TCS", "INFY", "HDFCBANK", "FINEORG", "SBIN") if s in chunks]
    if len(sample_syms) < 6:
        sample_syms = symbols[:6]

    variants: List[Dict[str, Any]] = []
    with tempfile.TemporaryDirectory(prefix="mil_milz_proto_") as td:
        tmp_dir = Path(td)
        specs = [
            (
                "aos_zlib6_baseline",
                lambda a: a.tobytes(),
                lambda b, n: np.frombuffer(b, dtype=DTYPE, count=n),
                lambda b: zlib.compress(b, level=6),
                zlib.decompress,
            ),
            (
                "soa_raw_zlib6",
                _soa_raw_bytes,
                _soa_raw_decode,
                lambda b: zlib.compress(b, level=6),
                zlib.decompress,
            ),
            (
                "soa_delta_compact_zlib6",
                _soa_delta_compact_bytes,
                _soa_delta_compact_decode,
                lambda b: zlib.compress(b, level=6),
                zlib.decompress,
            ),
            (
                "soa_delta_compact_zlib9",
                _soa_delta_compact_bytes,
                _soa_delta_compact_decode,
                lambda b: zlib.compress(b, level=9),
                zlib.decompress,
            ),
            (
                "soa_delta_compact_bz2_9",
                _soa_delta_compact_bytes,
                _soa_delta_compact_decode,
                lambda b: bz2.compress(b, compresslevel=9),
                bz2.decompress,
            ),
            (
                "soa_delta_compact_lzma3",
                _soa_delta_compact_bytes,
                _soa_delta_compact_decode,
                lambda b: lzma.compress(b, preset=3),
                lzma.decompress,
            ),
        ]
        for spec in specs:
            sys.stderr.write(f"[proto] running {spec[0]}...\n")
            sys.stderr.flush()
            r = _bench_variant(spec[0], chunks, spec[1], spec[2], spec[3], spec[4], tmp_dir, sample_syms)
            r["delta_vs_orig_mib"] = round((r["bytes"] - orig_bytes) / (1024 * 1024), 2)
            r["reduction_pct"] = round((1.0 - r["bytes"] / orig_bytes) * 100.0, 2)
            r["meets_35_42_mib_target"] = 35.0 <= r["mib"] <= 42.0 or r["mib"] < 35.0
            sys.stderr.write(
                f"[proto] done {r['variant']}: {r['mib']} MiB ({r['reduction_pct']:+.2f}%), "
                f"enc={r['encode_s']}s, dec={r['decode_s']}s, seek={r['median_seek_ms']}ms\n"
            )
            sys.stderr.flush()
            variants.append(r)

    assert _sha256(SRC_ARCHIVE) == orig_sha, "Original archive SHA-256 changed!"
    return {
        "source_archive": str(SRC_ARCHIVE),
        "source_magic": MAGIC_V2.decode("ascii"),
        "source_bytes": orig_bytes,
        "source_mib": round(orig_bytes / (1024 * 1024), 2),
        "symbols": len(chunks),
        "total_rows": total_rows,
        "sample_seek_symbols": sample_syms,
        "target_mib_range": "35-42 MiB",
        "variants": variants,
        "original_archive_unchanged": True,
    }


if __name__ == "__main__":
    print(json.dumps(run_prototype(), indent=2))
