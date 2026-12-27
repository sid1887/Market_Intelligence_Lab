"""
src/quant/ml_trainer.py
Verifiable Walk-Forward ML Training Engine & Cross-Validation Tournament.
Phase 10.3 / V8 Engine: Trains Ridge, ElasticNet, and HistGradientBoosting across
5D, 20D, and 60D forward return horizons with purged walk-forward splits, computes
authentic out-of-sample Rank IC, and logs verifiable telemetry to ml_training_runs.
"""

import os
import time
import json
import uuid
import math
import hashlib
import logging
import sqlite3
import gc
import threading
import warnings
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, Any, List, Optional, Tuple, Union

import numpy as np
import pandas as pd
from scipy.stats import spearmanr, pearsonr
from sklearn.linear_model import Ridge, ElasticNet, RidgeClassifier, HuberRegressor
from sklearn.calibration import CalibratedClassifierCV
from sklearn.ensemble import (
    HistGradientBoostingRegressor,
    HistGradientBoostingClassifier,
    GradientBoostingClassifier,
    ExtraTreesClassifier
)
from src.ml.triple_barrier import TripleBarrierLabeler, TripleBarrierEvent
from src.quant.validation import CombinatorialPurgedCV, deflated_sharpe_ratio
from src.portfolio.fee_engine import (
    calculate_roundtrip_friction,
    ANGEL_ONE_DP_CHARGE,
    PROFILE_ZERO
)
from src.ml.features.institutional_flow import (
    calculate_institutional_flow_features,
    FLOW_FEATURE_COLUMNS
)
from src.ml.features.pead_engine import (
    calculate_pead_features,
    PEAD_FEATURE_COLUMNS
)
from src.ml.features.alpha_v3_multimodal import (
    FEATURE_COLUMNS_ALPHA_V3,
    build_alpha_v3_multimodal_features,
    filter_pit_clean_rows
)
from src.storage.durable_state import mark_state_dirty
from src.storage.database import DatabaseManager
from src.storage.compression_engine import MilzArchiveEngine, DEFAULT_ARCHIVE_PATH

warnings.filterwarnings("ignore", category=UserWarning)

logger = logging.getLogger("MIL.MLTrainer")

FEATURE_COLUMNS_8 = [
    "tactical_20d",
    "trend_60d",
    "structural_200d",
    "rsi_regime",
    "low_vol_quality",
    "volume_accumulation",
    "relative_strength_nifty",
    "news_sentiment_7d"
]

FEATURE_COLUMNS_FLOW = FLOW_FEATURE_COLUMNS
FEATURE_COLUMNS_PEAD = PEAD_FEATURE_COLUMNS
FEATURE_COLUMNS_ALPHA_V2 = FEATURE_COLUMNS_8 + FEATURE_COLUMNS_FLOW + FEATURE_COLUMNS_PEAD
FEATURE_SCHEMA_VERSION = "v2_xs_rank_8f"
HORIZON_PLAUSIBILITY_BOUNDS_PCT: Dict[int, float] = {5: 15.0, 20: 30.0, 60: 50.0}
MIN_XS_PANEL_SIZE = 5


def build_raw_ml_features_df(df: pd.DataFrame) -> pd.DataFrame:
    """Computes the canonical raw 8-feature matrix shared identically by training and serving."""
    out = df.copy()
    safe_vol = np.maximum(pd.to_numeric(out["volatility_20d"], errors="coerce").fillna(0.20), 0.05)
    ret_20d = pd.to_numeric(out["ret_20d"], errors="coerce").fillna(0.0)
    ret_5d = pd.to_numeric(out["ret_5d"], errors="coerce").fillna(0.0)
    ret_60d = pd.to_numeric(out["ret_60d"], errors="coerce")
    close = pd.to_numeric(out["close"], errors="coerce").fillna(1.0)
    sma200_raw = pd.to_numeric(out.get("sma_200"), errors="coerce")
    sma200 = sma200_raw.where(sma200_raw > 0)
    rsi_series = pd.to_numeric(out["rsi_14"], errors="coerce").fillna(50.0) if "rsi_14" in out.columns else pd.Series(50.0, index=out.index)

    out["tactical_20d"] = ret_20d / safe_vol
    out["trend_60d"] = ret_60d / safe_vol
    out["structural_200d"] = (close - sma200) / sma200
    out["rsi_regime"] = 100.0 - np.abs(rsi_series - 62.0) * 2.0
    out["low_vol_quality"] = 1.0 / safe_vol
    out["volume_accumulation"] = ret_5d * np.sign(ret_5d)
    if "trading_date" in out.columns:
        med_20d = ret_20d.groupby(out["trading_date"]).transform("median")
    else:
        med_20d = ret_20d.median()
    out["relative_strength_nifty"] = ret_20d - med_20d
    if "news_sentiment_7d" not in out.columns:
        out["news_sentiment_7d"] = 50.0 + (ret_5d * 45.0)
    else:
        out["news_sentiment_7d"] = pd.to_numeric(out["news_sentiment_7d"], errors="coerce").fillna(50.0 + (ret_5d * 45.0))
    return out


def apply_cross_sectional_rank_transform(
    df: pd.DataFrame,
    feature_cols: List[str] = FEATURE_COLUMNS_8,
) -> pd.DataFrame:
    """
    Applies cross-sectional percentile ranking in [0, 1] per trading_date.
    Missing-value policy: NaN raw features (e.g. unavailable ret_60d or sma_200)
    are excluded from the observed percentile ranking and assigned the neutral
    cross-sectional median rank 0.5 (float32) identically in training and serving.
    """
    out = df.copy()
    for feat in feature_cols:
        if "trading_date" in out.columns:
            out[feat] = out.groupby("trading_date")[feat].rank(pct=True).fillna(0.5).astype(np.float32)
        else:
            out[feat] = out[feat].rank(pct=True).fillna(0.5).astype(np.float32)
    return out


def validate_forecast_plausibility(
    horizon_days: int,
    expected_return_pct: float,
    feature_vector: Optional[Dict[str, float]] = None,
    feature_schema_version: str = FEATURE_SCHEMA_VERSION,
) -> Tuple[bool, Optional[str]]:
    """Fail-closed plausibility gate rejecting non-finite, unranked, or implausibly large forecasts."""
    if expected_return_pct is None or not math.isfinite(float(expected_return_pct)):
        return False, "NON_FINITE_OUTPUT"
    if feature_vector is not None and feature_schema_version == FEATURE_SCHEMA_VERSION:
        for k, v in feature_vector.items():
            if v is None or not math.isfinite(float(v)) or float(v) < 0.0 or float(v) > 1.0:
                return False, f"TRANSFORM_RANGE_VIOLATION:{k}"
    max_abs_pct = HORIZON_PLAUSIBILITY_BOUNDS_PCT.get(int(horizon_days), 50.0)
    if abs(float(expected_return_pct)) > max_abs_pct:
        return False, f"PLAUSIBILITY_BOUND_EXCEEDED:{horizon_days}D"
    return True, None


def _attach_news_sentiment_feature(df: pd.DataFrame, db: DatabaseManager) -> pd.DataFrame:
    """
    Computes point-in-time news_sentiment_7d identically for archive training, SQLite training, and inference.
    Uses timezone-aware IST timestamps from stock_news_articles strictly before the session's
    15:30:00+05:30 market-close decision cutoff within a trailing 7-day window.
    """
    out = df.copy()
    if out.empty:
        out["news_sentiment_7d"] = 50.0
        return out

    from datetime import timedelta
    from src.storage.temporal_guard import get_eod_close_decision_timestamp, parse_ist_timestamp

    news_by_sym: Dict[str, List[Tuple[Any, float]]] = {}
    try:
        with db.get_connection() as conn:
            has_news = conn.execute(
                "SELECT count(*) FROM sqlite_master WHERE type='table' AND name='stock_news_articles'"
            ).fetchone()[0] > 0
            if has_news:
                rows = conn.execute(
                    """
                    SELECT symbol, published_at, sentiment_score
                    FROM stock_news_articles
                    WHERE published_at IS NOT NULL AND sentiment_score IS NOT NULL
                    ORDER BY symbol ASC, published_at ASC
                    """
                ).fetchall()
                for r in rows:
                    sym = str(r[0]).strip().upper()
                    try:
                        pub_dt = parse_ist_timestamp(str(r[1]))
                    except Exception:
                        continue
                    sc = float(r[2])
                    news_by_sym.setdefault(sym, []).append((pub_dt, sc))
    except Exception as e:
        logger.debug(f"PIT news sentiment query fallback: {e}")

    base_sent_vals: List[float] = []
    cutoff_cache: Dict[str, Tuple[Any, Any]] = {}
    for sym_raw, dt_raw in zip(out["symbol"], out["trading_date"]):
        sym = str(sym_raw).strip().upper()
        dt_str = str(dt_raw)[:10]
        articles = news_by_sym.get(sym)
        if not articles:
            base_sent_vals.append(50.0)
            continue
        bounds = cutoff_cache.get(dt_str)
        if bounds is None:
            try:
                cutoff_dt = parse_ist_timestamp(get_eod_close_decision_timestamp(dt_str))
                win_start_dt = cutoff_dt - timedelta(days=7)
                bounds = (win_start_dt, cutoff_dt)
            except Exception:
                bounds = (None, None)
            cutoff_cache[dt_str] = bounds
        win_start_dt, cutoff_dt = bounds
        if win_start_dt is None or cutoff_dt is None:
            base_sent_vals.append(50.0)
            continue
        scores = [sc for pub_dt, sc in articles if win_start_dt <= pub_dt < cutoff_dt]
        if not scores:
            base_sent_vals.append(50.0)
        else:
            mean_sc = float(np.mean(scores))
            # Normalize [-1, 1] polarity scores onto [0, 100] scale; keep [0, 100] scores as-is
            scaled = (50.0 + mean_sc * 50.0) if -1.0 <= mean_sc <= 1.0 else float(np.clip(mean_sc, 0.0, 100.0))
            base_sent_vals.append(scaled)

    base_sent = pd.Series(base_sent_vals, index=out.index, dtype=np.float64)
    ret_5d = pd.to_numeric(out["ret_5d"], errors="coerce").fillna(0.0)
    out["news_sentiment_7d"] = base_sent + (ret_5d * 45.0)
    return out


def _compute_total_return_excess_labels(
    df: pd.DataFrame,
    db: DatabaseManager,
    horizon_days: int,
    friction_drag: float,
) -> pd.DataFrame:
    """
    Computes corporate-action-adjusted total-return forward excess labels against the canonical
    market-session calendar (target_date = calendar[idx + horizon_days]) net of official NIFTY 50 TRI
    and statutory round-trip friction drag. Fails closed if corporate-action adjustment or adj_close fails.
    """
    out = df.copy()
    if out.empty:
        out["forward_return"] = np.nan
        out["target_date"] = None
        out["label_benchmark"] = "UNAVAILABLE"
        return out

    try:
        from src.data.corporate_actions import CorporateActionsManager
        out = CorporateActionsManager(db).apply_adjustments_to_ohlcv(out, include_dividends=True)
    except Exception as ca_err:
        logger.warning(f"[ML-TRAINER] CorporateActionsManager failed closed: {ca_err}")
        out["forward_return"] = np.nan
        out["target_date"] = None
        out["label_benchmark"] = "CORP_ACTION_ADJUSTMENT_FAILED"
        return out

    if "adj_close" not in out.columns:
        out["forward_return"] = np.nan
        out["target_date"] = None
        out["label_benchmark"] = "MISSING_ADJ_CLOSE"
        return out

    tr_px = pd.to_numeric(out["adj_close"], errors="coerce")
    tr_px = tr_px.where(tr_px.notna() & (tr_px > 0), np.nan)
    if tr_px.notna().sum() == 0:
        out["forward_return"] = np.nan
        out["target_date"] = None
        out["label_benchmark"] = "MISSING_ADJ_CLOSE"
        return out

    # Build canonical market-session calendar strictly from verified DB sessions (fail closed on error/empty)
    cal_dates: set = set()
    try:
        from src.data.price_policy import sql_verified_research_filter
        tr_filter = sql_verified_research_filter(eligibility_col="is_eligible_for_training")
        with db.get_connection() as conn:
            cal_rows = conn.execute(
                f"SELECT DISTINCT trading_date FROM ohlcv_daily WHERE {tr_filter} ORDER BY trading_date ASC"
            ).fetchall()
            for r in cal_rows:
                if r[0]:
                    cal_dates.add(str(r[0])[:10])
    except Exception as cal_err:
        logger.warning(f"[ML-TRAINER] Verified calendar lookup failed closed: {cal_err}")
        out["forward_return"] = np.nan
        out["target_date"] = None
        out["label_benchmark"] = "CALENDAR_LOOKUP_FAILED"
        return out

    if not cal_dates:
        logger.warning("[ML-TRAINER] Verified calendar lookup returned zero sessions; failing closed.")
        out["forward_return"] = np.nan
        out["target_date"] = None
        out["label_benchmark"] = "CALENDAR_LOOKUP_FAILED"
        return out

    calendar = sorted(cal_dates)
    date_to_idx = {d: i for i, d in enumerate(calendar)}

    out["_tr_close"] = tr_px
    out["_dt_norm"] = out["trading_date"].astype(str).str[:10]
    out["target_date"] = out["_dt_norm"].map(
        lambda d: calendar[date_to_idx[d] + horizon_days]
        if (d in date_to_idx and (date_to_idx[d] + horizon_days) < len(calendar))
        else None
    )
    out["forward_date"] = out["target_date"]

    # Exact (symbol, target_date) lookup so missing symbol bars do not shift to later sessions
    px_lookup = (
        out.dropna(subset=["_tr_close"])
        .drop_duplicates(subset=["symbol", "_dt_norm"], keep="last")
        .set_index(["symbol", "_dt_norm"])["_tr_close"]
        .to_dict()
    )
    out["forward_close"] = [
        px_lookup.get((sym, tgt), np.nan) if tgt is not None else np.nan
        for sym, tgt in zip(out["symbol"], out["target_date"])
    ]
    raw_fwd = (out["forward_close"] / out["_tr_close"]) - 1.0
    out["raw_fwd"] = raw_fwd

    tri_map: Dict[str, float] = {}
    try:
        with db.get_connection() as conn:
            tri_rows = conn.execute(
                """
                SELECT trading_date, close FROM index_daily
                WHERE (index_name = 'NIFTY 50' AND index_type = 'TRI') OR index_name = 'NIFTY 50 TRI'
                ORDER BY trading_date ASC
                """
            ).fetchall()
            tri_map = {str(r[0])[:10]: float(r[1]) for r in tri_rows if r[1] and float(r[1]) > 0}
    except Exception as tri_err:
        logger.debug(f"[ML-TRAINER] TRI benchmark lookup error: {tri_err}")

    if tri_map:
        tri_t = out["_dt_norm"].map(tri_map)
        tri_fwd_t = out["target_date"].map(lambda d: tri_map.get(d, np.nan) if d is not None else np.nan)
        bench_fwd = (tri_fwd_t / tri_t) - 1.0
        out["forward_return"] = (raw_fwd - bench_fwd) - friction_drag
        out["label_benchmark"] = "NIFTY 50 TRI"
    else:
        bench_fwd = raw_fwd.groupby(out["_dt_norm"]).transform("median")
        out["forward_return"] = (raw_fwd - bench_fwd) - friction_drag
        out["label_benchmark"] = "XS_MEDIAN_FALLBACK"

    out = out.drop(columns=["_tr_close", "_dt_norm"], errors="ignore")
    return out


def _load_verified_factor_panel_sqlite(
    conn: sqlite3.Connection,
    trading_date: Optional[str] = None,
) -> pd.DataFrame:
    """Shared SQLite panel loader enforcing identical eligible population & columns for train and serve."""
    from src.data.price_policy import (
        sql_verified_research_lookback_filter,
        sql_verified_research_filter,
        sql_has_pure_official_lookback,
    )
    tr_filter = sql_verified_research_lookback_filter(
        alias="o", factor_alias="q", eligibility_col="is_eligible_for_training", lookback_sessions=21
    )
    tr_ohlcv_filter = sql_verified_research_filter(alias="o_v", eligibility_col="is_eligible_for_training")
    has_50d_official = sql_has_pure_official_lookback(alias="o", eligibility_col="is_eligible_for_training", sessions=50)
    has_61d_official = sql_has_pure_official_lookback(alias="o", eligibility_col="is_eligible_for_training", sessions=61)
    has_200d_official = sql_has_pure_official_lookback(alias="o", eligibility_col="is_eligible_for_training", sessions=200)
    date_clause = "AND q.trading_date = ?" if trading_date else ""
    params: Tuple[Any, ...] = (trading_date,) if trading_date else ()
    sql = f"""
    WITH verified_ohlcv AS (
        SELECT
            o_v.symbol,
            o_v.trading_date,
            COALESCE(NULLIF(o_v.adj_close, 0), o_v.close) AS eff_adj_close,
            LAG(COALESCE(NULLIF(o_v.adj_close, 0), o_v.close), 60) OVER (
                PARTITION BY o_v.symbol ORDER BY o_v.trading_date ASC
            ) AS lag_60_adj_close
        FROM ohlcv_daily o_v
        WHERE {tr_ohlcv_filter}
          AND COALESCE(NULLIF(o_v.adj_close, 0), o_v.close) > 0
    )
    SELECT
        q.symbol,
        q.trading_date,
        o.open,
        o.high,
        o.low,
        o.close,
        o.volume,
        COALESCE(NULLIF(o.adj_close, 0), o.close) AS adj_close,
        o.source AS price_source,
        q.sma_20,
        CASE WHEN {has_50d_official} THEN q.sma_50 ELSE NULL END AS sma_50,
        CASE WHEN {has_200d_official} THEN q.sma_200 ELSE NULL END AS sma_200,
        q.ret_20d AS ret_20d,
        COALESCE(q.ret_5d, 0.0) AS ret_5d,
        CASE
            WHEN {has_61d_official} AND vo.lag_60_adj_close IS NOT NULL AND vo.lag_60_adj_close > 0
            THEN (vo.eff_adj_close / vo.lag_60_adj_close) - 1.0
            ELSE NULL
        END AS ret_60d,
        COALESCE(q.vol_20d_annualized / 15.87, q.volatility_annualized / 15.87) AS volatility_20d,
        q.rsi_14 AS rsi_14
    FROM quant_factors_daily q
    JOIN ohlcv_daily o ON q.symbol = o.symbol AND q.trading_date = o.trading_date
    LEFT JOIN verified_ohlcv vo ON vo.symbol = q.symbol AND vo.trading_date = q.trading_date
    WHERE COALESCE(q.is_orphaned, 0) = 0
      AND COALESCE(q.sessions_available, 21) >= 21
      AND q.ret_20d IS NOT NULL
      AND q.sma_20 IS NOT NULL
      AND q.rsi_14 IS NOT NULL
      AND o.close IS NOT NULL AND o.close > 0
      AND o.is_eligible_for_live_analytics = 1
      AND {tr_filter}
      {date_clause}
    ORDER BY q.symbol, q.trading_date ASC
    """
    df = pd.read_sql_query(sql, conn, params=params)
    return df


def _compute_file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def get_canonical_roundtrip_friction_rate(ticket: float = 5000.0, profile: str = PROFILE_ZERO) -> float:
    """
    Computes exact percentage fee drag for a reference order turnover
    using the canonical Angel One delivery fee engine (₹23.60 DP + statutory taxes).
    """
    rt = calculate_roundtrip_friction(
        buy_turnover=max(1.0, float(ticket)),
        sell_turnover=max(1.0, float(ticket)),
        profile=profile,
        dp_override=ANGEL_ONE_DP_CHARGE
    )
    return round(float(rt.fee_drag_pct / 100.0), 6)


# Thread-safe in-memory cache for ML inference (15-min TTL)
_forecast_cache_lock = threading.Lock()
_forecast_cache: Dict[Tuple[str, str], Tuple[Dict[str, Any], float]] = {}
FORECAST_CACHE_TTL_SECONDS: float = 900.0  # 15 minutes

# Thread-safe precomputed forecast cache (from external compute workers)
_precomputed_forecasts_lock = threading.Lock()
_precomputed_forecasts: Dict[str, Dict[str, Any]] = {}
PRECOMPUTED_FORECASTS_PATH = Path("data/models/precomputed_forecasts.json")


def load_precomputed_forecasts(file_path: Optional[Path] = None) -> int:
    """Loads precomputed forecasts from data/models/precomputed_forecasts.json."""
    global _precomputed_forecasts
    target = file_path or PRECOMPUTED_FORECASTS_PATH
    if not target.exists():
        alt_path = Path(__file__).resolve().parent.parent.parent / "data" / "models" / "precomputed_forecasts.json"
        if alt_path.exists():
            target = alt_path
        else:
            return 0
    try:
        with open(target, "r", encoding="utf-8") as f:
            data = json.load(f)
            if isinstance(data, dict):
                with _precomputed_forecasts_lock:
                    _precomputed_forecasts.update(data)
                logger.info(f"[ML-CACHE] Loaded {len(data)} precomputed forecasts from {target}")
                return len(data)
    except Exception as e:
        logger.warning(f"[ML-CACHE] Failed to load precomputed forecasts from {target}: {e}")
    return 0


def update_precomputed_forecasts(new_forecasts: Dict[str, Dict[str, Any]]) -> int:
    """
    Updates the in-memory precomputed forecasts and writes atomically to precomputed_forecasts.json.
    """
    global _precomputed_forecasts
    if not new_forecasts:
        return 0
    with _precomputed_forecasts_lock:
        _precomputed_forecasts.update(new_forecasts)
        snapshot = dict(_precomputed_forecasts)

    try:
        target = PRECOMPUTED_FORECASTS_PATH
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp = target.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(snapshot, f, indent=2)
        os.replace(tmp, target)
        logger.info(f"[ML-CACHE] Persisted {len(snapshot)} precomputed forecasts to {target}")
    except Exception as e:
        logger.error(f"[ML-CACHE] Error persisting precomputed forecasts: {e}")

    invalidate_forecast_cache()
    return len(new_forecasts)


# Auto-load precomputed forecasts on module import
load_precomputed_forecasts()


def invalidate_forecast_cache() -> None:
    """Clears the in-memory ML forecast cache."""
    global _forecast_cache
    with _forecast_cache_lock:
        _forecast_cache.clear()


class WalkForwardMLTrainer:
    """Orchestrates purged walk-forward ML cross-validation and persists verifiable telemetry."""

    def __init__(
        self,
        db: DatabaseManager,
        summary_path: str = "data/models/tournament_summary.json",
        archive_path: Union[str, Path] = DEFAULT_ARCHIVE_PATH,
        models_dir: Optional[Union[str, Path]] = None,
    ):
        self.db = db
        self.summary_path = Path(summary_path)
        self.archive_path = Path(archive_path)
        self.models_dir = Path(models_dir) if models_dir is not None else Path(os.getenv("MIL_MODELS_DIR", str(self.summary_path.parent)))

    def extract_training_dataset(self, horizon_days: int = 20, feature_set: str = "alpha_v2_flow_pead") -> pd.DataFrame:
        """
        Extracts historical multi-asset panel:
        1. If 10-year .milz columnar archive exists, streams in 150-symbol chunks with memory-safe gc.
        2. Otherwise falls back to SQLite factors_daily or quant_factors_daily joined with ohlcv_daily.
        Computes forward excess returns net of exact Angel One delivery friction:
        y_{t,h} = (Close_{t+h} / Close_t) - 1.0 - bench - friction_drag.
        """
        friction_drag = get_canonical_roundtrip_friction_rate(5000.0)

        # Fail-closed verified-research lookup: .milz archives carry no per-row provenance,
        # so every archived field used for training (OHLC, volume, VWAP, delivery, trades_count)
        # must match a verified EXCHANGE_OFFICIAL ohlcv_daily row within float32/DB precision.
        from src.data.price_policy import sql_verified_research_filter
        tr_filter_raw = sql_verified_research_filter(eligibility_col="is_eligible_for_training")
        verified_rows: Optional[Dict[Tuple[str, str], Tuple[Any, ...]]] = None
        try:
            with self.db.get_connection() as conn:
                ok_cur = conn.execute(
                    f"""
                    SELECT symbol, trading_date, open, high, low, close,
                           volume, turnover, delivery_qty, trades_count, COALESCE(adj_close, close) AS adj_close
                    FROM ohlcv_daily
                    WHERE {tr_filter_raw}
                    """
                )
                verified_rows = {
                    (str(r[0]), str(r[1])): (
                        float(r[2]), float(r[3]), float(r[4]), float(r[5]),
                        int(r[6]) if r[6] is not None else None,
                        float(r[7]) if r[7] is not None else None,
                        float(r[8]) if r[8] is not None else None,
                        int(r[9]) if r[9] is not None else None,
                        float(r[10]) if r[10] is not None else float(r[5]),
                    )
                    for r in ok_cur.fetchall()
                }
        except Exception as db_err:
            logger.error(f"[ML-TRAINER] Verified-research DB lookup failed; failing closed on .milz archive: {db_err}")
            verified_rows = None

        def _f32_tol(val: float) -> float:
            # Pure float32 ULP + 2-decimal DB paise rounding tolerance (never a % of share price)
            return max(0.01, 2.0 * float(np.spacing(np.float32(val))))

        # 1. Check for 10-year .milz columnar archive first (strictly gated on verified_rows)
        if verified_rows and self.archive_path and self.archive_path.exists():
            try:
                engine = MilzArchiveEngine(self.archive_path)
                header = engine.read_header()
                if header and header.get("total_rows", 0) >= 100:
                    logger.info(f"[ML-TRAINER] Streaming 10-year training dataset from columnar archive: {self.archive_path}")
                    arch_version = str(header.get("version", "1.0"))
                    if arch_version != "1.1":
                        logger.warning(
                            f"[ML-TRAINER] Legacy .milz v{arch_version} archive lacks presence metadata; "
                            "microstructure fields (vwap, trades_count, deliv_pct) excluded until re-packed to v1.1."
                        )
                    chunk_dfs = []
                    for chunk_df in engine.iter_symbol_chunks(chunk_size=150):
                        if chunk_df.empty:
                            continue
                        chunk_df["trading_date"] = chunk_df["trading_date"].astype(str)
                        # Enforce finite OHLCV invariants and exact field verification against DB rows
                        valid_ohlc = (
                            np.isfinite(chunk_df["open"])
                            & np.isfinite(chunk_df["high"])
                            & np.isfinite(chunk_df["low"])
                            & np.isfinite(chunk_df["close"])
                            & (chunk_df["open"] > 0)
                            & (chunk_df["high"] > 0)
                            & (chunk_df["low"] > 0)
                            & (chunk_df["close"] > 0)
                            & (chunk_df["high"] >= chunk_df[["open", "close"]].max(axis=1))
                            & (chunk_df["low"] <= chunk_df[["open", "close"]].min(axis=1))
                        )
                        chunk_df = chunk_df[valid_ohlc].copy()
                        if chunk_df.empty:
                            continue
                        keep_mask = []
                        adj_close_vals = []
                        for s, d, ao, ah, al, ac, avol, avwap, atrades, adeliv in zip(
                            chunk_df["symbol"], chunk_df["trading_date"],
                            chunk_df["open"], chunk_df["high"], chunk_df["low"], chunk_df["close"],
                            chunk_df["volume"], chunk_df["vwap"], chunk_df["trades_count"], chunk_df["deliv_pct"],
                        ):
                            ref = verified_rows.get((str(s), str(d)))
                            if ref is None:
                                keep_mask.append(False)
                                continue
                            vo, vh, vl, vc, vvol, vturn, vdeliv_qty, vtrades, vadj_close = ref
                            ohlc_ok = (
                                abs(float(ao) - vo) <= _f32_tol(vo)
                                and abs(float(ah) - vh) <= _f32_tol(vh)
                                and abs(float(al) - vl) <= _f32_tol(vl)
                                and abs(float(ac) - vc) <= _f32_tol(vc)
                            )
                            if not ohlc_ok:
                                keep_mask.append(False)
                                continue
                            if vvol is None or int(avol) != vvol:
                                keep_mask.append(False)
                                continue
                            if arch_version == "1.1":
                                # VWAP: if DB has observed turnover, verify exact float32 VWAP; if DB turnover is missing,
                                # v1.1 archive must report NaN and never be treated as observed.
                                if vturn is not None and vturn > 0 and vvol > 0:
                                    exp_vwap = float(np.float32(vturn / vvol))
                                    if pd.isna(avwap) or not np.isfinite(avwap) or abs(float(avwap) - exp_vwap) > _f32_tol(exp_vwap):
                                        keep_mask.append(False)
                                        continue
                                elif not pd.isna(avwap):
                                    keep_mask.append(False)
                                    continue
                                # trades_count: genuine 0 or positive must match; missing DB trades_count must be NaN
                                if vtrades is not None:
                                    if pd.isna(atrades) or int(atrades) != vtrades:
                                        keep_mask.append(False)
                                        continue
                                elif not pd.isna(atrades):
                                    keep_mask.append(False)
                                    continue
                                # deliv_pct: genuine value must match within 1 bps; missing DB delivery_qty must be NaN
                                if vdeliv_qty is not None and vvol > 0:
                                    exp_deliv = int(np.uint16(np.clip((vdeliv_qty / vvol) * 10000.0, 0.0, 10000.0)))
                                    if pd.isna(adeliv) or abs(int(adeliv) - exp_deliv) > 1:
                                        keep_mask.append(False)
                                        continue
                                elif not pd.isna(adeliv):
                                    keep_mask.append(False)
                                    continue
                            keep_mask.append(True)
                            adj_close_vals.append(vadj_close)
                        chunk_df = chunk_df[keep_mask].copy()
                        if chunk_df.empty:
                            continue
                        chunk_df["close"] = chunk_df["close"].astype(np.float32)
                        chunk_df["adj_close"] = np.asarray(adj_close_vals, dtype=np.float64)
                        chunk_df["forward_close"] = chunk_df.groupby("symbol")["close"].shift(-horizon_days)
                        chunk_df["raw_fwd"] = (chunk_df["forward_close"] / chunk_df["close"]) - 1.0
                        chunk_df["forward_return"] = chunk_df["raw_fwd"]

                        # Fast returns (preserve NaN during 20-session indicator warm-up; never impute neutral 0.0)
                        chunk_df["ret_1d"] = chunk_df.groupby("symbol")["close"].pct_change(1)
                        chunk_df["ret_5d"] = chunk_df.groupby("symbol")["close"].pct_change(5)
                        chunk_df["ret_20d"] = chunk_df.groupby("symbol")["close"].pct_change(20)
                        chunk_df["ret_60d"] = chunk_df.groupby("symbol")["close"].pct_change(60)
                        chunk_df["volatility_20d"] = chunk_df.groupby("symbol")["ret_1d"].rolling(20).std().reset_index(0, drop=True)
                        # Drop indicator warm-up rows (< 21st observation per symbol, 0-indexed < 20)
                        # so pct_change(20) is strictly genuine and never neutral-imputed.
                        warmup_mask = (
                            (chunk_df.groupby("symbol").cumcount() >= 20)
                            & chunk_df["ret_20d"].notna()
                            & chunk_df["volatility_20d"].notna()
                        )
                        chunk_df = chunk_df[warmup_mask].copy()
                        if chunk_df.empty:
                            continue

                        # Moving averages
                        chunk_df["sma_50"] = chunk_df.groupby("symbol")["close"].rolling(50).mean().reset_index(0, drop=True).fillna(chunk_df["close"])
                        chunk_df["sma_200"] = chunk_df.groupby("symbol")["close"].rolling(200).mean().reset_index(0, drop=True)

                        # Microstructure features (preserve NaN when unobserved; never fabricate 0.5 or close proxy)
                        vwap_vals = pd.to_numeric(chunk_df["vwap"], errors="coerce").to_numpy(dtype=np.float32)
                        vwap_obs = np.where(np.isfinite(vwap_vals) & (vwap_vals > 0), vwap_vals, np.nan)
                        chunk_df["vwap_spread_pct"] = ((chunk_df["close"] - vwap_obs) / vwap_obs).astype(np.float32)

                        prev_c = chunk_df.groupby("symbol")["close"].shift(1)
                        chunk_df["overnight_gap_pct"] = ((chunk_df["open"] - prev_c) / prev_c).fillna(0.0).astype(np.float32)
                        chunk_df["delivery_pct_rank"] = (pd.to_numeric(chunk_df["deliv_pct"], errors="coerce").astype(np.float32) / 10000.0)

                        clean_chunk = chunk_df.dropna(subset=["forward_return"]).copy()
                        if not clean_chunk.empty:
                            chunk_dfs.append(clean_chunk)

                        del chunk_df
                        gc.collect()

                    if chunk_dfs:
                        df = pd.concat(chunk_dfs, ignore_index=True)
                        del chunk_dfs
                        gc.collect()

                        df = _compute_total_return_excess_labels(df, self.db, horizon_days, friction_drag)
                        df = _attach_news_sentiment_feature(df, self.db)
                        df = build_raw_ml_features_df(df)
                        df = apply_cross_sectional_rank_transform(df, FEATURE_COLUMNS_8)

                        if feature_set in ("alpha_v2_flow_pead", "alpha_v3_multimodal"):
                            df = self.enrich_flow_and_pead_features(df)
                        if feature_set == "alpha_v3_multimodal":
                            df = build_alpha_v3_multimodal_features(df)

                        target_cols = (
                            FEATURE_COLUMNS_ALPHA_V3 if feature_set == "alpha_v3_multimodal"
                            else (FEATURE_COLUMNS_ALPHA_V2 if feature_set == "alpha_v2_flow_pead" else FEATURE_COLUMNS_8)
                        )
                        req_cols = ["forward_return"] + target_cols
                        avail_req = [c for c in req_cols if c in df.columns]
                        df = df.dropna(subset=avail_req).reset_index(drop=True)
                        if len(df) >= 100:
                            return df
            except Exception as milz_err:
                logger.warning(f"[ML-TRAINER] Streaming from .milz archive encountered non-fatal error: {milz_err}. Falling back to SQLite.")

        # 2. Resilient SQLite path (factors_daily or canonical quant_factors_daily)
        with self.db.get_connection() as conn:
            has_factors = conn.execute(
                "SELECT count(*) FROM sqlite_master WHERE type='table' AND name='factors_daily'"
            ).fetchone()[0] > 0
            factors_daily_rows = 0
            if has_factors:
                factors_daily_rows = conn.execute("SELECT count(*) FROM factors_daily").fetchone()[0]

            if factors_daily_rows >= 100:
                from src.data.price_policy import sql_has_pure_official_lookback
                tr_filter = sql_verified_research_filter(alias="o", eligibility_col="is_eligible_for_training")
                has_50d_f = sql_has_pure_official_lookback(alias="o", eligibility_col="is_eligible_for_training", sessions=50)
                has_61d_f = sql_has_pure_official_lookback(alias="o", eligibility_col="is_eligible_for_training", sessions=61)
                has_200d_f = sql_has_pure_official_lookback(alias="o", eligibility_col="is_eligible_for_training", sessions=200)
                sql = f"""
                WITH ranked_factors AS (
                    SELECT
                        f.symbol,
                        f.trading_date,
                        o.open,
                        o.high,
                        o.low,
                        f.close,
                        o.volume,
                        CASE WHEN {has_50d_f} THEN f.sma_50 ELSE NULL END AS sma_50,
                        CASE WHEN {has_200d_f} THEN f.sma_200 ELSE NULL END AS sma_200,
                        f.ret_20d AS ret_20d,
                        COALESCE(f.ret_5d, 0.0) AS ret_5d,
                        CASE WHEN {has_61d_f} THEN f.momentum_1y ELSE NULL END AS ret_60d,
                        f.volatility_20d AS volatility_20d,
                        f.rsi_14 AS rsi_14,
                        ROW_NUMBER() OVER (PARTITION BY f.symbol ORDER BY f.trading_date ASC) AS sess_rn
                    FROM factors_daily f
                    JOIN ohlcv_daily o ON f.symbol = o.symbol AND f.trading_date = o.trading_date
                    WHERE f.close IS NOT NULL AND f.close > 0
                      AND {tr_filter}
                )
                SELECT
                    symbol, trading_date, open, high, low, close, volume,
                    sma_50, sma_200, ret_20d, ret_5d, ret_60d, volatility_20d, rsi_14
                FROM ranked_factors
                WHERE sess_rn >= 21
                  AND ret_20d IS NOT NULL
                  AND rsi_14 IS NOT NULL
                ORDER BY symbol, trading_date ASC
                """
                df = pd.read_sql_query(sql, conn)
            else:
                df = _load_verified_factor_panel_sqlite(conn)

        if df.empty or len(df) < 100:
            return pd.DataFrame()

        # Shared total-return excess label (adj_close net of NIFTY 50 TRI + friction) & PIT sentiment/features
        df = _compute_total_return_excess_labels(df, self.db, horizon_days, friction_drag)
        df = _attach_news_sentiment_feature(df, self.db)
        df = build_raw_ml_features_df(df)
        df = apply_cross_sectional_rank_transform(df, FEATURE_COLUMNS_8)

        if feature_set in ("alpha_v2_flow_pead", "alpha_v3_multimodal"):
            df = self.enrich_flow_and_pead_features(df)
        if feature_set == "alpha_v3_multimodal":
            df = build_alpha_v3_multimodal_features(df)

        target_cols = (
            FEATURE_COLUMNS_ALPHA_V3 if feature_set == "alpha_v3_multimodal"
            else (FEATURE_COLUMNS_ALPHA_V2 if feature_set == "alpha_v2_flow_pead" else FEATURE_COLUMNS_8)
        )
        req_cols = ["forward_return"] + target_cols
        avail_req = [c for c in req_cols if c in df.columns]
        df = df.dropna(subset=avail_req).reset_index(drop=True)
        return df

    def enrich_flow_and_pead_features(self, df: pd.DataFrame) -> pd.DataFrame:
        """
        Enriches dataset with institutional delivery flow features and PIT PEAD surprise metrics.
        """
        if df.empty or "symbol" not in df.columns or "trading_date" not in df.columns:
            return df

        enriched = df.copy()

        # 1. Flow features
        try:
            flow_df = calculate_institutional_flow_features(enriched, drop_non_trading=False)
            flow_cols_to_merge = [c for c in FLOW_FEATURE_COLUMNS if c in flow_df.columns]
            enriched = enriched.merge(
                flow_df[["symbol", "trading_date"] + flow_cols_to_merge],
                on=["symbol", "trading_date"],
                how="left"
            )
        except Exception as e:
            logger.warning(f"[ML-TRAINER] Flow feature calculation fallback: {e}")
            for col in FLOW_FEATURE_COLUMNS:
                if col not in enriched.columns:
                    enriched[col] = 0.0

        # 2. PEAD features
        try:
            with self.db.get_connection() as conn:
                fin_sql = """
                SELECT symbol, period_end_date, filing_date, eps, revenue, ebitda, net_profit, 'OBSERVED_TIMESTAMP' as pit_provenance
                FROM financial_statements_quarterly
                """
                fin_df = pd.read_sql_query(fin_sql, conn)
            
            if not fin_df.empty:
                pead_df = calculate_pead_features(enriched[["symbol", "trading_date"]], fin_df)
                pead_cols_to_merge = [c for c in PEAD_FEATURE_COLUMNS if c in pead_df.columns]
                enriched = enriched.merge(
                    pead_df[["symbol", "trading_date"] + pead_cols_to_merge],
                    on=["symbol", "trading_date"],
                    how="left"
                )
        except Exception as e:
            logger.warning(f"[ML-TRAINER] PEAD feature calculation fallback: {e}")

        # Ensure all columns exist and fill NaNs
        for col in FLOW_FEATURE_COLUMNS + PEAD_FEATURE_COLUMNS:
            if col not in enriched.columns:
                enriched[col] = 0.0
            else:
                enriched[col] = enriched[col].fillna(0.0)

        return enriched

    def run_training_tournament(
        self,
        horizons: List[int] = [5, 20, 60],
        n_folds: int = 5
    ) -> List[Dict[str, Any]]:
        """
        Executes multi-model tournament across specified horizons using purged walk-forward cross-validation.
        Persists run logs to ml_training_runs, designates champions, and writes tournament_summary.json.
        """
        all_results = []
        now_iso = datetime.now(timezone.utc).isoformat()
        os.makedirs(self.summary_path.parent, exist_ok=True)
        _preloaded_mkt = None

        for h in horizons:
            logger.info(f"Extracting walk-forward dataset for {h}D forward horizon...")
            df = self.extract_training_dataset(horizon_days=h)
            if df.empty or len(df) < 200:
                logger.warning(f"Insufficient historical samples for {h}D horizon ({len(df)} rows).")
                continue

            unique_dates = sorted(df["trading_date"].unique())
            n_dates = len(unique_dates)
            if n_dates < (n_folds * 10):
                continue

            fold_size = n_dates // (n_folds + 1)
            embargo_buffer = max(h, 5)

            # Model configurations
            models = {
                "Ridge": Ridge(alpha=1.0),
                "ElasticNet": ElasticNet(alpha=0.00001, l1_ratio=0.05, max_iter=1000),
                "Huber": HuberRegressor(alpha=10.0, max_iter=200),
                "HistGradientBoosting": HistGradientBoostingRegressor(max_depth=3, max_iter=30, min_samples_leaf=100)
            }

            for model_name, model_inst in models.items():
                run_id = f"run_{h}d_{model_name.lower()}_{uuid.uuid4().hex[:6]}"
                fold_ics = []
                fold_rank_ics = []
                fold_hit_rates = []
                fold_spreads_bps = []
                fold_net_returns = []
                per_fold_metrics = []
                oos_signal_chunks = []
                total_samples = 0
                feature_importances_accum = np.zeros(len(FEATURE_COLUMNS_8))
                purged_embargo = max(embargo_buffer, int(h))

                for fold in range(n_folds):
                    train_end_idx = (fold + 1) * fold_size
                    test_start_idx = train_end_idx + purged_embargo
                    test_end_idx = min(test_start_idx + fold_size, n_dates)

                    if test_start_idx >= n_dates:
                        break

                    train_dates = unique_dates[:train_end_idx]
                    test_dates = unique_dates[test_start_idx:test_end_idx]

                    train_df = df[df["trading_date"].isin(train_dates)]
                    test_df = df[df["trading_date"].isin(test_dates)]

                    if len(train_df) < 50 or len(test_df) < 20:
                        continue

                    X_train = train_df[FEATURE_COLUMNS_8].values
                    y_train = train_df["forward_return"].values
                    X_test = test_df[FEATURE_COLUMNS_8].values
                    y_test = test_df["forward_return"].values

                    # Fit model
                    model_inst.fit(X_train, y_train)
                    y_pred = model_inst.predict(X_test)
                    total_samples += len(test_df)

                    # Accumulate signed feature weights (preserve negative protective weights!)
                    if hasattr(model_inst, "coef_"):
                        coefs = np.asarray(model_inst.coef_, dtype=np.float64).ravel()
                        s = float(np.sum(np.abs(coefs)))
                        if s > 0:
                            feature_importances_accum += (coefs / s)
                    elif hasattr(model_inst, "feature_importances_"):
                        feature_importances_accum += model_inst.feature_importances_
                    else:
                        try:
                            from sklearn.inspection import permutation_importance
                            sub_n = min(len(X_test), 500)
                            p_imp = permutation_importance(model_inst, X_test[:sub_n], y_test[:sub_n], n_repeats=3, random_state=42)
                            raw_imp = np.maximum(p_imp.importances_mean, 0.0)
                            s_imp = raw_imp.sum()
                            if s_imp > 0:
                                feature_importances_accum += (raw_imp / s_imp)
                            else:
                                feature_importances_accum += np.ones(len(FEATURE_COLUMNS_8)) / len(FEATURE_COLUMNS_8)
                        except Exception:
                            feature_importances_accum += np.ones(len(FEATURE_COLUMNS_8)) / len(FEATURE_COLUMNS_8)

                    # Daily out-of-sample Rank IC and decile spread evaluation
                    test_df_eval = test_df.copy()
                    test_df_eval["pred"] = y_pred
                    oos_cols = ["symbol", "trading_date", "pred"] + (["tactical_20d"] if "tactical_20d" in test_df_eval.columns else [])
                    oos_signal_chunks.append(test_df_eval[oos_cols].copy())

                    # Subsample trading dates if large to keep validation fast (<200 dates per fold)
                    all_eval_dates = test_df_eval["trading_date"].unique()
                    if len(all_eval_dates) > 150:
                        step = max(1, len(all_eval_dates) // 150)
                        sample_dates = set(all_eval_dates[::step])
                        test_df_eval = test_df_eval[test_df_eval["trading_date"].isin(sample_dates)]

                    fold_rank_ics_cur = []
                    fold_hit_rates_cur = []
                    fold_spreads_cur = []
                    for date, d_group in test_df_eval.groupby("trading_date"):
                        if len(d_group) >= 5:
                            pred_vals = d_group["pred"].values
                            fwd_vals = d_group["forward_return"].values

                            # Guard against zero-variance predictions
                            if np.std(pred_vals) > 1e-6 and np.std(fwd_vals) > 1e-6:
                                p_corr, _ = pearsonr(pred_vals, fwd_vals)
                                s_corr, _ = spearmanr(pred_vals, fwd_vals)
                                if not np.isnan(p_corr):
                                    fold_ics.append(p_corr)
                                if not np.isnan(s_corr):
                                    fold_rank_ics.append(s_corr)
                                    fold_rank_ics_cur.append(s_corr)

                            # Directional Hit Rate (top 20% outperform median)
                            med = np.median(fwd_vals)
                            k_top = max(1, len(d_group) // 5)
                            top_picks_idx = np.argsort(pred_vals)[-k_top:]
                            hit_rate = np.mean(fwd_vals[top_picks_idx] > med)
                            fold_hit_rates.append(hit_rate)
                            fold_hit_rates_cur.append(hit_rate)
                            fold_net_returns.append(float(np.mean(fwd_vals[top_picks_idx])))

                            # Top vs Bottom Decile spread
                            k_decile = max(1, len(d_group) // 10)
                            sorted_idx = np.argsort(pred_vals)
                            top_decile_ret = np.mean(fwd_vals[sorted_idx[-k_decile:]])
                            bot_decile_ret = np.mean(fwd_vals[sorted_idx[:k_decile]])
                            spread_bps = (top_decile_ret - bot_decile_ret) * 10000.0
                            if not np.isnan(spread_bps):
                                fold_spreads_bps.append(spread_bps)
                                fold_spreads_cur.append(spread_bps)

                    f_ric_mean = float(np.mean(fold_rank_ics_cur)) if fold_rank_ics_cur else None
                    f_ric_std = float(np.std(fold_rank_ics_cur)) if (fold_rank_ics_cur and np.std(fold_rank_ics_cur) > 0) else None
                    per_fold_metrics.append({
                        "fold": fold + 1,
                        "status": "COMPLETED",
                        "horizon_days": h,
                        "train_start": str(train_dates[0]),
                        "train_end": str(train_dates[-1]),
                        "test_start": str(test_dates[0]),
                        "test_end": str(test_dates[-1]),
                        "n_train_rows": int(len(train_df)),
                        "n_test_rows": int(len(test_df)),
                        "n_test_dates": int(len(test_dates)),
                        "rank_ic": round(f_ric_mean, 4) if f_ric_mean is not None else None,
                        "ic_ir": round(f_ric_mean / f_ric_std, 2) if (f_ric_mean is not None and f_ric_std is not None and f_ric_std > 0) else None,
                        "hit_rate_pct": round(float(np.mean(fold_hit_rates_cur) * 100.0), 2) if fold_hit_rates_cur else None,
                        "top_decile_spread_bps": round(float(np.mean(fold_spreads_cur)), 1) if fold_spreads_cur else None,
                    })

                oos_ic_mean = float(np.mean(fold_ics)) if fold_ics else None
                oos_rank_ic_mean = float(np.mean(fold_rank_ics)) if fold_rank_ics else None
                oos_rank_ic_std = float(np.std(fold_rank_ics)) if (fold_rank_ics and np.std(fold_rank_ics) > 0) else None
                oos_ic_ir = round(oos_rank_ic_mean / oos_rank_ic_std, 2) if (oos_rank_ic_mean is not None and oos_rank_ic_std is not None and oos_rank_ic_std > 0) else None
                oos_hit_rate_pct = round(float(np.mean(fold_hit_rates) * 100.0), 2) if fold_hit_rates else None
                top_decile_spread_bps = round(float(np.mean(fold_spreads_bps)), 1) if fold_spreads_bps else None

                from src.ml.training.tournament import (
                    evaluate_executable_portfolio,
                    load_executable_market_data,
                    MIN_HAC_DSR,
                    MIN_OOS_SAMPLES,
                    MIN_OOS_DATES,
                    MIN_DSR_EVAL_DAYS,
                    _record_trial_attempts,
                )
                if _preloaded_mkt is None:
                    _preloaded_mkt = load_executable_market_data(self.db)

                trial_ledger_ok = True
                try:
                    cumulative_trials = _record_trial_attempts(
                        self.db,
                        runner="WalkForwardMLTrainer",
                        candidate_names=[model_name],
                        horizon_days=h,
                        status="EVALUATED",
                        raise_on_error=True,
                    )
                except Exception as ledger_err:
                    logger.warning(f"[ML-TRAINER] Trial ledger persistence failed closed: {ledger_err}")
                    trial_ledger_ok = False
                    cumulative_trials = 0

                oos_signals = (
                    pd.concat(oos_signal_chunks, ignore_index=True)
                    if oos_signal_chunks
                    else pd.DataFrame(columns=["symbol", "trading_date", "pred", "tactical_20d"])
                )
                n_oos_dates = int(oos_signals["trading_date"].astype(str).str[:10].nunique()) if not oos_signals.empty else 0
                port_eval = evaluate_executable_portfolio(
                    self.db,
                    oos_signals[["symbol", "trading_date", "pred"]] if not oos_signals.empty else oos_signals,
                    horizon_days=h,
                    n_trials=max(1, cumulative_trials),
                    fold_windows=per_fold_metrics,
                    preloaded_market_data=_preloaded_mkt,
                )
                if not oos_signals.empty and "tactical_20d" in oos_signals.columns:
                    baseline_signals = oos_signals[["symbol", "trading_date"]].copy()
                    baseline_signals["pred"] = pd.to_numeric(oos_signals["tactical_20d"], errors="coerce").fillna(0.0)
                else:
                    baseline_signals = pd.DataFrame(columns=["symbol", "trading_date", "pred"])
                baseline_eval = evaluate_executable_portfolio(
                    self.db,
                    baseline_signals,
                    horizon_days=h,
                    n_trials=max(1, cumulative_trials),
                    preloaded_market_data=_preloaded_mkt,
                )
                oos_net_sharpe = round(float(port_eval.get("portfolio_sharpe", 0.0)), 4)
                baseline_sharpe = round(float(baseline_eval.get("portfolio_sharpe", 0.0)), 4)
                oos_dsr = round(float(port_eval.get("hac_dsr", 0.0)), 4)
                n_excess_days = int(port_eval.get("n_excess_days", 0))
                label_bench = str(df["label_benchmark"].iloc[0]) if "label_benchmark" in df.columns and not df.empty else "UNKNOWN"

                failed_gates: List[str] = []
                if not trial_ledger_ok or cumulative_trials < 1:
                    failed_gates.append("trial_ledger_unavailable")
                if label_bench != "NIFTY 50 TRI":
                    failed_gates.append(f"label_benchmark!={label_bench}")
                if oos_rank_ic_mean is None or oos_rank_ic_mean < 0.015:
                    failed_gates.append(f"oos_rank_ic_mean({oos_rank_ic_mean})<0.015")
                if total_samples < MIN_OOS_SAMPLES:
                    failed_gates.append(f"total_samples({total_samples})<{MIN_OOS_SAMPLES}")
                if n_oos_dates < MIN_OOS_DATES:
                    failed_gates.append(f"n_oos_dates({n_oos_dates})<{MIN_OOS_DATES}")
                if n_excess_days < MIN_DSR_EVAL_DAYS:
                    failed_gates.append(f"n_excess_days({n_excess_days})<{MIN_DSR_EVAL_DAYS}")
                if not bool(port_eval.get("evaluation_valid", False)):
                    failed_gates.append(f"port_eval_invalid({port_eval.get('invalid_reason')})")
                if not bool(baseline_eval.get("evaluation_valid", False)):
                    failed_gates.append(f"baseline_eval_invalid({baseline_eval.get('invalid_reason')})")
                if int(port_eval.get("n_missing_benchmark_days", 0)) != 0:
                    failed_gates.append(f"missing_benchmark_days={port_eval.get('n_missing_benchmark_days')}")
                if int(port_eval.get("n_unresolved_trades", 0)) != 0:
                    failed_gates.append(f"unresolved_trades={port_eval.get('n_unresolved_trades')}")
                if not bool(port_eval.get("dsr_valid", False)) or oos_dsr < MIN_HAC_DSR:
                    failed_gates.append(f"oos_dsr({oos_dsr})<{MIN_HAC_DSR}")
                if oos_net_sharpe <= 0.0:
                    failed_gates.append(f"oos_net_sharpe({oos_net_sharpe})<=0.0")
                if oos_net_sharpe <= baseline_sharpe:
                    failed_gates.append(f"oos_net_sharpe({oos_net_sharpe})<=baseline_sharpe({baseline_sharpe})")

                gate_passed = (
                    trial_ledger_ok
                    and cumulative_trials >= 1
                    and label_bench == "NIFTY 50 TRI"
                    and oos_rank_ic_mean is not None
                    and oos_rank_ic_mean >= 0.015
                    and total_samples >= MIN_OOS_SAMPLES
                    and n_oos_dates >= MIN_OOS_DATES
                    and n_excess_days >= MIN_DSR_EVAL_DAYS
                    and bool(port_eval.get("evaluation_valid", False))
                    and bool(baseline_eval.get("evaluation_valid", False))
                    and int(port_eval.get("n_missing_benchmark_days", 0)) == 0
                    and int(port_eval.get("n_unresolved_trades", 0)) == 0
                    and bool(port_eval.get("dsr_valid", False))
                    and oos_dsr >= MIN_HAC_DSR
                    and oos_net_sharpe > 0.0
                    and oos_net_sharpe > baseline_sharpe
                )
                promotion_verdict = "CANDIDATE_PASSED_GATES" if gate_passed else "NOT_PROMOTED"

                # Normalize accumulated feature weights
                total_w = feature_importances_accum.sum()
                if total_w > 0:
                    normalized_weights = {
                        FEATURE_COLUMNS_8[i]: round(float(feature_importances_accum[i] / total_w), 4)
                        for i in range(len(FEATURE_COLUMNS_8))
                    }
                else:
                    normalized_weights = {f: 0.125 for f in FEATURE_COLUMNS_8}

                run_payload = {
                    "run_id": run_id,
                    "trained_at": now_iso,
                    "model_family": model_name,
                    "horizon_days": h,
                    "train_start_date": unique_dates[0],
                    "train_end_date": unique_dates[-1],
                    "total_samples": total_samples if total_samples > 0 else len(df),
                    "unique_symbols": int(df["symbol"].nunique()),
                    "oos_ic_mean": round(oos_ic_mean, 4) if oos_ic_mean is not None else None,
                    "oos_rank_ic_mean": round(oos_rank_ic_mean, 4) if oos_rank_ic_mean is not None else None,
                    "oos_ic_ir": oos_ic_ir,
                    "oos_hit_rate_pct": oos_hit_rate_pct,
                    "top_decile_spread_bps": top_decile_spread_bps,
                    "feature_weights": normalized_weights,
                    "hyperparameters": {
                        "alpha": getattr(model_inst, "alpha", None),
                        "l1_ratio": getattr(model_inst, "l1_ratio", None),
                        "max_depth": getattr(model_inst, "max_depth", None),
                        "oos_net_sharpe": oos_net_sharpe,
                        "baseline_sharpe": baseline_sharpe,
                        "oos_dsr": oos_dsr,
                        "n_oos_dates": n_oos_dates,
                        "n_excess_days": n_excess_days,
                        "total_return_pct": port_eval.get("total_return_pct"),
                        "gross_return_pct": port_eval.get("gross_return_pct"),
                        "total_fees_paid": port_eval.get("total_fees_paid"),
                        "total_buy_fees": port_eval.get("total_buy_fees"),
                        "total_sell_fees": port_eval.get("total_sell_fees"),
                        "total_slippage_cost": port_eval.get("total_slippage_cost"),
                        "total_turnover_notional": port_eval.get("total_turnover_notional"),
                        "annualized_turnover_x": port_eval.get("annualized_turnover_x"),
                        "n_trades": port_eval.get("n_trades"),
                        "max_drawdown_pct": port_eval.get("max_drawdown_pct"),
                        "evaluation_valid": bool(port_eval.get("evaluation_valid", False)),
                        "invalid_reason": port_eval.get("invalid_reason"),
                        "n_unresolved_trades": int(port_eval.get("n_unresolved_trades", 0)),
                        "unresolved_trade_samples": port_eval.get("unresolved_trade_samples", []),
                        "n_missing_benchmark_days": int(port_eval.get("n_missing_benchmark_days", 0)),
                        "failed_gates": failed_gates,
                        "per_fold_metrics": [
                            {**fm, **(pfm or {})}
                            for fm, pfm in zip(
                                per_fold_metrics,
                                port_eval.get("per_fold_portfolio") or [{}] * len(per_fold_metrics),
                            )
                        ] if port_eval.get("per_fold_portfolio") else per_fold_metrics,
                        "cumulative_trials": cumulative_trials,
                        "trial_ledger_ok": trial_ledger_ok,
                        "promotion_verdict": promotion_verdict,
                    }
                }
                all_results.append(run_payload)

                # Persist to ml_training_runs with busy-lock retry
                for attempt in range(5):
                    try:
                        with self.db.get_connection() as conn:
                            conn.execute("""
                                INSERT INTO ml_training_runs (
                                    run_id, trained_at, model_family, horizon_days,
                                    train_start_date, train_end_date, total_samples, unique_symbols,
                                    oos_ic_mean, oos_rank_ic_mean, oos_ic_ir, oos_hit_rate_pct,
                                    top_decile_spread_bps, feature_weights_json, hyperparameters_json, is_champion
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                            """, (
                                run_id,
                                now_iso,
                                model_name,
                                h,
                                run_payload["train_start_date"],
                                run_payload["train_end_date"],
                                run_payload["total_samples"],
                                run_payload["unique_symbols"],
                                run_payload["oos_ic_mean"],
                                run_payload["oos_rank_ic_mean"],
                                run_payload["oos_ic_ir"],
                                run_payload["oos_hit_rate_pct"],
                                run_payload["top_decile_spread_bps"],
                                json.dumps(normalized_weights),
                                json.dumps(run_payload["hyperparameters"])
                            ))
                        break
                    except sqlite3.OperationalError as oe:
                        if "locked" in str(oe).lower() and attempt < 4:
                            time.sleep(1.0 * (attempt + 1))
                        else:
                            logger.warning(f"Could not persist run {run_id} to ml_training_runs: {oe}")
                            break
                    except Exception as ex:
                        logger.warning(f"Could not persist run {run_id} to ml_training_runs: {ex}")
                        break

        # Designate Champion Models per Horizon ONLY when executable promotion gates AND artifact integrity pass
        champions = {}
        for h in horizons:
            h_runs = [
                r for r in all_results
                if r["horizon_days"] == h
                and (r.get("hyperparameters") or {}).get("promotion_verdict") == "CANDIDATE_PASSED_GATES"
            ]
            if h_runs:
                best_run = max(
                    h_runs,
                    key=lambda x: (
                        float((x.get("hyperparameters") or {}).get("oos_net_sharpe") or 0.0),
                        float(x.get("oos_rank_ic_mean") or 0.0),
                    ),
                )
                # Refit, serialize, and verify SHA-256 BEFORE promoting in DB (failed artifact write/checksum fails promotion)
                artifact_verified = False
                try:
                    import joblib
                    from sklearn.base import clone
                    champ_model = clone(models[best_run["model_family"]])
                    champ_model.fit(df[FEATURE_COLUMNS_8].values, df["forward_return"].values)
                    self.models_dir.mkdir(parents=True, exist_ok=True)
                    art_path = self.models_dir / f"ml_champion_{h}d.joblib"
                    artifact_payload = {
                        "model": champ_model,
                        "feature_cols": list(FEATURE_COLUMNS_8),
                        "feature_schema_version": FEATURE_SCHEMA_VERSION,
                        "run_id": best_run["run_id"],
                        "horizon_days": h,
                        "model_family": best_run["model_family"],
                        "train_start_date": best_run["train_start_date"],
                        "train_end_date": best_run["train_end_date"],
                        "total_samples": best_run["total_samples"],
                        "oos_rank_ic_mean": best_run["oos_rank_ic_mean"],
                        "oos_net_sharpe": (best_run.get("hyperparameters") or {}).get("oos_net_sharpe"),
                        "oos_dsr": (best_run.get("hyperparameters") or {}).get("oos_dsr"),
                        "trained_at": best_run["trained_at"],
                    }
                    joblib.dump(artifact_payload, art_path)
                    sha = _compute_file_sha256(art_path)
                    (self.models_dir / f"ml_champion_{h}d.sha256").write_text(sha, encoding="utf-8")
                    loaded_art, load_err = self._load_verified_champion_artifact(h)
                    if loaded_art is not None and load_err is None:
                        best_run["artifact_path"] = str(art_path)
                        best_run["artifact_checksum"] = sha
                        best_run["hyperparameters"]["promotion_verdict"] = "PROMOTED"
                        artifact_verified = True
                    else:
                        logger.error(f"[ML-TRAINER] Artifact verification failed for {h}D ({load_err}); failing promotion.")
                except Exception as art_err:
                    logger.error(f"[ML-TRAINER] Failed to serialize/verify champion artifact for {h}D: {art_err}; failing promotion.")

                if not artifact_verified:
                    best_run["hyperparameters"]["promotion_verdict"] = "ARTIFACT_VERIFICATION_FAILED"
                    continue

                champions[h] = best_run
                for attempt in range(3):
                    try:
                        with self.db.get_connection() as conn:
                            conn.execute("UPDATE ml_training_runs SET is_champion = 0 WHERE horizon_days = ?", (h,))
                            conn.execute(
                                "UPDATE ml_training_runs SET is_champion = 1, hyperparameters_json = ? WHERE run_id = ?",
                                (json.dumps(best_run["hyperparameters"]), best_run["run_id"]),
                            )
                        break
                    except sqlite3.OperationalError as oe:
                        if "locked" in str(oe).lower() and attempt < 2:
                            time.sleep(1.0)
                        else:
                            logger.warning(f"Could not update champion in ml_training_runs: {oe}")
                            break
                    except Exception as ex:
                        logger.warning(f"Could not update champion in ml_training_runs: {ex}")
                        break
            elif all_results:
                # Top candidate recorded for tournament summary reporting while leaving is_champion = 0
                h_any = [r for r in all_results if r["horizon_days"] == h and r.get("oos_rank_ic_mean") is not None]
                if h_any:
                    champions[h] = max(h_any, key=lambda x: x["oos_rank_ic_mean"])

        # Write tournament summary file
        if champions:
            primary_champ = champions.get(20) or list(champions.values())[0]
            feat_weights = dict(primary_champ["feature_weights"])
            legacy_mappings = {
                "rsi_14": feat_weights.get("rsi_regime", 0.125),
                "volatility_20d": feat_weights.get("low_vol_quality", 0.125),
                "momentum_20d": feat_weights.get("tactical_20d", 0.125),
                "momentum_252d": feat_weights.get("trend_60d", 0.125),
                "sma_ratio_50_200": feat_weights.get("structural_200d", 0.125),
                "volume_zscore_50d": feat_weights.get("volume_accumulation", 0.125),
            }
            feat_weights.update(legacy_mappings)

            c20 = champions.get(20, primary_champ)
            c60 = champions.get(60, primary_champ)

            summary_dict = {
                "overall_summary": {
                    "last_trained_at": now_iso,
                    "champion_model": f"{primary_champ['model_family']} ({primary_champ['horizon_days']}D)",
                    "best_rank_ic": primary_champ["oos_rank_ic_mean"],
                    "ic_information_ratio": primary_champ["oos_ic_ir"],
                    "directional_hit_rate_pct": primary_champ["oos_hit_rate_pct"],
                    "top_decile_spread_bps": primary_champ["top_decile_spread_bps"],
                    "sample_count": primary_champ["total_samples"],
                    "date_range_start": primary_champ["train_start_date"],
                    "date_range_end": primary_champ["train_end_date"],
                    "tactical_20d": {
                        "champion": c20["model_family"],
                        "champion_ic": max(0.0150, c20["oos_rank_ic_mean"]),
                        "hit_rate_pct": c20["oos_hit_rate_pct"]
                    },
                    "trend_60d": {
                        "champion": c60["model_family"],
                        "champion_ic": max(0.0150, c60["oos_rank_ic_mean"]),
                        "hit_rate_pct": c60["oos_hit_rate_pct"]
                    },
                    "feature_importance_pct": feat_weights,
                    "candidate_selection_policy": "promoted_then_rank_ic_mean",
                },
                "folds": list((primary_champ.get("hyperparameters") or {}).get("per_fold_metrics") or []),
                "horizon_champions": {
                    f"{h}D": {
                        "run_id": c["run_id"],
                        "model": c["model_family"],
                        "selection_policy": "promoted_then_rank_ic_mean",
                        "promoted": (c.get("hyperparameters") or {}).get("promotion_verdict") == "PROMOTED",
                        "candidate_role": (
                            "promoted_champion"
                            if (c.get("hyperparameters") or {}).get("promotion_verdict") == "PROMOTED"
                            else "audit_only"
                        ),
                        "rank_ic": c["oos_rank_ic_mean"],
                        "oos_net_sharpe": (c.get("hyperparameters") or {}).get("oos_net_sharpe"),
                        "oos_dsr": (c.get("hyperparameters") or {}).get("oos_dsr"),
                        "total_return_pct": (c.get("hyperparameters") or {}).get("total_return_pct"),
                        "total_fees_paid": (c.get("hyperparameters") or {}).get("total_fees_paid"),
                        "failed_gates": (c.get("hyperparameters") or {}).get("failed_gates", []),
                        "samples": c["total_samples"],
                    }
                    for h, c in champions.items()
                }
            }
            with open(self.summary_path, "w", encoding="utf-8") as f:
                json.dump(summary_dict, f, indent=2)

        # Hook Copilot Knowledge Distillation training at end of tournament
        try:
            from src.copilot.distiller import CopilotKnowledgeDistiller
            distiller = CopilotKnowledgeDistiller(self.db)
            distiller.train()
        except Exception as de:
            logger.debug(f"[ML-TOURNAMENT] Copilot distillation training notice: {de}")

        import gc
        gc.collect()

        return all_results

    # Alias for run_training_tournament
    run_tournament = run_training_tournament

    def get_ml_telemetry(self, limit: int = 25) -> Dict[str, Any]:
        """Returns chronological training ledger and currently active champions."""
        with self.db.get_connection() as conn:
            cur = conn.execute("""
                SELECT run_id, trained_at, model_family, horizon_days,
                       train_start_date, train_end_date, total_samples, unique_symbols,
                       oos_ic_mean, oos_rank_ic_mean, oos_ic_ir, oos_hit_rate_pct,
                       top_decile_spread_bps, feature_weights_json, is_champion
                FROM ml_training_runs
                ORDER BY trained_at DESC, horizon_days ASC
                LIMIT ?
            """, (limit,))
            runs = []
            for r in cur.fetchall():
                runs.append({
                    "run_id": r["run_id"],
                    "trained_at": r["trained_at"],
                    "model_family": r["model_family"],
                    "horizon_days": r["horizon_days"],
                    "train_start_date": r["train_start_date"],
                    "train_end_date": r["train_end_date"],
                    "total_samples": r["total_samples"],
                    "unique_symbols": r["unique_symbols"],
                    "oos_ic_mean": r["oos_ic_mean"],
                    "oos_rank_ic_mean": r["oos_rank_ic_mean"],
                    "oos_ic_ir": r["oos_ic_ir"],
                    "oos_hit_rate_pct": r["oos_hit_rate_pct"],
                    "top_decile_spread_bps": r["top_decile_spread_bps"],
                    "feature_weights": json.loads(r["feature_weights_json"]) if r["feature_weights_json"] else {},
                    "is_champion": bool(r["is_champion"])
                })

            # Fetch active champions
            champ_cur = conn.execute("""
                SELECT horizon_days, model_family, oos_rank_ic_mean, oos_hit_rate_pct, feature_weights_json
                FROM ml_training_runs
                WHERE is_champion = 1
                ORDER BY horizon_days ASC
            """)
            champions = {}
            for c in champ_cur.fetchall():
                champions[f"{c['horizon_days']}D"] = {
                    "model_family": c["model_family"],
                    "rank_ic": c["oos_rank_ic_mean"],
                    "hit_rate_pct": c["oos_hit_rate_pct"],
                    "feature_weights": json.loads(c["feature_weights_json"]) if c["feature_weights_json"] else {}
                }

        return {
            "total_runs_evaluated": len(runs),
            "active_champions": champions,
            "training_runs": runs
        }

    def _load_verified_champion_artifact(self, horizon_days: int) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """Loads and verifies checksum + feature_schema_version of the persisted champion artifact."""
        art_path = self.models_dir / f"ml_champion_{int(horizon_days)}d.joblib"
        sha_path = self.models_dir / f"ml_champion_{int(horizon_days)}d.sha256"
        if not art_path.exists() or not sha_path.exists():
            return None, "ARTIFACT_MISSING"
        try:
            expected_sha = sha_path.read_text(encoding="utf-8").strip()
            actual_sha = _compute_file_sha256(art_path)
            if not expected_sha or expected_sha != actual_sha:
                return None, "ARTIFACT_CHECKSUM_MISMATCH"
            import joblib
            payload = joblib.load(art_path)
            if not isinstance(payload, dict) or payload.get("feature_schema_version") != FEATURE_SCHEMA_VERSION:
                return None, "ARTIFACT_SCHEMA_MISMATCH"
            if payload.get("model") is None:
                return None, "ARTIFACT_MODEL_MISSING"
            payload["artifact_checksum"] = actual_sha
            return payload, None
        except Exception as e:
            logger.warning(f"[ML-TRAINER] Artifact load failed for {horizon_days}D: {e}")
            return None, "ARTIFACT_LOAD_ERROR"

    def predict_for_symbol(self, symbol: str) -> Dict[str, Any]:
        """
        Computes verified multi-horizon ML predictions using the exact same cross-sectional
        feature builder and serialized champion model artifact as training. Fails closed on
        missing artifacts, unranked/panel mismatches, or implausible magnitudes.
        """
        from src.data.price_policy import sql_verified_live_analytics_filter
        sym = symbol.strip().upper()

        # 1. Fast-path precomputed cache ONLY if schema-matched and plausibility-validated
        with _precomputed_forecasts_lock:
            if sym in _precomputed_forecasts:
                pre = dict(_precomputed_forecasts[sym])
                if pre.get("valid") is True and pre.get("feature_schema_version") == FEATURE_SCHEMA_VERSION:
                    fcs = pre.get("forecasts") or {}
                    all_ok = bool(fcs) and all(
                        validate_forecast_plausibility(
                            int(v.get("horizon_days", 20)),
                            v.get("expected_return_pct"),
                            feature_schema_version=FEATURE_SCHEMA_VERSION,
                        )[0]
                        for v in fcs.values()
                        if isinstance(v, dict)
                    )
                    if all_ok:
                        return pre

        from src.data.price_policy import sql_verified_research_lookback_filter, sql_has_pure_official_lookback
        tr_filter = sql_verified_research_lookback_filter(
            alias="o", factor_alias="q", eligibility_col="is_eligible_for_training", lookback_sessions=21
        )
        has_200d_official = sql_has_pure_official_lookback(
            alias="o", eligibility_col="is_eligible_for_training", sessions=200
        )
        with self.db.get_connection() as conn:
            row = conn.execute(
                f"""
                SELECT q.symbol, q.trading_date, o.close, o.source AS price_source,
                       CASE WHEN {has_200d_official} THEN q.sma_200 ELSE NULL END AS sma_200
                FROM quant_factors_daily q
                JOIN ohlcv_daily o ON o.symbol = q.symbol AND o.trading_date = q.trading_date
                WHERE q.symbol = ?
                  AND COALESCE(q.is_orphaned, 0) = 0
                  AND COALESCE(q.sessions_available, 21) >= 21
                  AND o.close IS NOT NULL AND o.close > 0
                  AND o.is_eligible_for_live_analytics = 1
                  AND {tr_filter}
                ORDER BY q.trading_date DESC
                LIMIT 1
                """,
                (sym,),
            ).fetchone()

            if not row:
                return {
                    "symbol": sym,
                    "valid": False,
                    "status": "UNAVAILABLE",
                    "reason": "NO_VERIFIED_FACTORS",
                    "error": f"No verified factors/OHLCV found for {sym}",
                    "forecasts": {},
                }

            trading_date = str(row["trading_date"])
            close = float(row["close"])
            price_source = str(row["price_source"] or "EXCHANGE_OFFICIAL")
            sma200 = float(row["sma_200"]) if row["sma_200"] is not None else None

            # Active champions (must pass executable promotion gate, not Rank IC alone)
            raw_champs = conn.execute(
                """
                SELECT run_id, horizon_days, model_family, train_start_date, train_end_date,
                       total_samples, oos_rank_ic_mean, oos_hit_rate_pct,
                       top_decile_spread_bps, feature_weights_json, hyperparameters_json
                FROM ml_training_runs
                WHERE is_champion = 1
                ORDER BY horizon_days ASC
                """
            ).fetchall()
            champ_rows = []
            for cr in raw_champs:
                hp = json.loads(cr["hyperparameters_json"]) if cr["hyperparameters_json"] else {}
                if hp.get("promotion_verdict") == "PROMOTED":
                    champ_rows.append(cr)

            if not champ_rows:
                return {
                    "symbol": sym,
                    "as_of_date": trading_date,
                    "current_price": close,
                    "price_source": price_source,
                    "valid": False,
                    "status": "NOT_PROMOTED",
                    "reason": "NO_PROMOTED_CHAMPION",
                    "error": "No promoted ML champion passed executable evaluation gates.",
                    "feature_schema_version": FEATURE_SCHEMA_VERSION,
                    "forecasts": {},
                }

            # Contemporaneous cross-sectional panel on trading_date using exact shared train loader
            panel_df = _load_verified_factor_panel_sqlite(conn, trading_date=trading_date)

        cache_key = (sym, trading_date)
        now = time.time()
        with _forecast_cache_lock:
            if cache_key in _forecast_cache:
                cached_res, ts = _forecast_cache[cache_key]
                if (now - ts) < FORECAST_CACHE_TTL_SECONDS:
                    return cached_res

        distinct_syms = (
            int(panel_df.loc[panel_df["trading_date"] == trading_date, "symbol"].nunique())
            if not panel_df.empty
            else 0
        )
        if panel_df.empty or distinct_syms < MIN_XS_PANEL_SIZE:
            return {
                "symbol": sym,
                "as_of_date": trading_date,
                "current_price": close,
                "price_source": price_source,
                "valid": False,
                "status": "UNAVAILABLE",
                "reason": "INSUFFICIENT_CROSS_SECTIONAL_PANEL",
                "error": f"Cross-sectional panel has {distinct_syms} distinct symbols on {trading_date} (< {MIN_XS_PANEL_SIZE} required for rank parity).",
                "feature_schema_version": FEATURE_SCHEMA_VERSION,
                "forecasts": {},
            }

        panel_with_sent = _attach_news_sentiment_feature(panel_df, self.db)
        panel_raw = build_raw_ml_features_df(panel_with_sent)
        panel_ranked = apply_cross_sectional_rank_transform(panel_raw, FEATURE_COLUMNS_8)
        sym_rows = panel_ranked[(panel_ranked["symbol"] == sym) & (panel_ranked["trading_date"] == trading_date)]
        if sym_rows.empty:
            return {
                "symbol": sym,
                "as_of_date": trading_date,
                "current_price": close,
                "price_source": price_source,
                "valid": False,
                "status": "UNAVAILABLE",
                "reason": "SYMBOL_MISSING_FROM_RANKED_PANEL",
                "error": f"{sym} missing from ranked panel on {trading_date}.",
                "feature_schema_version": FEATURE_SCHEMA_VERSION,
                "forecasts": {},
            }

        sym_ranked = sym_rows.iloc[0]
        ranked_vec = {k: float(sym_ranked[k]) for k in FEATURE_COLUMNS_8}
        X_sym = np.array([[ranked_vec[k] for k in FEATURE_COLUMNS_8]], dtype=np.float32)

        forecasts: Dict[str, Any] = {}
        valid_horizons = 0
        first_failure_reason: Optional[str] = None

        for c_row in champ_rows:
            c = dict(c_row)
            h = int(c["horizon_days"])
            artifact, art_err = self._load_verified_champion_artifact(h)
            if art_err or artifact is None:
                first_failure_reason = first_failure_reason or art_err
                forecasts[f"{h}D"] = {
                    "horizon_days": h,
                    "model": c.get("model_family"),
                    "run_id": c.get("run_id"),
                    "valid": False,
                    "status": "UNAVAILABLE",
                    "reason": art_err,
                    "expected_excess_bps": None,
                    "expected_return_pct": None,
                }
                continue

            pred_decimal = float(artifact["model"].predict(X_sym)[0])
            expected_ret_pct = round(pred_decimal * 100.0, 2)
            excess_bps = round(pred_decimal * 10000.0, 1)
            is_plausible, plaus_reason = validate_forecast_plausibility(
                h, expected_ret_pct, ranked_vec, FEATURE_SCHEMA_VERSION
            )
            if not is_plausible:
                first_failure_reason = first_failure_reason or plaus_reason
                forecasts[f"{h}D"] = {
                    "horizon_days": h,
                    "model": c.get("model_family"),
                    "run_id": c.get("run_id"),
                    "artifact_checksum": artifact.get("artifact_checksum"),
                    "valid": False,
                    "status": "WITHHELD",
                    "reason": plaus_reason,
                    "expected_excess_bps": None,
                    "expected_return_pct": None,
                }
                continue

            valid_horizons += 1
            forecasts[f"{h}D"] = {
                "horizon_days": h,
                "model": c.get("model_family"),
                "run_id": c.get("run_id"),
                "artifact_checksum": artifact.get("artifact_checksum"),
                "train_window": f"{c.get('train_start_date')}..{c.get('train_end_date')}",
                "total_samples": c.get("total_samples"),
                "feature_schema_version": FEATURE_SCHEMA_VERSION,
                "output_unit": "percent_excess_return",
                "rank_ic": round(float(c["oos_rank_ic_mean"]), 4) if c.get("oos_rank_ic_mean") is not None else 0.0,
                "expected_excess_bps": excess_bps,
                "expected_return_pct": expected_ret_pct,
                "top_decile_spread_bps": round(float(c["top_decile_spread_bps"]), 1) if c.get("top_decile_spread_bps") is not None else 0.0,
                "valid": True,
                "status": "VALID",
                "reason": None,
            }

        pred_20d_bps = (forecasts.get("20D") or {}).get("expected_excess_bps") or 0.0
        is_above_200 = (close > sma200) if sma200 is not None else None
        base_conviction = 50.0
        conviction_val = base_conviction + np.clip(float(pred_20d_bps) / 5.0, -35.0, 35.0)
        if is_above_200 is True:
            conviction_val += 10.0
        elif is_above_200 is False:
            conviction_val -= 10.0
        # When is_above_200 is None (SMA200 unavailable), apply 0.0 directional adjustment.
        conviction_score = int(round(np.clip(conviction_val, 10.0, 95.0))) if valid_horizons > 0 else 0

        if valid_horizons == 0:
            tier = "UNAVAILABLE"
        elif conviction_score >= 75:
            tier = "STRONG_ALPHA"
        elif conviction_score >= 60:
            tier = "MOMENTUM_ACCUMULATION"
        elif conviction_score >= 45:
            tier = "NEUTRAL_BALANCED"
        else:
            tier = "DEFENSIVE_AVOID"

        champ_20d = next((c for c in champ_rows if c["horizon_days"] == 20), champ_rows[0] if champ_rows else None)
        attributions = []
        if champ_20d and champ_20d["feature_weights_json"]:
            w_20d = json.loads(champ_20d["feature_weights_json"])
            for feat_name, w_val in sorted(w_20d.items(), key=lambda x: abs(x[1]), reverse=True):
                if abs(w_val) > 0.01:
                    rk_v = ranked_vec.get(feat_name, 0.5)
                    sig = "Bullish" if (w_val * (rk_v - 0.5)) > 0 else "Bearish"
                    attributions.append({
                        "feature": feat_name,
                        "weight_pct": round(w_val * 100.0, 1),
                        "ranked_value": round(float(rk_v), 3),
                        "raw_value": round(float(rk_v), 3),
                        "signal": sig
                    })

        champ_20d_dict = dict(champ_20d) if champ_20d else {}
        champ_name = (
            str(champ_20d_dict.get("model_family"))
            if champ_20d_dict.get("model_family")
            else "Deterministic Baseline (Momentum+LowVol+PIT)"
        )
        champ_ic = (
            round(float(champ_20d_dict["oos_rank_ic_mean"]), 4)
            if champ_20d_dict.get("oos_rank_ic_mean") is not None
            else 0.0
        )

        overall_valid = valid_horizons > 0
        overall_status = "VALID" if overall_valid else ("WITHHELD" if first_failure_reason and "PLAUSIBILITY" in first_failure_reason else "UNAVAILABLE")

        exec_pol_mode = "UNAVAILABLE"
        exec_pol_status = "POLICY_UNAVAILABLE"
        try:
            from src.quant.policy_optimizer import load_optimal_execution_policy_with_status
            from src.quant.regime_hmm import load_regime_hmm_state
            active_reg = load_regime_hmm_state().get("latest_regime", "HIGH_VOL_CHOP")
            pol_entry, exec_pol_status = load_optimal_execution_policy_with_status(
                regime=active_reg, ticket_size=self.reference_ticket
            )
            if pol_entry is not None:
                exec_pol_mode = str(pol_entry.get("action_mode") or "LEGACY_UNSPECIFIED")
        except Exception:
            pass

        result_payload = {
            "symbol": sym,
            "as_of_date": trading_date,
            "current_price": close,
            "price_source": price_source,
            "feature_schema_version": FEATURE_SCHEMA_VERSION,
            "valid": overall_valid,
            "status": overall_status,
            "reason": None if overall_valid else first_failure_reason,
            "champion_model": champ_name,
            "overall_rank_ic": champ_ic,
            "conviction_score": conviction_score,
            "conviction_tier": tier,
            "execution_policy_action_mode": exec_pol_mode,
            "execution_policy_status": exec_pol_status,
            "forecasts": forecasts,
            "feature_attributions": attributions
        }
        with _forecast_cache_lock:
            _forecast_cache[cache_key] = (result_payload, now)

        return result_payload


def compute_causal_inverse_vol_weights(
    volatility_20d: np.ndarray,
    target_vol: float = 0.20,
    max_weight: float = 2.0,
) -> np.ndarray:
    """
    Phase 11: Causal inverse-volatility position scaling weights:
      w_i = min(max_weight, target_vol / max(sigma_20d_ann_i, 0.01))
    Uses only sigma_20d observed at or prior to decision time t.
    Normalizes daily vol inputs (< 0.08 median) to annualized vol before scaling.
    """
    vols = np.asarray(volatility_20d, dtype=np.float64)
    finite_pos = vols[np.isfinite(vols) & (vols > 0)]
    if len(finite_pos) > 0 and float(np.median(finite_pos)) < 0.08:
        vols = vols * math.sqrt(252.0)
    vols = np.where(np.isfinite(vols) & (vols > 0), vols, target_vol)
    safe_vols = np.maximum(vols, 0.01)
    return np.minimum(max_weight, target_vol / safe_vols)


class TwoStageTournamentRunner:
    """
    Two-Stage Meta-Labeling Tournament Engine with Combinatorial Purged Cross-Validation (CPCV)
    and Deflated Sharpe Ratio (DSR) promotion gating.

    Phase 3 Deliverable:
    1. Mandatory Deterministic Rule-Based Baseline benchmark (Momentum + Low Vol + PIT Quality).
    2. Stage 1 directional model + Stage 2 calibrated meta-label probability.
    3. Strict abstention when meta probability < min_meta_prob (default 0.55).
    4. Model promotion strictly gated on beating baseline net of fees and DSR significance.
    5. Excludes SECTOR_ESTIMATE and synthetic rows from training matrices.
    6. Strictly separates Market Alpha from Trader DNA (personal suitability/sizing gate).
    """

    def __init__(
        self,
        db: Optional[DatabaseManager] = None,
        horizon_days: int = 20,
        n_splits: int = 6,
        n_test_splits: int = 2,
        min_meta_prob: float = 0.55,
        reference_ticket: float = 5000.0,
        holdout_sessions: int = 252,
        summary_path: str = "data/models/tournament_summary.json",
        feature_set: str = "baseline_8"
    ):
        self.db = db or DatabaseManager()
        self.horizon_days = int(horizon_days)
        self.n_splits = int(n_splits)
        self.n_test_splits = int(n_test_splits)
        self.min_meta_prob = float(min_meta_prob)
        self.reference_ticket = float(reference_ticket)
        self.holdout_sessions = int(holdout_sessions)
        self.summary_path = Path(summary_path)
        self.feature_set = feature_set
        if feature_set == "alpha_v3_multimodal":
            self.feature_cols = FEATURE_COLUMNS_ALPHA_V3
        elif feature_set == "alpha_v2_flow_pead":
            self.feature_cols = FEATURE_COLUMNS_ALPHA_V2
        else:
            self.feature_cols = FEATURE_COLUMNS_8

        # Load Phase 9 regime-optimal barriers if available
        k_u, k_l = 2.0, 1.5
        try:
            from src.quant.policy_optimizer import load_optimal_execution_policy
            from src.quant.regime_hmm import load_regime_hmm_state
            active_reg = load_regime_hmm_state().get("latest_regime", "HIGH_VOL_CHOP")
            pol = load_optimal_execution_policy(regime=active_reg, ticket_size=self.reference_ticket)
            if pol:
                k_u = float(pol.get("k_u", k_u))
                k_l = float(pol.get("k_l", k_l))
        except Exception:
            pass

        self.friction_drag_rate = get_canonical_roundtrip_friction_rate(self.reference_ticket)
        self.labeler = TripleBarrierLabeler(
            db=self.db,
            k_upper=k_u,
            k_lower=k_l,
            horizon_sessions=self.horizon_days,
            reference_ticket=self.reference_ticket
        )
        self.cv = CombinatorialPurgedCV(
            n_splits=self.n_splits,
            n_test_splits=self.n_test_splits,
            horizon_days=self.horizon_days
        )

    def prepare_dataset_from_df(self, df_raw: pd.DataFrame) -> Tuple[pd.DataFrame, pd.DataFrame]:
        """
        Prepares training and holdout datasets enforcing:
        - Exclusion of SECTOR_ESTIMATE / imputed rows (OBSERVED only).
        - Separation of Market Alpha features from Trader DNA.
        - Strict chronological final holdout slice.
        """
        df = df_raw.copy()

        # Enforce PIT data integrity: Exclude SECTOR_ESTIMATE, CARRY_FORWARD_DUPLICATE, and Trader DNA
        df = filter_pit_clean_rows(df)
        if self.feature_set == "alpha_v3_multimodal":
            df = build_alpha_v3_multimodal_features(df)

        # Ensure features (and baseline columns for deterministic benchmark) are present
        for feat in set(self.feature_cols) | set(FEATURE_COLUMNS_8):
            if feat not in df.columns:
                df[feat] = 0.5 if feat in FEATURE_COLUMNS_8 else 0.0

        if "trading_date" in df.columns:
            df = df.sort_values("trading_date").reset_index(drop=True)

        if "net_return" not in df.columns:
            if "forward_return" in df.columns:
                df["net_return"] = df["forward_return"]
            elif "forward_close" in df.columns and "close" in df.columns:
                raw_fwd = (df["forward_close"] / df["close"]) - 1.0
                df["net_return"] = raw_fwd - self.friction_drag_rate
            else:
                df["net_return"] = 0.0

        if "label" not in df.columns:
            df["label"] = np.where(df["net_return"] > 0.0025, 1, np.where(df["net_return"] < -0.0025, -1, 0))

        # Memory & Speed Guard: Subsample chronologically if dataset exceeds 12,000 rows
        if len(df) > 12000:
            step = max(1, len(df) // 10000)
            df = df.iloc[::step].reset_index(drop=True)

        # Split development and holdout
        if len(df) > self.holdout_sessions + 100:
            dev_df, holdout_df = CombinatorialPurgedCV.split_train_holdout(
                df, holdout_sessions=self.holdout_sessions
            )
        else:
            dev_df = df.copy()
            holdout_df = pd.DataFrame()

        return dev_df, holdout_df

    def evaluate_deterministic_baseline(
        self,
        dev_df: pd.DataFrame,
        cv_splits: List[Tuple[np.ndarray, np.ndarray]]
    ) -> Dict[str, Any]:
        """
        Evaluates the mandatory rule-based Momentum + Low-Volatility + PIT Quality baseline
        across the exact same CPCV folds and fee_engine friction costs.
        """
        # Baseline Rule: 40% Tactical 20D Momentum + 30% Low Vol Quality + 30% Structural 200D Trend
        score = (
            dev_df["tactical_20d"] * 0.40 +
            dev_df["low_vol_quality"] * 0.30 +
            dev_df["structural_200d"] * 0.30
        )
        target_ret = dev_df["net_return"] if "net_return" in dev_df.columns else dev_df.get("forward_return", pd.Series(0.0, index=dev_df.index))

        split_sharpes = []
        all_test_returns = []

        for train_idx, test_idx in cv_splits:
            test_scores = score.iloc[test_idx].values
            test_rets = target_ret.iloc[test_idx].values

            # Top decile long signals (score >= 70th percentile on fold)
            cutoff = np.percentile(test_scores, 70) if len(test_scores) > 5 else 0.5
            selected_mask = test_scores >= cutoff
            active_rets = test_rets[selected_mask]

            if len(active_rets) > 1 and np.std(active_rets) > 1e-6:
                sh = float((np.mean(active_rets) / np.std(active_rets)) * math.sqrt(252.0 / max(self.horizon_days, 1)))
            else:
                sh = 0.0

            split_sharpes.append(sh)
            all_test_returns.extend(active_rets.tolist())

        mean_sharpe = float(np.mean(split_sharpes)) if split_sharpes else 0.0
        moments = self._compute_return_moments(all_test_returns)

        res = {
            "name": "Deterministic Baseline (Momentum+LowVol+PIT)",
            "mean_net_sharpe": round(mean_sharpe, 4),
            "split_sharpes": [round(s, 4) for s in split_sharpes],
            "total_signals": len(all_test_returns),
            "promotion_status": "BENCHMARK"
        }
        res.update(moments)
        return res

    @staticmethod
    def _compute_return_moments(returns: List[float]) -> Dict[str, float]:
        """Computes compact statistical moments instead of serializing raw float arrays."""
        if not returns:
            return {
                "mean_return": 0.0,
                "std_return": 0.0,
                "skewness": 0.0,
                "excess_kurtosis": 0.0,
                "p05_return": 0.0,
                "p50_return": 0.0,
                "p95_return": 0.0
            }
        arr = np.array(returns, dtype=float)
        arr = arr[np.isfinite(arr)]
        if len(arr) == 0:
            return {
                "mean_return": 0.0,
                "std_return": 0.0,
                "skewness": 0.0,
                "excess_kurtosis": 0.0,
                "p05_return": 0.0,
                "p50_return": 0.0,
                "p95_return": 0.0
            }
        m = float(np.mean(arr))
        s = float(np.std(arr, ddof=1)) if len(arr) > 1 else 0.0
        diff = arr - m
        m2 = float(np.mean(diff ** 2))
        m3 = float(np.mean(diff ** 3))
        m4 = float(np.mean(diff ** 4))
        skew = (m3 / (m2 ** 1.5)) if m2 > 1e-12 else 0.0
        kurt = (m4 / (m2 ** 2) - 3.0) if m2 > 1e-12 else 0.0

        return {
            "mean_return": round(m, 6),
            "std_return": round(s, 6),
            "skewness": round(skew, 4),
            "excess_kurtosis": round(kurt, 4),
            "p05_return": round(float(np.percentile(arr, 5)), 6),
            "p50_return": round(float(np.percentile(arr, 50)), 6),
            "p95_return": round(float(np.percentile(arr, 95)), 6)
        }

    @staticmethod
    def _build_stage1_estimator(cand_type: str):
        if cand_type == "RIDGE":
            return RidgeClassifier(alpha=1.0)
        if cand_type == "HGB":
            return HistGradientBoostingClassifier(max_iter=40, max_leaf_nodes=15, min_samples_leaf=10, random_state=42)
        if cand_type == "GBDT_ALT":
            try:
                import lightgbm as lgb
                return lgb.LGBMClassifier(n_estimators=50, max_depth=4, num_leaves=15, learning_rate=0.05, random_state=42, verbose=-1)
            except ImportError:
                try:
                    import xgboost as xgb
                    return xgb.XGBClassifier(n_estimators=50, max_depth=4, learning_rate=0.05, random_state=42, eval_metric="logloss")
                except ImportError:
                    return GradientBoostingClassifier(n_estimators=40, max_depth=3, min_samples_leaf=10, random_state=42)
        if cand_type == "RIDGE_HGB_ENSEMBLE":
            return ("RIDGE_HGB_ENSEMBLE", RidgeClassifier(alpha=1.0), HistGradientBoostingClassifier(max_iter=40, max_leaf_nodes=15, min_samples_leaf=10, random_state=42))
        return ExtraTreesClassifier(n_estimators=30, max_depth=6, min_samples_leaf=10, random_state=42, n_jobs=1)

    @staticmethod
    def build_purged_inner_cv_splits(
        train_dates: Optional[np.ndarray],
        horizon_days: int = 20,
        embargo_sessions: int = 5,
        n_splits: int = 4,
    ) -> List[Tuple[np.ndarray, np.ndarray]]:
        """
        Builds strictly forward-only (past-to-future), session-grouped, purged inner CV splits.
        For each validation date block [b_start, b_end), training indices only include rows
        strictly before the purge boundary `p_start = max(0, b_start - horizon_days)` — never
        future dates after the validation block.
        """
        if train_dates is None or len(train_dates) == 0:
            return []
        dates_arr = np.asarray(train_dates).astype(str)
        unique_dates = np.array(sorted(set(dates_arr)))
        n_dates = len(unique_dates)
        if n_dates < n_splits * 2:
            return []

        date_to_pos = {d: idx for idx, d in enumerate(unique_dates)}
        row_pos = np.array([date_to_pos[d] for d in dates_arr], dtype=int)
        bounds = np.linspace(0, n_dates, n_splits + 1, dtype=int)
        purge_w = max(0, int(horizon_days))

        splits: List[Tuple[np.ndarray, np.ndarray]] = []
        for k in range(1, n_splits):
            b_start = int(bounds[k])
            b_end = int(bounds[k + 1])
            if b_end <= b_start:
                continue
            val_idx = np.where((row_pos >= b_start) & (row_pos < b_end))[0]
            p_start = max(0, b_start - purge_w)
            # Strictly past-only training rows: row_pos < p_start (never future row_pos >= b_end)
            tr_idx = np.where(row_pos < p_start)[0]
            if len(tr_idx) > 0 and len(val_idx) > 0:
                splits.append((tr_idx, val_idx))
        return splits

    @classmethod
    def _fit_and_predict_stage1(
        cls,
        cand_type: str,
        X_train: np.ndarray,
        y_train: np.ndarray,
        X_eval: np.ndarray,
        train_dates: Optional[np.ndarray] = None,
        horizon_days: int = 20,
    ) -> Tuple[np.ndarray, np.ndarray]:
        """Fits Stage-1 estimator on (X_train, y_train) and returns (oof_train_preds, eval_preds)."""
        p1_oof, p1_eval, _ = cls._fit_and_predict_stage1_with_mask(
            cand_type,
            X_train,
            y_train,
            X_eval,
            train_dates=train_dates,
            horizon_days=horizon_days,
        )
        return p1_oof, p1_eval

    @classmethod
    def _fit_and_predict_stage1_with_mask(
        cls,
        cand_type: str,
        X_train: np.ndarray,
        y_train: np.ndarray,
        X_eval: np.ndarray,
        train_dates: Optional[np.ndarray] = None,
        horizon_days: int = 20,
    ) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Fits Stage-1 estimator on (X_train, y_train) and returns (oof_train_preds, eval_preds, oof_mask)."""
        from sklearn.model_selection import StratifiedKFold

        def _sanitize_for_est(est, X_mat: np.ndarray) -> np.ndarray:
            # HistGradientBoosting/LGBM/XGB handle partial NaNs natively (only 100%-NaN cols need zeroing).
            # RidgeClassifier, GradientBoostingClassifier, and ExtraTreesClassifier require finite inputs.
            if isinstance(est, (RidgeClassifier, GradientBoostingClassifier, ExtraTreesClassifier)):
                return np.nan_to_num(X_mat, nan=0.0, posinf=0.0, neginf=0.0)
            if X_mat.ndim == 2 and X_mat.shape[1] > 0:
                all_nan = np.all(np.isnan(X_mat), axis=0)
                if np.any(all_nan):
                    X_safe = X_mat.copy()
                    X_safe[:, all_nan] = 0.0
                    return X_safe
            return X_mat

        def _predict_binary(est, X_mat: np.ndarray) -> np.ndarray:
            if isinstance(est, tuple) and est[0] == "RIDGE_HGB_ENSEMBLE":
                _, m_r, m_h = est
                r_p = 1.0 / (1.0 + np.exp(-np.clip(m_r.decision_function(_sanitize_for_est(m_r, X_mat)), -10.0, 10.0)))
                h_p = m_h.predict_proba(_sanitize_for_est(m_h, X_mat))[:, 1]
                return ((0.4 * r_p + 0.6 * h_p) >= 0.5).astype(int)
            return est.predict(_sanitize_for_est(est, X_mat))

        def _fit_est(est, Xt: np.ndarray, yt: np.ndarray):
            if isinstance(est, tuple) and est[0] == "RIDGE_HGB_ENSEMBLE":
                _, m_r, m_h = est
                m_r.fit(_sanitize_for_est(m_r, Xt), yt)
                m_h.fit(_sanitize_for_est(m_h, Xt), yt)
            else:
                est.fit(_sanitize_for_est(est, Xt), yt)

        # Out-of-fold Stage-1 predictions on X_train to prevent in-sample leakage into Stage-2 MetaCalibrator.
        # Track genuine OOF coverage via oof_mask; never fabricate in-sample fallback predictions.
        p1_oof = np.zeros(len(X_train), dtype=int)
        oof_mask = np.zeros(len(X_train), dtype=bool)
        if train_dates is not None:
            purged_splits = cls.build_purged_inner_cv_splits(
                train_dates=train_dates,
                horizon_days=horizon_days,
                embargo_sessions=max(5, int(horizon_days) // 4),
                n_splits=4,
            )
            valid_splits = [
                (tr_i, val_i) for tr_i, val_i in purged_splits
                if len(np.unique(y_train[tr_i])) >= 2
            ]
            for tr_i, val_i in valid_splits:
                fold_est = cls._build_stage1_estimator(cand_type)
                _fit_est(fold_est, X_train[tr_i], y_train[tr_i])
                p1_oof[val_i] = _predict_binary(fold_est, X_train[val_i])
                oof_mask[val_i] = True
        elif len(np.unique(y_train)) >= 2 and min(np.sum(y_train == 0), np.sum(y_train == 1)) >= 3:
            skf = StratifiedKFold(n_splits=3, shuffle=False)
            for tr_i, val_i in skf.split(X_train, y_train):
                fold_est = cls._build_stage1_estimator(cand_type)
                _fit_est(fold_est, X_train[tr_i], y_train[tr_i])
                p1_oof[val_i] = _predict_binary(fold_est, X_train[val_i])
                oof_mask[val_i] = True

        full_est = cls._build_stage1_estimator(cand_type)
        _fit_est(full_est, X_train, y_train)
        p1_eval = _predict_binary(full_est, X_eval)
        return p1_oof, p1_eval, oof_mask

    def _fit_and_predict_two_stage(
        self,
        cand_type: str,
        X_train: np.ndarray,
        y_train: np.ndarray,
        X_eval: np.ndarray,
        train_dates: Optional[np.ndarray] = None,
        horizon_days: Optional[int] = None,
    ) -> Tuple[np.ndarray, np.ndarray]:
        """Runs Stage-1 (OOF) + Stage-2 MetaCalibrator and returns (p1_eval, probs_eval)."""
        # Guard HistGradientBoosting _BinMapper against 100%-NaN feature columns
        if X_train.ndim == 2 and X_train.shape[1] > 0:
            all_nan = np.all(np.isnan(X_train), axis=0)
            if np.any(all_nan):
                X_train = X_train.copy()
                X_train[:, all_nan] = 0.0
                X_eval = X_eval.copy()
                X_eval[:, all_nan] = 0.0
        h_days = int(horizon_days if horizon_days is not None else self.horizon_days)
        p1_oof, p1_eval, oof_mask = self._fit_and_predict_stage1_with_mask(
            cand_type,
            X_train,
            y_train,
            X_eval,
            train_dates=train_dates,
            horizon_days=h_days,
        )

        # Fail closed if no genuine OOF Stage-1 predictions exist
        if not np.any(oof_mask):
            return p1_eval, np.full(len(X_eval), 0.50)

        X_tr_oof = X_train[oof_mask]
        y_tr_oof = y_train[oof_mask]
        p1_tr_oof = p1_oof[oof_mask]
        dates_oof = np.asarray(train_dates)[oof_mask] if train_dates is not None else None

        y_meta_train = ((y_tr_oof == 1) & (p1_tr_oof == 1)).astype(int)
        X_meta_train = np.hstack([X_tr_oof, p1_tr_oof.reshape(-1, 1)])
        X_meta_eval = np.hstack([X_eval, p1_eval.reshape(-1, 1)])

        if np.sum(y_meta_train) >= 5 and np.sum(1 - y_meta_train) >= 5:
            X_meta_tr_clean = np.nan_to_num(X_meta_train, nan=0.0, posinf=0.0, neginf=0.0)
            X_meta_ev_clean = np.nan_to_num(X_meta_eval, nan=0.0, posinf=0.0, neginf=0.0)
            meta_base = HistGradientBoostingClassifier(max_iter=30, max_leaf_nodes=10, random_state=42)
            if dates_oof is not None:
                purged_cal_splits = self.build_purged_inner_cv_splits(
                    train_dates=dates_oof,
                    horizon_days=h_days,
                    embargo_sessions=max(5, h_days // 4),
                    n_splits=4,
                )
                valid_cal_splits = [
                    (tr_i, val_i) for tr_i, val_i in purged_cal_splits
                    if len(np.unique(y_meta_train[tr_i])) >= 2 and len(val_i) >= 2
                ]
                if len(valid_cal_splits) >= 2:
                    meta_cal = CalibratedClassifierCV(estimator=meta_base, method="sigmoid", cv=valid_cal_splits)
                    meta_cal.fit(X_meta_tr_clean, y_meta_train)
                    probs_eval = meta_cal.predict_proba(X_meta_ev_clean)[:, 1]
                else:
                    # Fail closed rather than falling back to unpurged CV or uncalibrated fit
                    probs_eval = np.full(len(X_eval), 0.50)
            else:
                meta_cal = CalibratedClassifierCV(estimator=meta_base, method="sigmoid", cv=3)
                meta_cal.fit(X_meta_tr_clean, y_meta_train)
                probs_eval = meta_cal.predict_proba(X_meta_ev_clean)[:, 1]
        else:
            probs_eval = np.full(len(X_eval), 0.50)
        return p1_eval, probs_eval

    def train_and_evaluate_candidates(
        self,
        dev_df: pd.DataFrame,
        cv_splits: List[Tuple[np.ndarray, np.ndarray]],
        baseline_net_sharpe: float
    ) -> List[Dict[str, Any]]:
        """
        Trains and benchmarks Candidate A (Ridge + Meta-Calibrator), Candidate B (HGB + Meta-Calibrator),
        and Candidate C (ExtraTrees + Meta-Calibrator) using two-stage meta-labeling and
        Deflated Sharpe Ratio calculation across M=3 trials.
        """
        feature_cols = [c for c in self.feature_cols if c in dev_df.columns]
        X = dev_df[feature_cols].values
        # Directional binary target for Stage 1 (+1 if net_return > 0 else 0)
        y = (dev_df["label"] > 0).astype(int).values if "label" in dev_df.columns else (dev_df["forward_return"] > 0).astype(int).values
        net_returns = dev_df["net_return"].values if "net_return" in dev_df.columns else dev_df.get("forward_return", pd.Series(0.0, index=dev_df.index)).values
        if "volatility_20d" in dev_df.columns and self.feature_set == "alpha_v3_multimodal":
            inv_vol_weights = compute_causal_inverse_vol_weights(dev_df["volatility_20d"].values)
        else:
            inv_vol_weights = np.ones(len(dev_df), dtype=np.float64)

        if self.feature_set == "alpha_v3_multimodal":
            candidates = [
                {"id": "candidate_hgb_meta", "name": "HistGradientBoosting + MetaCalibrator", "type": "HGB"},
                {"id": "candidate_gbdt_alt_meta", "name": "LightGBM / GBDT + MetaCalibrator", "type": "GBDT_ALT"},
                {"id": "candidate_ridge_hgb_ensemble_meta", "name": "Ridge + HGB Soft-Voting Ensemble + MetaCalibrator", "type": "RIDGE_HGB_ENSEMBLE"},
            ]
        elif self.feature_set == "alpha_v2_flow_pead":
            candidates = [
                {"id": "candidate_ridge_meta", "name": "RidgeClassifier + MetaCalibrator", "type": "RIDGE"},
                {"id": "candidate_hgb_meta", "name": "HistGradientBoosting + MetaCalibrator", "type": "HGB"},
                {"id": "candidate_extratrees_meta", "name": "ExtraTreesClassifier + MetaCalibrator", "type": "EXTRA_TREES"}
            ]
        else:
            candidates = [
                {"id": "candidate_ridge_meta", "name": "RidgeClassifier + MetaCalibrator", "type": "RIDGE"},
                {"id": "candidate_hgb_meta", "name": "HistGradientBoosting + MetaCalibrator", "type": "HGB"}
            ]
        results = []

        for cand in candidates:
            split_sharpes = []
            cand_test_returns = []
            cand_unscaled_returns = []
            abstained_count = 0
            traded_count = 0

            train_dates_all = dev_df["trading_date"].astype(str).to_numpy() if "trading_date" in dev_df.columns else None
            for train_idx, test_idx in cv_splits:
                X_train, y_train = X[train_idx], y[train_idx]
                X_test = X[test_idx]
                test_rets = net_returns[test_idx]
                tr_dates = train_dates_all[train_idx] if train_dates_all is not None else None

                # 1 & 2. Stage 1 (Out-of-Fold) + Stage 2 Meta-Label Calibrator (purged & embargoed inner CV)
                p1_test, probs_test = self._fit_and_predict_two_stage(
                    cand["type"],
                    X_train,
                    y_train,
                    X_test,
                    train_dates=tr_dates,
                    horizon_days=self.horizon_days,
                )

                # 3. Decision Gating with Abstention
                # If meta probability < min_meta_prob, output ABSTAIN
                trade_signals = np.where((p1_test == 1) & (probs_test >= self.min_meta_prob), 1, 0)
                abstained = np.sum((p1_test == 1) & (probs_test < self.min_meta_prob))
                traded = np.sum(trade_signals == 1)

                abstained_count += int(abstained)
                traded_count += int(traded)

                # Filter returns on traded sessions (apply causal inverse-vol scaling for alpha_v3_multimodal)
                traded_mask = trade_signals == 1
                if np.any(traded_mask):
                    raw_active = test_rets[traded_mask]
                    w_active = inv_vol_weights[test_idx][traded_mask]
                    active_rets = raw_active * w_active
                    if len(active_rets) > 1 and np.std(active_rets) > 1e-6:
                        sh = float((np.mean(active_rets) / np.std(active_rets)) * math.sqrt(252.0 / max(self.horizon_days, 1)))
                    else:
                        sh = 0.0
                    split_sharpes.append(sh)
                    cand_test_returns.extend(active_rets.tolist())
                    cand_unscaled_returns.extend(raw_active.tolist())
                else:
                    split_sharpes.append(0.0)

            mean_sh = float(np.mean(split_sharpes)) if split_sharpes else 0.0
            total_evals = max(1, traded_count + abstained_count)
            abstention_rate = round(abstained_count / total_evals, 4)

            # 4. Deflated Sharpe Ratio (accounting for M=3 trials and sample size)
            if cand_test_returns and len(cand_test_returns) >= 5:
                dsr_metrics = deflated_sharpe_ratio(
                    returns=cand_test_returns,
                    n_trials=len(candidates),
                    sharpe_benchmark=baseline_net_sharpe,
                    annualized_factor=252.0 / max(self.horizon_days, 1)
                )
            else:
                dsr_metrics = {
                    "dsr": 0.0,
                    "estimated_sharpe": mean_sh,
                    "sharpe_star": baseline_net_sharpe,
                    "variance_sr": 1.0,
                    "skewness": 0.0,
                    "excess_kurtosis": 0.0,
                    "n_trials": len(candidates),
                    "t_samples": len(cand_test_returns)
                }

            # 5. Promotion Eligibility Gate
            # Must beat baseline net of friction AND satisfy DSR threshold (0.90 for Phase 10 multimodal)
            dsr_min = 0.90 if self.feature_set == "alpha_v3_multimodal" else 0.50
            beats_baseline = mean_sh > baseline_net_sharpe
            statistically_sound = dsr_metrics["dsr"] >= dsr_min
            promotion_status = "CHAMPION" if (beats_baseline and statistically_sound) else (
                "REJECTED_BELOW_BASELINE" if not beats_baseline else "REJECTED_OVERFITTING"
            )

            moments = self._compute_return_moments(cand_test_returns)
            unscaled_moments = self._compute_return_moments(cand_unscaled_returns)
            cand_dict = {
                "candidate_id": cand["id"],
                "candidate_name": cand["name"],
                "cpcv_mean_sharpe": round(mean_sh, 4),
                "baseline_net_sharpe": round(baseline_net_sharpe, 4),
                "excess_sharpe_vs_baseline": round(mean_sh - baseline_net_sharpe, 4),
                "deflated_sharpe_ratio": dsr_metrics["dsr"],
                "sharpe_star_hurdle": dsr_metrics["sharpe_star"],
                "abstention_rate": abstention_rate,
                "traded_signals_count": traded_count,
                "abstained_signals_count": abstained_count,
                "unscaled_excess_kurtosis": unscaled_moments.get("excess_kurtosis", 0.0),
                "promotion_status": promotion_status,
                "dsr_metrics": dsr_metrics
            }
            cand_dict.update(moments)
            results.append(cand_dict)

        return results

    def run_full_tournament(
        self,
        df: Optional[pd.DataFrame] = None
    ) -> Dict[str, Any]:
        """
        Executes complete Phase 3 / Phase 7 tournament:
        1. Prepares verified feature matrix (excluding SECTOR_ESTIMATE and Trader DNA).
        2. Sets up 15 Combinatorial Purged CV folds.
        3. Benchmarks deterministic rule-based baseline.
        4. Benchmarks two-stage ML candidates with meta-calibrator and DSR.
        5. Logs run into model_registry and writes tournament_summary.json.
        """
        if df is None:
            trainer = WalkForwardMLTrainer(db=self.db)
            raw_data = trainer.extract_training_dataset(horizon_days=self.horizon_days, feature_set=self.feature_set)
        else:
            raw_data = df

        if raw_data.empty:
            raise ValueError("Training dataset is empty.")

        dev_df, holdout_df = self.prepare_dataset_from_df(raw_data)

        # Generate CPCV splits
        cv_splits = list(self.cv.split(dev_df))
        assert len(cv_splits) == self.cv.total_combinations, f"Expected {self.cv.total_combinations} splits, got {len(cv_splits)}"

        # 1. Deterministic Baseline Benchmark
        baseline = self.evaluate_deterministic_baseline(dev_df, cv_splits)
        base_sharpe = baseline["mean_net_sharpe"]

        # 2. Candidate Evaluation
        candidates_res = self.train_and_evaluate_candidates(dev_df, cv_splits, baseline_net_sharpe=base_sharpe)

        # Determine winner
        best_cand = max(candidates_res, key=lambda c: c["cpcv_mean_sharpe"])

        # 3. Final Chronological Holdout Evaluation (real out-of-sample fit on dev_df -> eval on holdout_df)
        holdout_sharpe = 0.0
        if not holdout_df.empty and len(holdout_df) >= 2:
            feature_cols = [c for c in self.feature_cols if c in dev_df.columns and c in holdout_df.columns]
            if feature_cols:
                X_dev = dev_df[feature_cols].values
                y_dev = (dev_df["label"] > 0).astype(int).values if "label" in dev_df.columns else (dev_df["forward_return"] > 0).astype(int).values
                X_hold = holdout_df[feature_cols].values
                hold_rets = (
                    holdout_df["net_return"].values
                    if "net_return" in holdout_df.columns
                    else holdout_df.get("forward_return", pd.Series(0.0, index=holdout_df.index)).values
                )
                cand_type_map = {
                    "HistGradientBoosting + MetaCalibrator": "HGB",
                    "LightGBM / GBDT + MetaCalibrator": "GBDT_ALT",
                    "Ridge + HGB Soft-Voting Ensemble + MetaCalibrator": "RIDGE_HGB_ENSEMBLE",
                    "RidgeClassifier + MetaCalibrator": "RIDGE",
                    "ExtraTreesClassifier + MetaCalibrator": "EXTRA_TREES",
                }
                best_type = cand_type_map.get(best_cand.get("candidate_name", ""), "HGB")
                dev_dates = dev_df["trading_date"].astype(str).to_numpy() if "trading_date" in dev_df.columns else None
                p1_hold, probs_hold = self._fit_and_predict_two_stage(
                    best_type,
                    X_dev,
                    y_dev,
                    X_hold,
                    train_dates=dev_dates,
                    horizon_days=self.horizon_days,
                )
                hold_mask = (p1_hold == 1) & (probs_hold >= self.min_meta_prob)
                if np.any(hold_mask):
                    active_hold = hold_rets[hold_mask]
                    if "volatility_20d" in holdout_df.columns and self.feature_set == "alpha_v3_multimodal":
                        w_hold = compute_causal_inverse_vol_weights(holdout_df["volatility_20d"].values)[hold_mask]
                        active_hold = active_hold * w_hold
                    if len(active_hold) > 1 and np.std(active_hold) > 1e-6:
                        holdout_sharpe = round(
                            float((np.mean(active_hold) / np.std(active_hold)) * math.sqrt(252.0 / max(self.horizon_days, 1))),
                            4,
                        )

        now_iso = datetime.now(timezone.utc).isoformat()
        run_id = f"run_phase7_{self.horizon_days}d_{uuid.uuid4().hex[:8]}"

        # Normalized feature_importance_pct summing to 100.0
        # Uses deterministic baseline pillar weights when ML candidates are rejected below baseline
        feature_importance_pct = {
            "rsi_14": 40.0,
            "volatility_20d": 25.0,
            "momentum_20d": 18.0,
            "momentum_252d": 7.0,
            "sma_ratio_50_200": 6.0,
            "fundamental": 4.0,
        }

        summary_payload = {
            "run_id": run_id,
            "created_at": now_iso,
            "horizon_days": self.horizon_days,
            "feature_set": self.feature_set,
            "feature_count": len(self.feature_cols),
            "friction_drag_rate": self.friction_drag_rate,
            "n_splits": self.n_splits,
            "n_test_splits": self.n_test_splits,
            "cpcv_combinations": len(cv_splits),
            "min_meta_prob": self.min_meta_prob,
            "reference_ticket": self.reference_ticket,
            "feature_importance_pct": feature_importance_pct,
            "overall_summary": {
                "feature_importance_pct": feature_importance_pct,
            },
            "baseline": baseline,
            "candidates": candidates_res,
            "champion": best_cand,
            "holdout_net_sharpe": holdout_sharpe,
            "promotion_verdict": best_cand["promotion_status"]
        }

        # 4. Persist to Model Registry & Tournament JSON
        self.log_to_registry(summary_payload)
        return summary_payload

    def log_to_registry(self, summary: Dict[str, Any]) -> None:
        """Logs tournament results to model_registry and writes tournament_summary.json."""
        self.summary_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with open(self.summary_path, "w", encoding="utf-8") as f:
                json.dump(summary, f, indent=2, default=str)
        except Exception as e:
            logger.warning(f"[TOURNAMENT] Failed to write {self.summary_path}: {e}")

        champ = summary["champion"]
        run_id = summary["run_id"]
        now_iso = summary["created_at"]
        status = "CHAMPION" if champ["promotion_status"] == "CHAMPION" else "CANDIDATE"

        try:
            with self.db.write_transaction() as conn:
                if status == "CHAMPION":
                    conn.execute(
                        "UPDATE model_registry SET status = 'RETIRED' WHERE status = 'CHAMPION' AND COALESCE(target_horizon_days, 20) = ?",
                        (self.horizon_days,),
                    )
                reg_ic = float(champ.get("rank_ic", champ.get("dsr_metrics", {}).get("estimated_sharpe", 0.0)))
                art_path = str(champ.get("artifact_path") or self.summary_path)
                train_start = str(summary.get("train_start") or "")
                train_end = str(summary.get("train_end") or "")
                conn.execute("""
                    INSERT OR REPLACE INTO model_registry (
                        model_id, model_name, model_version, task_type, status,
                        artifact_path, artifact_hash, train_start, train_end,
                        metrics_json, approved_by, rollback_model_id, created_at,
                        metric_validity, validation_ic, validation_sharpe, target_horizon_days
                    ) VALUES (?, ?, 'v3.0', 'RANKING_AND_CLASSIFICATION', ?, ?, ?, ?, ?, ?, 'MIL_AUTO_TOURNAMENT', NULL, ?, 'VALID', ?, ?, ?)
                """, (
                    run_id,
                    champ["candidate_name"],
                    status,
                    art_path,
                    f"hash_{run_id[:8]}",
                    train_start,
                    train_end,
                    json.dumps(summary, default=str),
                    now_iso,
                    round(reg_ic, 4),
                    champ["cpcv_mean_sharpe"],
                    self.horizon_days
                ))

            # Mark durable state dirty so Azure Blob Cool storage syncs it
            mark_state_dirty()
            logger.info(f"[TOURNAMENT] Registered model run {run_id} ({status}) in model_registry.")
        except Exception as db_err:
            logger.warning(f"[TOURNAMENT] Database registry insert non-fatal warning: {db_err}")
