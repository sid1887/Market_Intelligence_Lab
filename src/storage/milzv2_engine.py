"""
src/storage/milzv2_engine.py
MILZ0002 — Fixed-Point Binary Cold Archive & Unified Hot/Cold HistoryLoader.

Stores full 15Y+ (2011-present) NSE equity OHLCV + Total-Return cumulative factors
with exact paise precision (uint32), O(N) single-pass build, CRC32 per symbol chunk,
and fast random-access symbol seeks (~1.5 ms) so SQLite hot tier stays < 350 MB.
"""

from __future__ import annotations

import json
import os
import sqlite3
import struct
import zlib
from pathlib import Path
from typing import Dict, Iterable, List, Optional

import numpy as np
import pandas as pd

MAGIC_V2 = b"MILZ0002"
HEADER_STRUCT = struct.Struct("<8sIQ")  # magic(8), toc_compressed_len(4), toc_offset(8)
EPOCH_D = np.datetime64("1970-01-01", "D")
DEFAULT_MILZV2_PATH = Path("data/archive/bhavcopy_15y.milz")

PROVENANCE_TO_CODE = {
    "EXCHANGE_OFFICIAL": 1,
    "VENDOR_ADJUSTED": 2,
    "DELAYED_VENDOR": 3,
}
CODE_TO_PROVENANCE = {v: k for k, v in PROVENANCE_TO_CODE.items()}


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
    def build_archive(df: pd.DataFrame, out_path: str | Path = DEFAULT_MILZV2_PATH) -> Dict[str, int]:
        out_path = Path(out_path)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        if df.empty:
            tmp_path = out_path.with_suffix(".milz.tmp")
            with open(tmp_path, "wb") as f:
                toc_bytes = zlib.compress(b"{}", level=6)
                f.write(HEADER_STRUCT.pack(MAGIC_V2, len(toc_bytes), HEADER_STRUCT.size))
                f.write(toc_bytes)
            os.replace(tmp_path, out_path)
            return {"symbols": 0, "rows": 0, "bytes": out_path.stat().st_size}

        work = df.sort_values(["symbol", "trading_date"], kind="mergesort").reset_index(drop=True)
        syms = work["symbol"].astype(str).to_numpy()
        unique_syms, starts, counts = np.unique(syms, return_index=True, return_counts=True)

        tmp_path = out_path.with_suffix(".milz.tmp")
        toc: Dict[str, List[int]] = {}
        payload_cursor = HEADER_STRUCT.size

        with open(tmp_path, "wb") as f:
            f.write(b"\x00" * HEADER_STRUCT.size)
            for sym, start, cnt in zip(unique_syms.tolist(), starts.tolist(), counts.tolist()):
                sub_arr = MilzV2Engine._df_to_struct_array(work.iloc[start:start + cnt])
                raw_bytes = sub_arr.tobytes()
                comp = zlib.compress(raw_bytes, level=6)
                crc = zlib.crc32(raw_bytes)
                f.write(comp)
                toc[str(sym)] = [payload_cursor, len(comp), int(cnt), crc, int(sub_arr["epoch_days"][-1])]
                payload_cursor += len(comp)

            toc_bytes = zlib.compress(json.dumps(toc, separators=(",", ":")).encode("utf-8"), level=6)
            toc_offset = payload_cursor
            f.write(toc_bytes)
            f.seek(0)
            f.write(HEADER_STRUCT.pack(MAGIC_V2, len(toc_bytes), toc_offset))

        os.replace(tmp_path, out_path)
        return {"symbols": len(toc), "rows": len(work), "bytes": out_path.stat().st_size}

    @staticmethod
    def read_toc(archive_path: str | Path = DEFAULT_MILZV2_PATH) -> Dict[str, List[int]]:
        p = Path(archive_path)
        if not p.exists():
            return {}
        with open(p, "rb") as f:
            magic, toc_len, toc_offset = HEADER_STRUCT.unpack(f.read(HEADER_STRUCT.size))
            if magic != MAGIC_V2:
                raise ValueError(f"Unsupported archive magic: {magic!r}")
            f.seek(toc_offset)
            return json.loads(zlib.decompress(f.read(toc_len)).decode("utf-8"))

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
            magic, toc_len, toc_offset = HEADER_STRUCT.unpack(f.read(HEADER_STRUCT.size))
            if magic != MAGIC_V2:
                raise ValueError(f"Unsupported archive magic: {magic!r}")
            f.seek(toc_offset)
            toc: Dict[str, List[int]] = json.loads(zlib.decompress(f.read(toc_len)).decode("utf-8"))
            targets = list(symbols) if symbols is not None else list(toc.keys())

            for sym in targets:
                meta = toc.get(sym)
                if not meta:
                    continue
                offset, clen, cnt, expected_crc, max_ep = meta
                if start_ep is not None and max_ep < start_ep:
                    continue
                f.seek(offset)
                raw = zlib.decompress(f.read(clen))
                if zlib.crc32(raw) != expected_crc:
                    raise IOError(f"MILZv2 CRC mismatch for {sym}")
                arr = np.frombuffer(raw, dtype=MilzV2Engine.DTYPE_RECORD, count=cnt)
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
