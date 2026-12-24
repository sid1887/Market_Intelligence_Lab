"""
src/storage/milzv2_engine.py
MILZ0002 — Fixed-Point Binary Cold Archive & Unified Hot/Cold HistoryLoader.

Stores full 15Y+ (2011-present) NSE equity OHLCV + Total-Return cumulative factors
with exact paise precision (uint32), O(N) single-pass build, CRC32 per symbol chunk,
and fast random-access symbol seeks (~1.5 ms) so SQLite hot tier stays < 350 MB.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sqlite3
import struct
import zlib
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

import numpy as np
import pandas as pd

MAGIC_V2 = b"MILZ0002"
MAGIC_V3 = b"MILZ0003"
SUPPORTED_MAGICS = (MAGIC_V2, MAGIC_V3)
HEADER_STRUCT = struct.Struct("<8sIQ")  # magic(8), toc_compressed_len(4), toc_offset(8)
EPOCH_D = np.datetime64("1970-01-01", "D")
DEFAULT_MILZV2_PATH = Path("data/archive/bhavcopy_15y.milz")

PROVENANCE_TO_CODE = {
    "EXCHANGE_OFFICIAL": 1,
    "VENDOR_ADJUSTED": 2,
    "DELAYED_VENDOR": 3,
}
CODE_TO_PROVENANCE = {v: k for k, v in PROVENANCE_TO_CODE.items()}


def _sha256_file(path: Path) -> str:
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


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


class MilzV2Engine:
    """
    Indexed binary archive (MILZ0002):
      - Integer paise OHLC + adj_close (uint32) for zero float32 rounding drift
      - Float64 adj_factor_cum & turnover; uint64 volume & delivery_qty
      - Compressed TOC appended at tail for O(1) seek per symbol without full decompress
    """

    DTYPE_RECORD = np.dtype([
        ("epoch_days", "<i4"),
        ("open_paise", "<u4"),
        ("high_paise", "<u4"),
        ("low_paise", "<u4"),
        ("close_paise", "<u4"),
        ("adj_close_paise", "<u4"),
        ("adj_factor_cum", "<f8"),
        ("volume", "<u8"),
        ("delivery_qty", "<u8"),
        ("turnover", "<f8"),
        ("trades_count", "<u4"),
        ("provenance_code", "<u1"),
    ])

    @staticmethod
    def _df_to_struct_array(df: pd.DataFrame) -> np.ndarray:
        n = len(df)
        arr = np.empty(n, dtype=MilzV2Engine.DTYPE_RECORD)
        dates = df["trading_date"].astype(str).str.slice(0, 10).to_numpy(dtype="datetime64[D]")
        arr["epoch_days"] = (dates - EPOCH_D).astype(np.int32)

        for src, dst in (
            ("open", "open_paise"),
            ("high", "high_paise"),
            ("low", "low_paise"),
            ("close", "close_paise"),
        ):
            vals = pd.to_numeric(df[src], errors="coerce").fillna(0.0).to_numpy(dtype=np.float64)
            arr[dst] = np.clip(np.rint(vals * 100.0), 0, 4_294_967_295).astype(np.uint32)

        adj_raw = df["adj_close"] if "adj_close" in df.columns else df["close"]
        adj = pd.to_numeric(adj_raw, errors="coerce").fillna(pd.to_numeric(df["close"], errors="coerce").fillna(0.0)).to_numpy(dtype=np.float64)
        arr["adj_close_paise"] = np.clip(np.rint(adj * 100.0), 0, 4_294_967_295).astype(np.uint32)

        afc = pd.to_numeric(df["adj_factor_cum"], errors="coerce").fillna(1.0) if "adj_factor_cum" in df.columns else pd.Series(1.0, index=df.index)
        arr["adj_factor_cum"] = afc.to_numpy(dtype=np.float64)

        vol = pd.to_numeric(df["volume"], errors="coerce").fillna(0).to_numpy(dtype=np.int64)
        arr["volume"] = np.maximum(vol, 0).astype(np.uint64)

        deliv = pd.to_numeric(df["delivery_qty"], errors="coerce").fillna(0).to_numpy(dtype=np.int64) if "delivery_qty" in df.columns else np.zeros(n, dtype=np.int64)
        arr["delivery_qty"] = np.maximum(deliv, 0).astype(np.uint64)

        turn = pd.to_numeric(df["turnover"], errors="coerce").fillna(0.0).to_numpy(dtype=np.float64) if "turnover" in df.columns else np.zeros(n, dtype=np.float64)
        arr["turnover"] = turn

        tc = pd.to_numeric(df["trades_count"], errors="coerce").fillna(0).to_numpy(dtype=np.int64) if "trades_count" in df.columns else np.zeros(n, dtype=np.int64)
        arr["trades_count"] = np.maximum(tc, 0).astype(np.uint32)

        prov_series = df["provenance_class"].fillna("DELAYED_VENDOR") if "provenance_class" in df.columns else pd.Series("DELAYED_VENDOR", index=df.index)
        arr["provenance_code"] = prov_series.map(PROVENANCE_TO_CODE).fillna(3).to_numpy(dtype=np.uint8)
        return arr

    @staticmethod
    def _encode_soa_delta_compact(arr: np.ndarray) -> bytes:
        """Lossless columnar + delta/XOR + byte-shuffle encoding for MILZ0003."""
        n = len(arr)
        parts: List[bytes] = []

        ed = arr["epoch_days"].astype(np.int32, copy=False)
        edd = np.empty_like(ed)
        if n:
            edd[0] = ed[0]
            if n > 1:
                edd[1:] = ed[1:] - ed[:-1]
        parts.append(_byte_shuffle(edd.astype("<i4", copy=False).tobytes(), 4))

        op = arr["open_paise"].astype(np.int64)
        cl = arr["close_paise"].astype(np.int64)
        ac = arr["adj_close_paise"].astype(np.int64)
        hi_res = arr["high_paise"].astype(np.int64) - op
        lo_res = arr["low_paise"].astype(np.int64) - op
        oc_res = cl - op

        op_gap = np.empty_like(op)
        if n:
            op_gap[0] = op[0]
            if n > 1:
                op_gap[1:] = op[1:] - cl[:-1]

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

        parts.append(_byte_shuffle(_xor_encode_u64(arr["adj_factor_cum"].view("<u8")), 8))
        parts.append(_byte_shuffle(arr["volume"].astype("<u8", copy=False).tobytes(), 8))
        parts.append(_byte_shuffle(arr["delivery_qty"].astype("<u8", copy=False).tobytes(), 8))
        parts.append(_byte_shuffle(arr["turnover"].view("<u8").tobytes(), 8))
        parts.append(_byte_shuffle(arr["trades_count"].astype("<u4", copy=False).tobytes(), 4))
        parts.append(arr["provenance_code"].astype("<u1", copy=False).tobytes())
        return b"".join(parts)

    @staticmethod
    def _decode_soa_delta_compact(raw: bytes, n: int) -> np.ndarray:
        if n < 0:
            raise IOError(f"Invalid MILZ0003 record count: {n}")
        out = np.empty(n, dtype=MilzV2Engine.DTYPE_RECORD)
        pos = 0

        def take(size: int) -> bytes:
            nonlocal pos
            if pos + size > len(raw):
                raise IOError(f"Truncated MILZ0003 chunk payload (needed {size} bytes at {pos}, len={len(raw)})")
            chunk = raw[pos : pos + size]
            pos += size
            return chunk

        edd = np.frombuffer(_byte_unshuffle(take(n * 4), 4), dtype="<i4", count=n)
        out["epoch_days"] = np.cumsum(edd, dtype=np.int64).astype("<i4")

        def take_signed() -> np.ndarray:
            w = take(1)[0]
            if w not in (4, 8):
                raise IOError(f"Invalid MILZ0003 signed width tag: {w}")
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

        if pos != len(raw):
            raise IOError(f"Corrupt MILZ0003 chunk payload: {len(raw) - pos} trailing bytes")
        return out

    @staticmethod
    def _read_header_and_toc(f) -> tuple[bytes, Dict[str, List[int]]]:
        hdr = f.read(HEADER_STRUCT.size)
        if len(hdr) != HEADER_STRUCT.size:
            raise IOError(f"Truncated MILZ archive header (got {len(hdr)} bytes)")
        magic, toc_len, toc_offset = HEADER_STRUCT.unpack(hdr)
        if magic not in SUPPORTED_MAGICS:
            raise ValueError(f"Unsupported archive magic: {magic!r}")
        if toc_offset < HEADER_STRUCT.size or toc_len <= 0:
            raise IOError(f"Invalid MILZ TOC metadata: toc_offset={toc_offset}, toc_len={toc_len}")
        f.seek(toc_offset)
        toc_comp = f.read(toc_len)
        if len(toc_comp) != toc_len:
            raise IOError(f"Truncated MILZ TOC (expected {toc_len} bytes, got {len(toc_comp)})")
        try:
            toc = json.loads(zlib.decompress(toc_comp).decode("utf-8"))
        except Exception as exc:
            raise IOError(f"Corrupt MILZ TOC payload: {exc}") from exc
        if not isinstance(toc, dict):
            raise IOError("Corrupt MILZ TOC: root is not a JSON object")
        for sym, meta in toc.items():
            if not isinstance(meta, list) or len(meta) != 5 or any(not isinstance(v, int) for v in meta):
                raise IOError(f"Corrupt MILZ TOC entry for {sym!r}")
            offset, clen, cnt, _, _ = meta
            if offset < HEADER_STRUCT.size or clen < 0 or cnt < 0:
                raise IOError(f"Invalid MILZ TOC bounds for {sym!r}: {meta}")
        return magic, toc

    @staticmethod
    def _decode_symbol_chunk(f, magic: bytes, sym: str, meta: List[int]) -> np.ndarray:
        offset, clen, cnt, expected_crc, _ = meta
        f.seek(offset)
        comp = f.read(clen)
        if len(comp) != clen:
            raise IOError(f"Truncated MILZ symbol chunk for {sym} (expected {clen}, got {len(comp)})")
        try:
            raw = zlib.decompress(comp)
        except zlib.error as exc:
            raise IOError(f"Corrupt MILZ zlib chunk for {sym}: {exc}") from exc

        if magic == MAGIC_V2:
            expected_len = cnt * MilzV2Engine.DTYPE_RECORD.itemsize
            if len(raw) != expected_len:
                raise IOError(f"Truncated MILZv2 raw chunk for {sym} (expected {expected_len}, got {len(raw)})")
            if zlib.crc32(raw) != expected_crc:
                raise IOError(f"MILZv2 CRC mismatch for {sym}")
            return np.frombuffer(raw, dtype=MilzV2Engine.DTYPE_RECORD, count=cnt)

        if magic == MAGIC_V3:
            arr = MilzV2Engine._decode_soa_delta_compact(raw, cnt)
            if zlib.crc32(arr.tobytes()) != expected_crc:
                raise IOError(f"MILZv3 CRC mismatch for {sym}")
            return arr

        raise ValueError(f"Unsupported archive magic: {magic!r}")

    @staticmethod
    def _assert_records_bit_exact(expected: np.ndarray, actual: np.ndarray, sym: str) -> None:
        if len(expected) != len(actual):
            raise IOError(f"MILZ verification row-count mismatch for {sym}: {len(expected)} != {len(actual)}")
        for name in MilzV2Engine.DTYPE_RECORD.names:
            a = expected[name]
            b = actual[name]
            if a.dtype == np.float64:
                if not np.array_equal(a.view("<u8"), b.view("<u8")):
                    raise IOError(f"MILZ verification float64 bit mismatch for {sym}.{name}")
            elif not np.array_equal(a, b):
                raise IOError(f"MILZ verification mismatch for {sym}.{name}")

    @staticmethod
    def build_archive(
        df: pd.DataFrame,
        out_path: str | Path = DEFAULT_MILZV2_PATH,
        *,
        format_version: int = 2,
    ) -> Dict[str, int]:
        if format_version == 2:
            magic = MAGIC_V2
        elif format_version == 3:
            magic = MAGIC_V3
        else:
            raise ValueError(f"Unsupported format_version={format_version!r}; expected 2 or 3")

        out_path = Path(out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = out_path.with_name(f"{out_path.name}.tmp.{os.getpid()}")

        if df.empty:
            with open(tmp_path, "wb") as f:
                toc_bytes = zlib.compress(b"{}", level=6)
                f.write(HEADER_STRUCT.pack(magic, len(toc_bytes), HEADER_STRUCT.size))
                f.write(toc_bytes)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, out_path)
            return {"symbols": 0, "rows": 0, "bytes": out_path.stat().st_size, "format_version": format_version}

        work = df.sort_values(["symbol", "trading_date"], kind="mergesort").reset_index(drop=True)
        syms = work["symbol"].astype(str).to_numpy()
        unique_syms, starts, counts = np.unique(syms, return_index=True, return_counts=True)

        toc: Dict[str, List[int]] = {}
        payload_cursor = HEADER_STRUCT.size

        try:
            with open(tmp_path, "wb") as f:
                f.write(b"\x00" * HEADER_STRUCT.size)
                for sym, start, cnt in zip(unique_syms.tolist(), starts.tolist(), counts.tolist()):
                    sub_arr = MilzV2Engine._df_to_struct_array(work.iloc[start:start + cnt])
                    crc = zlib.crc32(sub_arr.tobytes())
                    payload_raw = (
                        sub_arr.tobytes()
                        if format_version == 2
                        else MilzV2Engine._encode_soa_delta_compact(sub_arr)
                    )
                    comp = zlib.compress(payload_raw, level=6)
                    f.write(comp)
                    toc[str(sym)] = [payload_cursor, len(comp), int(cnt), crc, int(sub_arr["epoch_days"][-1])]
                    payload_cursor += len(comp)

                toc_bytes = zlib.compress(json.dumps(toc, separators=(",", ":")).encode("utf-8"), level=6)
                toc_offset = payload_cursor
                f.write(toc_bytes)
                f.seek(0)
                f.write(HEADER_STRUCT.pack(magic, len(toc_bytes), toc_offset))
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, out_path)
        except Exception:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise
        return {"symbols": len(toc), "rows": len(work), "bytes": out_path.stat().st_size, "format_version": format_version}

    @staticmethod
    def build_archive_v3(df: pd.DataFrame, out_path: str | Path) -> Dict[str, int]:
        """Explicit MILZ0003 writer using columnar/delta/XOR + zlib6 encoding."""
        return MilzV2Engine.build_archive(df, out_path=out_path, format_version=3)

    @staticmethod
    def read_archive_version(archive_path: str | Path = DEFAULT_MILZV2_PATH) -> bytes:
        p = Path(archive_path)
        with open(p, "rb") as f:
            hdr = f.read(HEADER_STRUCT.size)
            if len(hdr) != HEADER_STRUCT.size:
                raise IOError(f"Truncated MILZ archive header (got {len(hdr)} bytes)")
            magic, _, _ = HEADER_STRUCT.unpack(hdr)
            if magic not in SUPPORTED_MAGICS:
                raise ValueError(f"Unsupported archive magic: {magic!r}")
            return magic

    @staticmethod
    def read_toc(archive_path: str | Path = DEFAULT_MILZV2_PATH) -> Dict[str, List[int]]:
        p = Path(archive_path)
        if not p.exists():
            return {}
        with open(p, "rb") as f:
            _, toc = MilzV2Engine._read_header_and_toc(f)
            return toc

    @staticmethod
    def read_symbol_records(archive_path: str | Path, symbol: str) -> np.ndarray:
        """Read raw DTYPE_RECORD structured array for one symbol (supports MILZ0002 and MILZ0003)."""
        p = Path(archive_path)
        if not p.exists():
            return np.empty(0, dtype=MilzV2Engine.DTYPE_RECORD)
        with open(p, "rb") as f:
            magic, toc = MilzV2Engine._read_header_and_toc(f)
            meta = toc.get(symbol)
            if not meta:
                return np.empty(0, dtype=MilzV2Engine.DTYPE_RECORD)
            return MilzV2Engine._decode_symbol_chunk(f, magic, symbol, meta)

    @staticmethod
    def read_symbols(
        archive_path: str | Path = DEFAULT_MILZV2_PATH,
        symbols: Optional[Iterable[str]] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
    ) -> pd.DataFrame:
        p = Path(archive_path)
        if not p.exists():
            return pd.DataFrame()
        start_ep = int((np.datetime64(start_date[:10], "D") - EPOCH_D).astype(np.int32)) if start_date else None
        end_ep = int((np.datetime64(end_date[:10], "D") - EPOCH_D).astype(np.int32)) if end_date else None
        frames: List[pd.DataFrame] = []

        with open(p, "rb") as f:
            magic, toc = MilzV2Engine._read_header_and_toc(f)
            targets = list(symbols) if symbols is not None else list(toc.keys())

            for sym in targets:
                meta = toc.get(sym)
                if not meta:
                    continue
                _, _, _, _, max_ep = meta
                if start_ep is not None and max_ep < start_ep:
                    continue
                arr = MilzV2Engine._decode_symbol_chunk(f, magic, sym, meta)
                if start_ep is not None:
                    arr = arr[arr["epoch_days"] >= start_ep]
                if end_ep is not None:
                    arr = arr[arr["epoch_days"] <= end_ep]
                if len(arr) == 0:
                    continue
                dates_str = np.datetime_as_string(EPOCH_D + arr["epoch_days"].astype("timedelta64[D]"), unit="D")
                frames.append(pd.DataFrame({
                    "symbol": sym,
                    "trading_date": dates_str,
                    "open": arr["open_paise"] / 100.0,
                    "high": arr["high_paise"] / 100.0,
                    "low": arr["low_paise"] / 100.0,
                    "close": arr["close_paise"] / 100.0,
                    "adj_close": arr["adj_close_paise"] / 100.0,
                    "adj_factor_cum": arr["adj_factor_cum"],
                    "volume": arr["volume"].astype(np.int64),
                    "delivery_qty": arr["delivery_qty"].astype(np.int64),
                    "turnover": arr["turnover"],
                    "trades_count": arr["trades_count"].astype(np.int64),
                    "provenance_class": [CODE_TO_PROVENANCE.get(int(c), "DELAYED_VENDOR") for c in arr["provenance_code"]],
                }))
        return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()

    @staticmethod
    def cleanup_stale_temp_files(archive_path: str | Path, *, force: bool = False) -> List[str]:
        """Remove stale <archive>.tmp.<pid> staging files left by interrupted builds/migrations."""
        p = Path(archive_path)
        removed: List[str] = []
        if not p.parent.exists():
            return removed
        prefix = f"{p.name}.tmp"
        for cand in sorted(p.parent.glob(f"{prefix}*")):
            if cand.name == prefix:
                if force:
                    cand.unlink(missing_ok=True)
                    removed.append(str(cand))
                continue
            suffix = cand.name[len(prefix):]
            if suffix.startswith("."):
                try:
                    pid = int(suffix[1:])
                except ValueError:
                    pid = -1
                if force or not _pid_is_alive(pid):
                    cand.unlink(missing_ok=True)
                    removed.append(str(cand))
        return removed

    @staticmethod
    def migrate_v2_to_v3(
        src_path: str | Path,
        dst_path: Optional[str | Path] = None,
        *,
        backup_path: Optional[str | Path] = None,
        keep_backup: bool = True,
        inject_verification_failure: bool = False,
    ) -> Dict[str, Any]:
        """
        Safely convert an existing MILZ0002 (or MILZ0003) archive to MILZ0003 zlib6:
        - Cleans up dead-PID stale temp files
        - Stages to <dst>.tmp.<pid> with fsync
        - Verifies bit-exact DTYPE_RECORD equality for every symbol before swapping
        - Preserves original archive if verification fails
        - Creates .v2.bak before atomic os.replace and rolls back if post-swap smoke read fails
        """
        src = Path(src_path)
        dst = Path(dst_path) if dst_path is not None else src
        if not src.exists():
            raise FileNotFoundError(f"Source archive not found: {src}")

        MilzV2Engine.cleanup_stale_temp_files(dst)
        source_sha256 = _sha256_file(src)
        source_bytes = src.stat().st_size

        dst.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = dst.with_name(f"{dst.name}.tmp.{os.getpid()}")
        total_rows = 0

        try:
            with open(src, "rb") as src_f:
                src_magic, src_toc = MilzV2Engine._read_header_and_toc(src_f)
                v3_toc: Dict[str, List[int]] = {}
                cursor = HEADER_STRUCT.size

                with open(tmp_path, "wb") as out_f:
                    out_f.write(b"\x00" * HEADER_STRUCT.size)
                    for sym, meta in src_toc.items():
                        arr = MilzV2Engine._decode_symbol_chunk(src_f, src_magic, sym, meta)
                        crc = zlib.crc32(arr.tobytes())
                        encoded = MilzV2Engine._encode_soa_delta_compact(arr)
                        comp = zlib.compress(encoded, level=6)
                        out_f.write(comp)
                        max_ep = int(arr["epoch_days"][-1]) if len(arr) else int(meta[4])
                        v3_toc[sym] = [cursor, len(comp), len(arr), crc, max_ep]
                        cursor += len(comp)
                        total_rows += len(arr)

                    toc_bytes = zlib.compress(json.dumps(v3_toc, separators=(",", ":")).encode("utf-8"), level=6)
                    out_f.write(toc_bytes)
                    out_f.seek(0)
                    out_f.write(HEADER_STRUCT.pack(MAGIC_V3, len(toc_bytes), cursor))
                    out_f.flush()
                    os.fsync(out_f.fileno())

                # Pre-swap bit-exact verification against source
                if inject_verification_failure:
                    raise IOError("Injected MILZ0003 verification failure")

                with open(tmp_path, "rb") as ver_f:
                    ver_magic, ver_toc = MilzV2Engine._read_header_and_toc(ver_f)
                    if ver_magic != MAGIC_V3:
                        raise IOError(f"Expected MILZ0003 magic in staged file, got {ver_magic!r}")
                    if set(ver_toc.keys()) != set(src_toc.keys()):
                        raise IOError("MILZ0003 verification symbol-set mismatch")
                    for sym in src_toc:
                        expected_arr = MilzV2Engine._decode_symbol_chunk(src_f, src_magic, sym, src_toc[sym])
                        actual_arr = MilzV2Engine._decode_symbol_chunk(ver_f, ver_magic, sym, ver_toc[sym])
                        MilzV2Engine._assert_records_bit_exact(expected_arr, actual_arr, sym)

            bak_path: Optional[Path] = None
            if dst.exists():
                bak_path = Path(backup_path) if backup_path is not None else dst.with_name(f"{dst.name}.v2.bak")
                shutil.copy2(dst, bak_path)

            os.replace(tmp_path, dst)

            # Post-swap smoke verification with rollback on failure
            try:
                ver_toc_after = MilzV2Engine.read_toc(dst)
                if len(ver_toc_after) != len(src_toc):
                    raise IOError("Post-swap TOC count mismatch")
                if ver_toc_after:
                    sample_sym = next(iter(ver_toc_after))
                    _ = MilzV2Engine.read_symbol_records(dst, sample_sym)
            except Exception:
                if bak_path is not None and bak_path.exists():
                    os.replace(bak_path, dst)
                raise

            if bak_path is not None and not keep_backup:
                bak_path.unlink(missing_ok=True)
                bak_path = None

            return {
                "status": "MIGRATED_TO_MILZ0003",
                "source_path": str(src),
                "output_path": str(dst),
                "source_magic": src_magic.decode("ascii"),
                "output_magic": MAGIC_V3.decode("ascii"),
                "source_sha256": source_sha256,
                "output_sha256": _sha256_file(dst),
                "symbols": len(src_toc),
                "rows": total_rows,
                "source_bytes": source_bytes,
                "output_bytes": dst.stat().st_size,
                "backup_path": str(bak_path) if bak_path is not None else None,
            }
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise


class HistoryLoader:
    """
    Unified 15Y OHLCV history reader combining cold MILZv2 (< hot_cutoff)
    and hot SQLite (>= hot_cutoff), deduplicating cleanly with SQLite winning.
    """

    @staticmethod
    def load_ohlcv(
        conn: sqlite3.Connection,
        symbols: Optional[List[str]] = None,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        archive_path: str | Path = DEFAULT_MILZV2_PATH,
    ) -> pd.DataFrame:
        sql = """
            SELECT symbol, trading_date, open, high, low, close,
                   COALESCE(adj_close, close) AS adj_close,
                   COALESCE(adj_factor_cum, 1.0) AS adj_factor_cum,
                   volume, COALESCE(delivery_qty, 0) AS delivery_qty,
                   COALESCE(turnover, 0.0) AS turnover,
                   COALESCE(trades_count, 0) AS trades_count,
                   provenance_class
            FROM ohlcv_daily
            WHERE series = 'EQ' AND COALESCE(is_synthetic, 0) = 0
        """
        params: List[object] = []
        if symbols:
            placeholders = ",".join(["?"] * len(symbols))
            sql += f" AND symbol IN ({placeholders})"
            params.extend(symbols)
        if start_date:
            sql += " AND trading_date >= ?"
            params.append(start_date)
        if end_date:
            sql += " AND trading_date <= ?"
            params.append(end_date)

        hot_df = pd.read_sql_query(sql, conn, params=params)
        cold_df = MilzV2Engine.read_symbols(archive_path, symbols=symbols, start_date=start_date, end_date=end_date)

        if cold_df.empty:
            return hot_df.sort_values(["symbol", "trading_date"]).reset_index(drop=True)
        if hot_df.empty:
            return cold_df.sort_values(["symbol", "trading_date"]).reset_index(drop=True)

        merged = pd.concat([cold_df, hot_df], ignore_index=True)
        merged = merged.drop_duplicates(subset=["symbol", "trading_date"], keep="last")
        return merged.sort_values(["symbol", "trading_date"]).reset_index(drop=True)
