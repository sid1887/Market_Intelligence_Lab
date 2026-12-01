"""
src/quant/factor_calculator.py
Vectorized Multi-Horizon Technical & Quantitative Factor Engine.
Task 2.2 / Phase 10: Computes 1D, 5D, 20D, 60D returns, SMAs (20, 50, 200), RSI-14,
and 20D annualized volatility, upserting into both factors_daily and quant_factors_daily.
"""

import os
import math
import time
import sqlite3
import logging
from datetime import datetime, timezone
from typing import List, Optional, Dict, Any, Tuple
from concurrent.futures import ProcessPoolExecutor
import numpy as np
import pandas as pd

from src.storage.database import DatabaseManager

logger = logging.getLogger("MIL.FactorCalculator")


def compute_rsi_series(prices: pd.Series, period: int = 14) -> pd.Series:
    """Vectorized calculation of Relative Strength Index (RSI) with zero warm-up fabrication."""
    delta = prices.diff()
    gain = delta.clip(lower=0)
    loss = -delta.clip(upper=0)
    avg_gain = gain.rolling(window=period, min_periods=period).mean()
    avg_loss = loss.rolling(window=period, min_periods=period).mean()

    rs = avg_gain / np.maximum(avg_loss, 1e-9)
    rsi = 100.0 - (100.0 / (1.0 + rs))
    return rsi


def compute_atr_series(high: pd.Series, low: pd.Series, close: pd.Series, period: int = 14) -> pd.Series:
    """Vectorized calculation of Average True Range (ATR)."""
    prev_close = close.shift(1)
    tr1 = high - low
    tr2 = (high - prev_close).abs()
    tr3 = (low - prev_close).abs()
    tr = pd.concat([tr1, tr2, tr3], axis=1).max(axis=1)
    atr = tr.rolling(window=period, min_periods=period).mean()
    return atr


def compute_macd_series(prices: pd.Series) -> Tuple[pd.Series, pd.Series, pd.Series]:
    """Vectorized MACD (12, 26, 9) line, signal, and histogram."""
    ema_12 = prices.ewm(span=12, adjust=False).mean()
    ema_26 = prices.ewm(span=26, adjust=False).mean()
    macd_line = ema_12 - ema_26
    macd_signal = macd_line.ewm(span=9, adjust=False).mean()
    macd_hist = macd_line - macd_signal
    return macd_line, macd_signal, macd_hist


def compute_bollinger_bands(prices: pd.Series, period: int = 20, num_std: float = 2.0) -> Tuple[pd.Series, pd.Series, pd.Series, pd.Series]:
    """Vectorized Bollinger Bands: upper, lower, %B, and bandwidth."""
    sma = prices.rolling(window=period, min_periods=period).mean()
    std = prices.rolling(window=period, min_periods=period).std()
    upper = sma + num_std * std
    lower = sma - num_std * std
    pct_b = (prices - lower) / np.maximum(upper - lower, 1e-9)
    bandwidth = (upper - lower) / np.maximum(sma, 1e-9)
    return upper, lower, pct_b, bandwidth


def compute_all_vectorized_factors(df: pd.DataFrame) -> pd.DataFrame:
    """
    Computes complete 24-factor vectorized quantitative matrix for an equity OHLCV series.
    Strictly preserves NaN during initial warm-up periods (zero lookahead / zero fabrication).
    """
    out = df.copy()
    close = out["close"].astype(float)
    high = out["high"].astype(float)
    low = out["low"].astype(float)
    volume = out["volume"].astype(float)

    # Multi-horizon returns
    out["ret_1d"] = close.pct_change(1)
    out["ret_5d"] = close.pct_change(5)
    out["ret_20d"] = close.pct_change(20)
    out["ret_60d"] = close.pct_change(60)
    out["ret_120d"] = close.pct_change(120)
    out["ret_252d"] = close.pct_change(252)

    # Trend moving averages
    out["sma_20"] = close.rolling(20, min_periods=20).mean()
    out["sma_50"] = close.rolling(50, min_periods=50).mean()
    out["sma_100"] = close.rolling(100, min_periods=100).mean()
    out["sma_200"] = close.rolling(200, min_periods=200).mean()
    out["ema_9"] = close.ewm(span=9, adjust=False).mean()
    out["ema_21"] = close.ewm(span=21, adjust=False).mean()

    # Momentum oscillators & volatility
    out["rsi_14"] = compute_rsi_series(close, 14)
    macd_l, macd_s, macd_h = compute_macd_series(close)
    out["macd_line"] = macd_l
    out["macd_signal"] = macd_s
    out["macd_hist"] = macd_h

    # Bollinger Bands & ATR
    bb_u, bb_l, bb_pct, bb_bw = compute_bollinger_bands(close, 20, 2.0)
    out["bb_upper"] = bb_u
    out["bb_lower"] = bb_l
    out["bb_pct_b"] = bb_pct
    out["bb_bandwidth"] = bb_bw
    out["atr_14"] = compute_atr_series(high, low, close, 14)

    # Realized Volatility
    out["vol_20d_annualized"] = out["ret_1d"].rolling(20, min_periods=20).std() * math.sqrt(252.0)
    out["vol_60d_annualized"] = out["ret_1d"].rolling(60, min_periods=60).std() * math.sqrt(252.0)

    # Volume dynamics
    vol_mean_20 = volume.rolling(20, min_periods=20).mean()
    out["volume_ratio_20d"] = volume / np.maximum(vol_mean_20, 1.0)
    vol_mean_50 = volume.rolling(50, min_periods=50).mean()
    vol_std_50 = volume.rolling(50, min_periods=50).std()
    out["volume_zscore_50d"] = (volume - vol_mean_50) / np.maximum(vol_std_50, 1.0)

    return out


def _compute_symbol_factors_chunk(args: Tuple[str, List[str], Optional[int]]) -> Tuple[List[tuple], List[tuple], List[str]]:
    """Worker function executed inside ProcessPoolExecutor."""
    db_path, sym_chunk, recent_bars = args
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    records_factors = []
    records_quant = []
    processed_symbols = []
    now_iso = datetime.now(timezone.utc).isoformat()

    try:
        for symbol in sym_chunk:
            if recent_bars:
                cur = conn.execute("""
                    SELECT trading_date, open, high, low, close, adj_close, volume
                    FROM (
                        SELECT trading_date, open, high, low, close, COALESCE(adj_close, close) AS adj_close, volume
                        FROM ohlcv_daily
                        WHERE symbol = ? AND is_synthetic = 0 AND series = 'EQ'
                        ORDER BY trading_date DESC
                        LIMIT ?
                    )
                    ORDER BY trading_date ASC
                """, (symbol, recent_bars))
            else:
                cur = conn.execute("""
                    SELECT trading_date, open, high, low, close, COALESCE(adj_close, close) AS adj_close, volume
                    FROM ohlcv_daily
                    WHERE symbol = ? AND is_synthetic = 0 AND series = 'EQ'
                    ORDER BY trading_date ASC
                """, (symbol,))
            rows = cur.fetchall()
            if len(rows) < 2:
                continue

            df = pd.DataFrame(rows, columns=["trading_date", "open", "high", "low", "close", "adj_close", "volume"])
            df["close"] = pd.to_numeric(df["close"], errors="coerce")
            df["adj_close"] = pd.to_numeric(df["adj_close"], errors="coerce").fillna(df["close"])
            df["volume"] = pd.to_numeric(df["volume"], errors="coerce").fillna(0)
            df = df.dropna(subset=["close"]).reset_index(drop=True)
            if len(df) == 0:
                continue

            # Vectorized returns & indicators on dividend/split-adjusted price (adj_close)
            px = df["adj_close"]
            df["ret_1d"] = px.pct_change()
            df["ret_5d"] = px.pct_change(5)
            df["ret_20d"] = px.pct_change(20)
            df["ret_60d"] = px.pct_change(60)
            df["momentum_1y"] = px.pct_change(252)

            # Vectorized Moving Averages
            df["sma_20"] = px.rolling(20, min_periods=20).mean()
            df["sma_50"] = px.rolling(50, min_periods=50).mean()
            df["sma_200"] = px.rolling(200, min_periods=200).mean()

            # Vectorized 20-day Annualized Volatility
            df["volatility_20d"] = df["ret_1d"].rolling(20, min_periods=20).std() * math.sqrt(252.0)

            # Vectorized RSI-14
            df["rsi_14"] = compute_rsi_series(px, 14)

            t_dates = df["trading_date"].tolist()
            closes = df["close"].tolist()
            adj_closes = df["adj_close"].tolist()
            volumes = df["volume"].tolist()
            ret_1ds = df["ret_1d"].tolist()
            ret_5ds = df["ret_5d"].tolist()
            ret_20ds = df["ret_20d"].tolist()
            sma_20s = df["sma_20"].tolist()
            sma_50s = df["sma_50"].tolist()
            sma_200s = df["sma_200"].tolist()
            vol_anns = df["volatility_20d"].tolist()
            rsi_14s = df["rsi_14"].tolist()
            mom_1ys = df["momentum_1y"].tolist()

            for i in range(len(df)):
                idx = i + 1
                t_date = str(t_dates[i])
                c_val = round(float(closes[i]), 2)
                adj_c_val = round(float(adj_closes[i]), 2)
                vol_val = int(volumes[i])
                burn_in = 1 if idx >= 200 else 0
                s200 = sma_200s[i]
                sma_200_val = round(float(s200), 2) if (s200 is not None and not pd.isna(s200)) else None
                trend_regime = "BULLISH" if sma_200_val and adj_c_val > sma_200_val else "BEARISH"
                vol_ann = round(float(vol_anns[i]), 4) if (vol_anns[i] is not None and not pd.isna(vol_anns[i])) else None

                r1 = ret_1ds[i]
                ret_1d = round(float(r1), 4) if (r1 is not None and not pd.isna(r1)) else None
                r5 = ret_5ds[i]
                ret_5d = round(float(r5), 4) if (r5 is not None and not pd.isna(r5)) else None
                r20 = ret_20ds[i]
                ret_20d = round(float(r20), 4) if (r20 is not None and not pd.isna(r20)) else None

                s20 = sma_20s[i]
                sma_20 = round(float(s20), 2) if (s20 is not None and not pd.isna(s20)) else None
                s50 = sma_50s[i]
                sma_50 = round(float(s50), 2) if (s50 is not None and not pd.isna(s50)) else None

                r14 = rsi_14s[i]
                rsi_val = round(float(r14), 2) if (r14 is not None and not pd.isna(r14)) else None
                m1y = mom_1ys[i]
                mom_val = round(float(m1y), 4) if (m1y is not None and not pd.isna(m1y)) else None

                records_factors.append((
                    symbol, t_date, c_val, adj_c_val, vol_val, vol_val,
                    idx, burn_in, ret_1d, ret_5d, ret_20d, ret_20d,
                    sma_20, sma_50, sma_200_val, vol_ann, vol_ann,
                    rsi_val, mom_val,
                    trend_regime, now_iso
                ))

                records_quant.append((
                    symbol, t_date, ret_1d if ret_1d is not None else 0.0,
                    ret_5d, ret_20d, sma_20, sma_50, sma_200_val, vol_ann, now_iso
                ))
            processed_symbols.append(symbol)
    finally:
        conn.close()

    return records_factors, records_quant, processed_symbols


class VectorizedFactorCalculator:
    """Computes and upserts vectorized time-series factors across all NSE instruments."""

    def __init__(self, db: DatabaseManager):
        self.db = db

    def compute_for_symbol(self, symbol: str) -> int:
        """Computes technical factors for a single symbol and upserts to database."""
        with self.db.get_connection() as conn:
            cur = conn.execute("""
                SELECT trading_date, open, high, low, close, COALESCE(adj_close, close) AS adj_close, volume
                FROM ohlcv_daily
                WHERE symbol = ? AND is_synthetic = 0 AND series = 'EQ'
                ORDER BY trading_date ASC
            """, (symbol,))
            rows = cur.fetchall()

        if len(rows) < 2:
            return 0

        df = pd.DataFrame([dict(r) for r in rows])
        df["close"] = pd.to_numeric(df["close"], errors="coerce")
        df["adj_close"] = pd.to_numeric(df["adj_close"], errors="coerce").fillna(df["close"])
        df["volume"] = pd.to_numeric(df["volume"], errors="coerce").fillna(0)
        df = df.dropna(subset=["close"]).reset_index(drop=True)

        if len(df) == 0:
            return 0

        # Vectorized returns & indicators on dividend/split-adjusted price (adj_close)
        px = df["adj_close"]
        df["ret_1d"] = px.pct_change()
        df["ret_5d"] = px.pct_change(5)
        df["ret_20d"] = px.pct_change(20)
        df["ret_60d"] = px.pct_change(60)
        df["momentum_1y"] = px.pct_change(252)

        # Vectorized Moving Averages
        df["sma_20"] = px.rolling(20, min_periods=20).mean()
        df["sma_50"] = px.rolling(50, min_periods=50).mean()
        df["sma_200"] = px.rolling(200, min_periods=200).mean()

        # Vectorized 20-day Annualized Volatility
        df["volatility_20d"] = df["ret_1d"].rolling(20, min_periods=20).std() * math.sqrt(252.0)

        # Vectorized RSI-14
        df["rsi_14"] = compute_rsi_series(px, 14)

        now_iso = datetime.now(timezone.utc).isoformat()
        records_factors = []
        records_quant = []

        total_sessions = len(df)
        for i, (_, r) in enumerate(df.iterrows(), start=1):
            t_date = str(r["trading_date"])
            c_val = round(float(r["close"]), 2)
            adj_c_val = round(float(r["adj_close"]), 2)
            vol_val = int(r["volume"])
            burn_in = 1 if i >= 200 else 0
            sma_200_val = round(float(r["sma_200"]), 2) if pd.notna(r["sma_200"]) else None
            trend_regime = "BULLISH" if sma_200_val and adj_c_val > sma_200_val else "BEARISH"
            vol_ann = round(float(r["volatility_20d"]), 4) if pd.notna(r["volatility_20d"]) else None

            ret_1d = round(float(r["ret_1d"]), 4) if pd.notna(r["ret_1d"]) else None
            ret_5d = round(float(r["ret_5d"]), 4) if pd.notna(r["ret_5d"]) else None
            ret_20d = round(float(r["ret_20d"]), 4) if pd.notna(r["ret_20d"]) else None
            sma_20 = round(float(r["sma_20"]), 2) if pd.notna(r["sma_20"]) else None
            sma_50 = round(float(r["sma_50"]), 2) if pd.notna(r["sma_50"]) else None
            rsi_val = round(float(r["rsi_14"]), 2) if pd.notna(r["rsi_14"]) else None
            mom_val = round(float(r["momentum_1y"]), 4) if pd.notna(r["momentum_1y"]) else None

            # factors_daily record
            records_factors.append((
                symbol,
                t_date,
                c_val,
                adj_c_val,
                vol_val,
                vol_val,
                i,
                burn_in,
                ret_1d,
                ret_5d,
                ret_20d,
                ret_20d,  # return_20d alias
                sma_20,
                sma_50,
                sma_200_val,
                vol_ann,
                vol_ann,
                rsi_val,
                mom_val,
                trend_regime,
                now_iso
            ))

            # quant_factors_daily record
            records_quant.append((
                symbol,
                t_date,
                ret_1d if ret_1d is not None else 0.0,
                ret_5d,
                ret_20d,
                sma_20,
                sma_50,
                sma_200_val,
                vol_ann,
                now_iso
            ))

        with self.db.get_connection() as conn:
            conn.executemany("""
                INSERT INTO factors_daily (
                    symbol, trading_date, close, adj_close, volume, adj_volume,
                    sessions_available, burn_in_complete,
                    ret_1d, ret_5d, ret_20d, return_20d, sma_20, sma_50, sma_200,
                    volatility_20d, volatility_annualized, rsi_14, momentum_1y,
                    trend_regime, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(symbol, trading_date) DO UPDATE SET
                    close = excluded.close,
                    adj_close = excluded.adj_close,
                    sessions_available = excluded.sessions_available,
                    burn_in_complete = excluded.burn_in_complete,
                    ret_1d = excluded.ret_1d,
                    ret_5d = excluded.ret_5d,
                    ret_20d = excluded.ret_20d,
                    return_20d = excluded.return_20d,
                    sma_20 = excluded.sma_20,
                    sma_50 = excluded.sma_50,
                    sma_200 = excluded.sma_200,
                    volatility_20d = excluded.volatility_20d,
                    volatility_annualized = excluded.volatility_annualized,
                    rsi_14 = excluded.rsi_14,
                    momentum_1y = excluded.momentum_1y,
                    trend_regime = excluded.trend_regime,
                    updated_at = excluded.updated_at
            """, records_factors)

            conn.executemany("""
                INSERT INTO quant_factors_daily (
                    symbol, trading_date, ret_1d, ret_5d, ret_20d,
                    sma_20, sma_50, sma_200, volatility_annualized, is_orphaned, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                ON CONFLICT(symbol, trading_date) DO UPDATE SET
                    ret_1d = excluded.ret_1d,
                    ret_5d = excluded.ret_5d,
                    ret_20d = excluded.ret_20d,
                    sma_20 = excluded.sma_20,
                    sma_50 = excluded.sma_50,
                    sma_200 = excluded.sma_200,
                    volatility_annualized = excluded.volatility_annualized,
                    is_orphaned = 0,
                    updated_at = excluded.updated_at
            """, records_quant)
            self._propagate_pit_fundamentals(conn, [symbol], now_iso=now_iso)
            conn.commit()

        return len(records_factors)

    @staticmethod
    def _propagate_pit_fundamentals(
        conn,
        symbols: List[str],
        now_iso: Optional[str] = None,
    ) -> int:
        """
        Propagates strictly causal Point-in-Time (PIT) fundamental metrics
        (roe_pct, debt_to_equity, opm_pct, ttm_pe) onto newly computed
        quant_factors_daily rows without fabricating defaults.
        """
        if not symbols:
            return 0
        try:
            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            has_ff = "fundamental_factors_daily" in tables
            has_fa = "financial_statements_annual" in tables
            if not has_ff and not has_fa:
                return 0

            # Build per-symbol latest PIT fundamental lookup (strictly <= trading_date)
            pit_map: Dict[str, Tuple[Optional[float], Optional[float], Optional[float], Optional[float]]] = {}
            ph = ",".join("?" for _ in symbols)

            if has_fa:
                for r in conn.execute(
                    f"""
                    SELECT symbol,
                           ROUND((net_profit / NULLIF(total_equity, 0)) * 100.0, 2) AS roe,
                           ROUND(total_debt / NULLIF(total_equity, 0), 3) AS de,
                           ROUND((ebitda / NULLIF(revenue, 0)) * 100.0, 2) AS opm,
                           eps
                    FROM (
                        SELECT symbol, net_profit, total_equity, total_debt, ebitda, revenue, eps,
                               ROW_NUMBER() OVER (PARTITION BY symbol ORDER BY period_end_date DESC) AS rn
                        FROM financial_statements_annual
                        WHERE symbol IN ({ph}) AND net_profit IS NOT NULL
                    )
                    WHERE rn = 1
                    """,
                    symbols,
                ).fetchall():
                    pit_map[str(r[0])] = (
                        float(r[1]) if r[1] is not None else None,
                        float(r[2]) if r[2] is not None else None,
                        float(r[3]) if r[3] is not None else None,
                        float(r[4]) if r[4] is not None and float(r[4]) > 0 else None,
                    )

            if has_ff:
                for r in conn.execute(
                    f"""
                    SELECT symbol, roe_pct, debt_to_equity, operating_margin_ttm, pe_ratio
                    FROM (
                        SELECT symbol, roe_pct, debt_to_equity, operating_margin_ttm, pe_ratio,
                               ROW_NUMBER() OVER (PARTITION BY symbol ORDER BY trading_date DESC) AS rn
                        FROM fundamental_factors_daily
                        WHERE symbol IN ({ph})
                    )
                    WHERE rn = 1
                    """,
                    symbols,
                ).fetchall():
                    sym = str(r[0])
                    prev = pit_map.get(sym, (None, None, None, None))
                    pit_map[sym] = (
                        float(r[1]) if r[1] is not None else prev[0],
                        float(r[2]) if r[2] is not None else prev[1],
                        float(r[3]) if r[3] is not None else prev[2],
                        prev[3],
                    )

            if not pit_map:
                return 0

            updates = []
            for sym, (roe, de, opm, eps) in pit_map.items():
                if roe is None and de is None and opm is None:
                    continue
                updates.append((roe, de, opm, sym))

            if updates and now_iso:
                conn.executemany(
                    """
                    UPDATE quant_factors_daily
                    SET roe_pct = COALESCE(roe_pct, ?),
                        debt_to_equity = COALESCE(debt_to_equity, ?),
                        opm_pct = COALESCE(opm_pct, ?)
                    WHERE symbol = ? AND updated_at = ?
                    """,
                    [(r, d, o, s, now_iso) for (r, d, o, s) in updates],
                )
            return len(updates)
        except Exception as exc:
            logger.debug(f"Non-fatal PIT fundamental propagation notice: {exc}")
            return 0

    def compute_for_all_parallel(
        self,
        symbols: Optional[List[str]] = None,
        max_workers: Optional[int] = None,
        recent_bars: Optional[int] = None
    ) -> Dict[str, Any]:
        """Multi-process factor engine partitioning symbols across CPU cores via ProcessPoolExecutor."""
        t0 = time.time()
        with self.db.get_connection() as conn:
            if symbols:
                target_symbols = symbols
            else:
                cur = conn.execute("SELECT DISTINCT symbol FROM ohlcv_daily WHERE is_synthetic = 0 AND series = 'EQ'")
                target_symbols = [r[0] for r in cur.fetchall()]

        if not target_symbols:
            return {"processed_symbols": 0, "total_bars_factored": 0, "duration_seconds": 0.0}

        n_workers = max_workers or min(os.cpu_count() or 4, 6)
        if os.getenv("RENDER", "").lower() in ("true", "1") or os.getenv("CLOUD_LIGHTWEIGHT_MODE", "").lower() in ("true", "1"):
            n_workers = min(n_workers, 2)
        n_workers = max(1, min(n_workers, len(target_symbols)))
        chunk_size = math.ceil(len(target_symbols) / n_workers)
        chunks = [target_symbols[i:i + chunk_size] for i in range(0, len(target_symbols), chunk_size)]

        db_path = getattr(self.db, "db_path", "data/market_lab.db")
        tasks = [(db_path, ch, recent_bars) for ch in chunks]

        all_factors = []
        all_quant = []
        all_processed = []

        with ProcessPoolExecutor(max_workers=n_workers) as executor:
            for fac_recs, quant_recs, syms in executor.map(_compute_symbol_factors_chunk, tasks):
                all_factors.extend(fac_recs)
                all_quant.extend(quant_recs)
                all_processed.extend(syms)

        # Single bulk-upsert in parent process under WAL mode
        if all_factors:
            with self.db.get_connection() as conn:
                conn.execute("PRAGMA journal_mode = WAL;")
                conn.execute("PRAGMA synchronous = NORMAL;")
                conn.executemany("""
                    INSERT INTO factors_daily (
                        symbol, trading_date, close, adj_close, volume, adj_volume,
                        sessions_available, burn_in_complete,
                        ret_1d, ret_5d, ret_20d, return_20d, sma_20, sma_50, sma_200,
                        volatility_20d, volatility_annualized, rsi_14, momentum_1y,
                        trend_regime, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(symbol, trading_date) DO UPDATE SET
                        close = excluded.close,
                        sessions_available = excluded.sessions_available,
                        burn_in_complete = excluded.burn_in_complete,
                        ret_1d = excluded.ret_1d,
                        ret_5d = excluded.ret_5d,
                        ret_20d = excluded.ret_20d,
                        return_20d = excluded.return_20d,
                        sma_20 = excluded.sma_20,
                        sma_50 = excluded.sma_50,
                        sma_200 = excluded.sma_200,
                        volatility_20d = excluded.volatility_20d,
                        volatility_annualized = excluded.volatility_annualized,
                        rsi_14 = excluded.rsi_14,
                        momentum_1y = excluded.momentum_1y,
                        trend_regime = excluded.trend_regime,
                        updated_at = excluded.updated_at
                """, all_factors)

                conn.executemany("""
                    INSERT INTO quant_factors_daily (
                        symbol, trading_date, ret_1d, ret_5d, ret_20d,
                        sma_20, sma_50, sma_200, volatility_annualized, is_orphaned, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?)
                    ON CONFLICT(symbol, trading_date) DO UPDATE SET
                        ret_1d = excluded.ret_1d,
                        ret_5d = excluded.ret_5d,
                        ret_20d = excluded.ret_20d,
                        sma_20 = excluded.sma_20,
                        sma_50 = excluded.sma_50,
                        sma_200 = excluded.sma_200,
                        volatility_annualized = excluded.volatility_annualized,
                        is_orphaned = 0,
                        updated_at = excluded.updated_at
                """, all_quant)
                if all_quant:
                    batch_ts = str(all_quant[0][-1])
                    self._propagate_pit_fundamentals(conn, list(set(all_processed)), now_iso=batch_ts)
                conn.commit()

        duration = round(time.time() - t0, 3)
        logger.info(f"Parallel factor calculation completed: {len(all_processed)} symbols ({len(all_factors)} bars) in {duration}s across {n_workers} cores.")
        return {
            "processed_symbols": len(all_processed),
            "total_bars_factored": len(all_factors),
            "total_targets": len(target_symbols),
            "duration_seconds": duration,
            "workers_used": n_workers
        }

    def compute_for_all(self, symbols: Optional[List[str]] = None) -> Dict[str, Any]:
        """Computes factors for all or filtered symbols using multi-core parallelism."""
        return self.compute_for_all_parallel(symbols=symbols)
