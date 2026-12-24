"""
Hermetic regression tests for the MILZ0003 lossless inner-format prototype (Phase 1 / C-12).
Never reads or modifies data/archive/bhavcopy_15y.milz.
"""

from __future__ import annotations

import json
import os
import zlib

import numpy as np
import pytest

from scripts.prototype_milz_inner_reencode import (
    DTYPE,
    _assert_bit_exact,
    _soa_delta_compact_bytes,
    _soa_delta_compact_decode,
    _soa_raw_bytes,
    _soa_raw_decode,
)
from src.storage.milzv2_engine import HEADER_STRUCT, MilzV2Engine


def _make_sample_records(n: int, *, include_int64_jump: bool = False) -> np.ndarray:
    arr = np.empty(n, dtype=DTYPE)
    if n == 0:
        return arr
    rng = np.random.default_rng(42)
    base_ep = 18000
    steps = rng.choice([1, 1, 1, 3], size=n)
    arr["epoch_days"] = base_ep + np.cumsum(steps).astype(np.int32)

    close = np.empty(n, dtype=np.int64)
    close[0] = 150000  # ₹1,500.00
    for i in range(1, n):
        close[i] = max(100, close[i - 1] + int(rng.integers(-2500, 2600)))
    if include_int64_jump and n >= 2:
        close[-1] = 3_500_000_000  # > int32 max jump from previous close

    op = np.maximum(100, close + rng.integers(-600, 600, size=n))
    hi = np.maximum(op, close) + rng.integers(0, 800, size=n)
    lo = np.maximum(1, np.minimum(op, close) - rng.integers(0, 800, size=n))

    arr["open_paise"] = op.astype(np.uint32)
    arr["high_paise"] = hi.astype(np.uint32)
    arr["low_paise"] = lo.astype(np.uint32)
    arr["close_paise"] = close.astype(np.uint32)
    arr["adj_close_paise"] = close.astype(np.uint32)

    afc = np.ones(n, dtype=np.float64)
    if n >= 5:
        afc[n // 2 :] = 0.5  # simulated 2:1 split cumulative factor
    arr["adj_factor_cum"] = afc
    arr["volume"] = rng.integers(10_000, 5_000_000, size=n, dtype=np.uint64)
    arr["delivery_qty"] = arr["volume"] // 2
    arr["turnover"] = (arr["volume"].astype(np.float64) * (arr["close_paise"].astype(np.float64) / 100.0))
    arr["trades_count"] = rng.integers(100, 50_000, size=n, dtype=np.uint32)
    arr["provenance_code"] = rng.choice([1, 2, 3], size=n).astype(np.uint8)
    return arr


@pytest.mark.parametrize("n", [0, 1, 2, 250])
def test_soa_encodings_bit_exact_roundtrip(n: int) -> None:
    arr = _make_sample_records(n)

    raw_soa = _soa_raw_bytes(arr)
    dec_soa = _soa_raw_decode(raw_soa, n)
    _assert_bit_exact(arr, dec_soa, f"soa_raw_{n}")

    raw_delta = _soa_delta_compact_bytes(arr)
    dec_delta = _soa_delta_compact_decode(raw_delta, n)
    _assert_bit_exact(arr, dec_delta, f"soa_delta_{n}")


def test_soa_delta_compact_handles_int64_jump_and_ieee754_edge_bits() -> None:
    arr = _make_sample_records(12, include_int64_jump=True)
    # Inject exact bit patterns: -0.0 and NaN into float64 columns
    arr["turnover"][0] = -0.0
    arr["turnover"][1] = float("nan")
    arr["adj_factor_cum"][2] = -0.0
    arr["adj_factor_cum"][3] = float("nan")

    payload = _soa_delta_compact_bytes(arr)
    decoded = _soa_delta_compact_decode(payload, len(arr))
    _assert_bit_exact(arr, decoded, "edge_bits_and_int64_jump")


def test_soa_delta_compact_beats_aos_zlib6_on_realistic_chunk() -> None:
    arr = _make_sample_records(1000)
    aos_comp = zlib.compress(arr.tobytes(), level=6)
    soa_delta_comp = zlib.compress(_soa_delta_compact_bytes(arr), level=6)
    assert len(soa_delta_comp) < len(aos_comp)


def test_versioned_reader_accepts_milz0003_and_rejects_unsupported_magic(tmp_path) -> None:
    v3_empty = tmp_path / "empty_v3.milz"
    toc = zlib.compress(json.dumps({}).encode("utf-8"), level=6)
    v3_empty.write_bytes(HEADER_STRUCT.pack(b"MILZ0003", len(toc), HEADER_STRUCT.size) + toc)
    assert MilzV2Engine.read_archive_version(v3_empty) == b"MILZ0003"
    assert MilzV2Engine.read_toc(v3_empty) == {}
    assert MilzV2Engine.read_symbols(v3_empty).empty

    bad_path = tmp_path / "unsupported.milz"
    bad_path.write_bytes(HEADER_STRUCT.pack(b"MILZ0099", len(toc), HEADER_STRUCT.size) + toc)
    with pytest.raises(ValueError, match="Unsupported archive magic"):
        MilzV2Engine.read_archive_version(bad_path)
    with pytest.raises(ValueError, match="Unsupported archive magic"):
        MilzV2Engine.read_toc(bad_path)
    with pytest.raises(ValueError, match="Unsupported archive magic"):
        MilzV2Engine.read_symbols(bad_path)


def _make_sample_dataframe() -> "pd.DataFrame":
    import pandas as pd

    rows = []
    for sym_i, sym in enumerate(("INFY", "RELIANCE", "TCS")):
        for d_i in range(8):
            dt = f"2025-01-{10 + d_i:02d}"
            px = 1500.0 + sym_i * 400.0 + d_i * 7.25
            rows.append({
                "symbol": sym,
                "trading_date": dt,
                "open": px - 4.0,
                "high": px + 11.5,
                "low": px - 9.25,
                "close": px,
                "adj_close": px,
                "adj_factor_cum": 0.5 if (sym == "RELIANCE" and d_i >= 4) else 1.0,
                "volume": 1_000_000 + d_i * 15_000 + sym_i * 100_000,
                "delivery_qty": 450_000 + d_i * 5_000,
                "turnover": (1_000_000 + d_i * 15_000) * px,
                "trades_count": 25_000 + d_i * 300,
                "provenance_class": "EXCHANGE_OFFICIAL" if d_i % 2 == 0 else "DELAYED_VENDOR",
            })
    return pd.DataFrame(rows)


def test_v2_default_writer_and_v3_bit_exact_single_multi_symbol_reads(tmp_path) -> None:
    import pandas as pd
    from src.storage.milzv2_engine import MAGIC_V2, MAGIC_V3

    df = _make_sample_dataframe()
    p_v2 = tmp_path / "archive_v2.milz"
    p_v3 = tmp_path / "archive_v3.milz"

    # Default build_archive must remain MILZ0002 for production callers
    res_v2 = MilzV2Engine.build_archive(df, p_v2)
    res_v3 = MilzV2Engine.build_archive_v3(df, p_v3)
    assert res_v2["format_version"] == 2
    assert res_v3["format_version"] == 3
    assert MilzV2Engine.read_archive_version(p_v2) == MAGIC_V2
    assert MilzV2Engine.read_archive_version(p_v3) == MAGIC_V3

    # Bit-exact raw DTYPE_RECORD equality across every symbol
    for sym in ("INFY", "RELIANCE", "TCS"):
        rec_v2 = MilzV2Engine.read_symbol_records(p_v2, sym)
        rec_v3 = MilzV2Engine.read_symbol_records(p_v3, sym)
        _assert_bit_exact(rec_v2, rec_v3, sym)

    # Single-symbol and multi-symbol DataFrame parity (including date filters)
    s_v2 = MilzV2Engine.read_symbols(p_v2, symbols=["RELIANCE"], start_date="2025-01-12", end_date="2025-01-16")
    s_v3 = MilzV2Engine.read_symbols(p_v3, symbols=["RELIANCE"], start_date="2025-01-12", end_date="2025-01-16")
    pd.testing.assert_frame_equal(s_v2, s_v3)

    m_v2 = MilzV2Engine.read_symbols(p_v2, symbols=["TCS", "INFY"])
    m_v3 = MilzV2Engine.read_symbols(p_v3, symbols=["TCS", "INFY"])
    pd.testing.assert_frame_equal(m_v2, m_v3)


def test_corrupt_chunks_invalid_metadata_and_truncated_files(tmp_path) -> None:
    df = _make_sample_dataframe()
    p_v3 = tmp_path / "valid_v3.milz"
    MilzV2Engine.build_archive_v3(df, p_v3)
    raw_bytes = bytearray(p_v3.read_bytes())

    # 1. Truncated header
    trunc_hdr = tmp_path / "trunc_hdr.milz"
    trunc_hdr.write_bytes(raw_bytes[:10])
    with pytest.raises(IOError, match="Truncated MILZ archive header"):
        MilzV2Engine.read_toc(trunc_hdr)

    # 2. Truncated file mid-chunk/TOC
    trunc_body = tmp_path / "trunc_body.milz"
    trunc_body.write_bytes(raw_bytes[:-12])
    with pytest.raises(IOError):
        MilzV2Engine.read_symbols(trunc_body)

    # 3. Corrupt chunk payload (flip byte inside first symbol chunk)
    corrupt_chunk = tmp_path / "corrupt_chunk.milz"
    bad = bytearray(raw_bytes)
    bad[HEADER_STRUCT.size + 5] ^= 0xFF
    corrupt_chunk.write_bytes(bad)
    with pytest.raises(IOError):
        MilzV2Engine.read_symbols(corrupt_chunk, symbols=["INFY"])

    # 4. Invalid TOC metadata (non-dict JSON or malformed entry)
    bad_toc_path = tmp_path / "bad_toc.milz"
    bad_toc_comp = zlib.compress(json.dumps({"INFY": [0, 1, 2]}).encode("utf-8"), level=6)
    bad_toc_path.write_bytes(HEADER_STRUCT.pack(b"MILZ0003", len(bad_toc_comp), HEADER_STRUCT.size) + bad_toc_comp)
    with pytest.raises(IOError, match="Corrupt MILZ TOC entry"):
        MilzV2Engine.read_toc(bad_toc_path)


def test_interrupted_migration_recovery_and_preserve_on_verification_failure(tmp_path) -> None:
    from src.storage.milzv2_engine import MAGIC_V2, MAGIC_V3, _sha256_file

    df = _make_sample_dataframe()
    archive_path = tmp_path / "bhavcopy.milz"
    MilzV2Engine.build_archive(df, archive_path, format_version=2)
    orig_sha = _sha256_file(archive_path)

    # Simulate stale temp file left by a crashed PID (9999999)
    stale_tmp = tmp_path / "bhavcopy.milz.tmp.9999999"
    stale_tmp.write_bytes(b"partial-crashed-migration")
    assert stale_tmp.exists()

    # Verification failure must preserve original MILZ0002 archive and clean up temp files
    with pytest.raises(IOError, match="Injected MILZ0003 verification failure"):
        MilzV2Engine.migrate_v2_to_v3(archive_path, inject_verification_failure=True)

    assert not stale_tmp.exists()
    assert not (tmp_path / f"bhavcopy.milz.tmp.{os.getpid()}").exists()
    assert _sha256_file(archive_path) == orig_sha
    assert MilzV2Engine.read_archive_version(archive_path) == MAGIC_V2

    # Clean migration succeeds, writes .v2.bak, and produces readable MILZ0003
    res = MilzV2Engine.migrate_v2_to_v3(archive_path, keep_backup=True)
    assert res["status"] == "MIGRATED_TO_MILZ0003"
    assert res["source_sha256"] == orig_sha
    assert res["symbols"] == 3
    assert res["rows"] == 24
    assert MilzV2Engine.read_archive_version(archive_path) == MAGIC_V3
    assert (tmp_path / "bhavcopy.milz.v2.bak").exists()
    assert _sha256_file(tmp_path / "bhavcopy.milz.v2.bak") == orig_sha


def test_superblock_roundtrip_bit_exact_and_block_cache(tmp_path) -> None:
    from scripts.prototype_milz_superblocks import (
        build_superblock_archive,
        decode_and_verify_all_superblocks,
        read_superblock_symbol,
    )

    items = [
        ("INFY", _make_sample_records(12, include_int64_jump=True)),
        ("RELIANCE", _make_sample_records(15)),
        ("TCS", _make_sample_records(10)),
    ]
    items[0][1]["turnover"][0] = -0.0
    items[0][1]["adj_factor_cum"][1] = float("nan")
    expected = dict(items)

    sb_path = tmp_path / "sb_test.milz"
    meta = build_superblock_archive(
        items,
        sb_path,
        block_size=2,
        compress_fn=lambda b: zlib.compress(b, 6),
    )
    assert meta["blocks"] == 2
    assert meta["symbols"] == 3

    rows = decode_and_verify_all_superblocks(sb_path, expected, decompress_fn=zlib.decompress)
    assert rows == 37

    cache = {}
    for sym, exp_arr in items:
        got = read_superblock_symbol(sb_path, sym, decompress_fn=zlib.decompress, block_cache=cache)
        _assert_bit_exact(exp_arr, got, sym)
    # Repeated cached read
    got_cached = read_superblock_symbol(sb_path, "INFY", decompress_fn=zlib.decompress, block_cache=cache)
    _assert_bit_exact(expected["INFY"], got_cached, "INFY_cached")
