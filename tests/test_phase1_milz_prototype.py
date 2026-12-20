"""
Hermetic regression tests for the MILZ0003 lossless inner-format prototype (Phase 1 / C-12).
Never reads or modifies data/archive/bhavcopy_15y.milz.
"""

from __future__ import annotations

import json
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


def test_milzv2_reader_rejects_milz0003_magic_explicitly(tmp_path) -> None:
    fake_path = tmp_path / "future.milz"
    toc = zlib.compress(json.dumps({}).encode("utf-8"), level=6)
    fake_path.write_bytes(HEADER_STRUCT.pack(b"MILZ0003", len(toc), HEADER_STRUCT.size) + toc)

    with pytest.raises(ValueError, match="Unsupported archive magic"):
        MilzV2Engine.read_toc(fake_path)
    with pytest.raises(ValueError, match="Unsupported archive magic"):
        MilzV2Engine.read_symbols(fake_path)
