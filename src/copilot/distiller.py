"""
src/copilot/distiller.py
Teacher-Student Knowledge Distillation Engine for Market Intelligence Lab Copilot.
Abstracts high-conviction Groq/Gemini Teacher completions into generalized quantitative
reasoning templates, parameterizes entity/price slots, trains local TF-IDF + Ridge
regressors (< 2MB artifact), and hydrates offline responses in < 2ms without LLM API calls.
"""

import json
import logging
import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import joblib
import numpy as np
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import Ridge
from sklearn.metrics.pairwise import cosine_similarity

from src.storage.database import DatabaseManager

logger = logging.getLogger("copilot.distiller")

DEFAULT_MODEL_PATH = "data/models/copilot_distilled.joblib"
DEFAULT_META_PATH = "data/models/copilot_distilled_meta.json"

CANONICAL_SLOTS = [
    "{{SYMBOL}}",
    "{{COMPANY_NAME}}",
    "{{PRICE}}",
    "{{SMA200}}",
    "{{RET20D}}",
    "{{ROE}}",
    "{{PE}}",
    "{{ML_20D_RET}}",
    "{{ML_20D_BPS}}",
    "{{TARGET_20D}}",
    "{{FLOOR_20D}}",
    "{{HIGH_52W}}",
    "{{LOW_52W}}",
]


def abstract_prompt_text(prompt: str, symbol: str, company_name: Optional[str] = None) -> str:
    """Replaces concrete ticker references in user prompt with canonical {{SYMBOL}} placeholder."""
    out = prompt
    if symbol:
        out = re.sub(rf"\b{re.escape(symbol)}\b", "{{SYMBOL}}", out, flags=re.IGNORECASE)
    if company_name and len(company_name) > 3:
        out = re.sub(rf"\b{re.escape(company_name)}\b", "{{COMPANY_NAME}}", out, flags=re.IGNORECASE)
    return out.strip()


def abstract_teacher_response(
    response: str,
    symbol: str,
    company_name: Optional[Any] = None,
    grounded_data: Optional[Dict[str, Any]] = None,
) -> str:
    """
    Parameterizes ticker-specific figures, prices, and ratios into canonical template slots.
    """
    if isinstance(company_name, dict) and grounded_data is None:
        grounded_data = company_name
        company_name = grounded_data.get("company_name")

    grounded_data = grounded_data or {}
    template = response

    # 1. Company Name & Symbol
    if company_name and isinstance(company_name, str) and len(company_name) > 3:
        template = re.sub(rf"\b{re.escape(company_name)}\b", "{{COMPANY_NAME}}", template, flags=re.IGNORECASE)
    if symbol:
        template = re.sub(rf"\b{re.escape(symbol)}\b", "{{SYMBOL}}", template, flags=re.IGNORECASE)

    # 2. Extract numeric values from grounded telemetry
    price = grounded_data.get("current_price") or grounded_data.get("latest_close")
    tech = grounded_data.get("technicals", {})
    fund = grounded_data.get("fundamentals", {})
    draw = grounded_data.get("historical_drawdowns", {})
    ml = grounded_data.get("ml_forecast", {})
    fc_20 = ml.get("forecasts", {}).get("20D", {})

    sma200 = tech.get("sma_200")
    ret20d = tech.get("ret_20d_pct")
    roe = fund.get("roe_pct")
    pe = fund.get("ttm_pe") or fund.get("pe_ratio")
    ml_ret = fc_20.get("expected_return_pct")
    ml_bps = fc_20.get("expected_excess_bps")

    h52 = draw.get("high_52w", {}).get("price")
    l52 = draw.get("low_52w", {}).get("price")

    target = grounded_data.get("target_price") or (round(price * 1.05, 2) if price else None)
    floor = grounded_data.get("stop_loss") or (round(price * 0.95, 2) if price else None)

    # Substitute prices with currency prefix
    def replace_val(pattern_val: Optional[float], slot: str, is_pct: bool = False, is_curr: bool = False):
        nonlocal template
        if pattern_val is None:
            return
        # Match both raw number and formatted string
        if is_curr:
            # Matches ₹1,234.50 or ₹1234.50 or 1,234.50
            curr_regex = rf"(?:₹\s*|\b){re.escape(f'{pattern_val:,.2f}')}\b|(?:₹\s*|\b){re.escape(f'{pattern_val:.2f}')}\b"
            template = re.sub(curr_regex, slot, template)
        elif is_pct:
            pct_regex = rf"{re.escape(f'{pattern_val:+.2f}%')}|{re.escape(f'{pattern_val:.2f}%')}|{re.escape(f'{pattern_val:.1f}%')}"
            template = re.sub(pct_regex, slot, template)
        else:
            val_regex = rf"\b{re.escape(f'{pattern_val:.2f}')}\b|\b{re.escape(f'{pattern_val:.1f}')}\b"
            template = re.sub(val_regex, slot, template)

    replace_val(price, "{{PRICE}}", is_curr=True)
    replace_val(target, "{{TARGET_20D}}", is_curr=True)
    replace_val(floor, "{{FLOOR_20D}}", is_curr=True)
    replace_val(sma200, "{{SMA200}}", is_curr=True)
    replace_val(h52, "{{HIGH_52W}}", is_curr=True)
    replace_val(l52, "{{LOW_52W}}", is_curr=True)

    replace_val(ret20d, "{{RET20D}}", is_pct=True)
    replace_val(ml_ret, "{{ML_20D_RET}}", is_pct=True)
    replace_val(ml_bps, "{{ML_20D_BPS}}")
    replace_val(roe, "{{ROE}}", is_pct=True)

    if pe is not None:
        template = re.sub(rf"{pe:.1f}x|{pe:.2f}x", "{{PE}}", template)

    return template


def store_teacher_trace(
    db: Optional[DatabaseManager] = None,
    intent: str = "DIRECT_QA",
    symbol: str = "NIFTY 50",
    user_prompt: str = "",
    teacher_model: str = "groq:openai/gpt-oss-120b",
    teacher_response: str = "",
    grounded_data: Optional[Dict[str, Any]] = None,
    tokens_total: int = 0,
    sector: Optional[str] = None,
    db_manager: Optional[DatabaseManager] = None,
    telemetry_features: Optional[Dict[str, Any]] = None,
    **kwargs
) -> bool:
    """
    Stores an abstracted teacher execution trace in copilot_distillation_corpus.
    Maintains a maximum 2,000 trace ceiling with deduplication.
    """
    if not teacher_response or len(teacher_response.strip()) < 60:
        return False

    target_db = db or db_manager
    if target_db is None:
        target_db = DatabaseManager()

    data = grounded_data or telemetry_features or {}
    comp_name = data.get("company_name", symbol)
    abstracted_prompt = abstract_prompt_text(user_prompt, symbol, comp_name)
    abstracted_template = abstract_teacher_response(teacher_response, symbol, comp_name, data)

    tech = data.get("technicals", {})
    fund = data.get("fundamentals", {})
    ml = data.get("ml_forecast", {})
    fc_20 = ml.get("forecasts", {}).get("20D", {})

    features = {
        "ret_20d_pct": float(tech.get("ret_20d_pct", 0.0) or 0.0),
        "roe_pct": float(fund.get("roe_pct", 15.0) or 15.0),
        "ttm_pe": float(fund.get("ttm_pe", 25.0) or 25.0),
        "debt_to_equity": float(fund.get("debt_to_equity", 0.5) or 0.5),
        "ml_20d_bps": float(fc_20.get("expected_excess_bps", 0.0) or 0.0),
        "price_above_sma200": 1.0 if tech.get("price_above_sma200") else 0.0,
    }
    if data.get("as_of_date"):
        features["as_of_date"] = str(data["as_of_date"])[:10]
    features_json = json.dumps(features)
    created_at = datetime.now(timezone.utc).isoformat()

    try:
        with target_db.write_transaction() as conn:
            # Check for existing trace with same intent, abstracted_prompt, and teacher_model
            cur = conn.execute(
                """
                SELECT id, length(teacher_response) as len_resp FROM copilot_distillation_corpus
                WHERE intent = ? AND abstracted_prompt = ? AND teacher_model = ?
                """,
                (intent, abstracted_prompt, teacher_model),
            )
            existing = cur.fetchone()
            if existing:
                if len(teacher_response) > (existing["len_resp"] or 0):
                    conn.execute(
                        """
                        UPDATE copilot_distillation_corpus
                        SET teacher_response = ?, abstracted_template = ?,
                            telemetry_features_json = ?, tokens_total = ?, created_at = ?
                        WHERE id = ?
                        """,
                        (teacher_response, abstracted_template, features_json, tokens_total, created_at, existing["id"]),
                    )
                return True

            conn.execute(
                """
                INSERT INTO copilot_distillation_corpus (
                    created_at, intent, symbol, sector, user_prompt,
                    abstracted_prompt, telemetry_features_json, teacher_model,
                    teacher_response, abstracted_template, tokens_total
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    created_at,
                    intent,
                    symbol,
                    sector or data.get("sector", "Equities"),
                    user_prompt,
                    abstracted_prompt,
                    features_json,
                    teacher_model,
                    teacher_response,
                    abstracted_template,
                    tokens_total,
                ),
            )

            # Cap corpus at 2,000 rows
            conn.execute(
                """
                DELETE FROM copilot_distillation_corpus
                WHERE id NOT IN (
                    SELECT id FROM copilot_distillation_corpus ORDER BY id DESC LIMIT 2000
                )
                """
            )
            logger.info(f"[DISTILLER] Saved teacher trace for intent '{intent}' ({teacher_model}).")
            return True
    except Exception as e:
        logger.debug(f"[DISTILLER] Failed to persist teacher trace: {e}")
        return False


class CopilotKnowledgeDistiller:
    """
    Manages vectorization, local template indexing, and runtime slot hydration.
    """

    def __init__(
        self,
        db: DatabaseManager,
        model_path: str = DEFAULT_MODEL_PATH,
        meta_path: str = DEFAULT_META_PATH,
    ):
        self.db = db
        self.model_path = model_path
        self.meta_path = meta_path
        self._cached_artifact: Optional[Dict[str, Any]] = None

    def train(self) -> Dict[str, Any]:
        """
        Fits TF-IDF vectorizer over abstracted prompts and Ridge regressor over telemetry features.
        Saves copilot_distilled.joblib (< 2 MB) and metadata JSON.
        """
        with self.db.get_connection() as conn:
            cur = conn.execute(
                """
                SELECT id, intent, symbol, created_at, abstracted_prompt, abstracted_template,
                       telemetry_features_json, tokens_total
                FROM copilot_distillation_corpus
                ORDER BY id DESC LIMIT 2000
                """
            )
            rows = [dict(r) for r in cur.fetchall()]

        if not rows:
            logger.info("[DISTILLER] Corpus is empty; no distillation model trained.")
            return {"trace_count": 0, "status": "empty_corpus"}

        prompts = [r["abstracted_prompt"] for r in rows]
        templates = [r["abstracted_template"] for r in rows]

        # 1. TF-IDF over abstracted prompts
        vectorizer = TfidfVectorizer(ngram_range=(1, 2), max_features=2500, min_df=1)
        tfidf_matrix = vectorizer.fit_transform(prompts)

        # 2. Ground Ridge regression strictly in verified, matured empirical 20-session outcomes
        # linked via symbol + decision_date -> verified adjusted OHLCV + canonical calendar.
        # Never trust unverified score fields from telemetry_features_json.
        from src.data.price_policy import sql_verified_live_analytics_filter
        from src.quant.calendar import is_trading_session

        MIN_EMPIRICAL_EPISODES = 100
        HORIZON_SESSIONS = 20
        live_filter = sql_verified_live_analytics_filter()

        symbol_series_cache: Dict[str, Tuple[List[str], List[float]]] = {}
        X_emp: List[List[float]] = []
        y_emp: List[float] = []
        row_outcomes: List[Optional[float]] = [None] * len(rows)

        with self.db.get_connection() as conn:
            for idx_r in range(len(rows) - 1, -1, -1):  # chronological order (oldest -> newest)
                r = rows[idx_r]
                try:
                    feats = json.loads(r.get("telemetry_features_json") or "{}")
                except Exception:
                    continue

                sym = str(r.get("symbol") or feats.get("symbol") or "").strip().upper()
                if not sym or sym in ("NIFTY 50", "NIFTY50", "NIFTY"):
                    continue

                raw_dt = str(feats.get("as_of_date") or r.get("created_at") or "")[:10]
                if len(raw_dt) != 10:
                    continue

                if sym not in symbol_series_cache:
                    px_rows = conn.execute(
                        f"""
                        SELECT trading_date, COALESCE(NULLIF(adj_close, 0), close) AS adj_px
                        FROM ohlcv_daily
                        WHERE symbol = ? AND (series = 'EQ' OR series IS NULL OR series = '')
                          AND {live_filter}
                          AND close IS NOT NULL AND close > 0
                        ORDER BY trading_date ASC, retrieval_timestamp ASC
                        """,
                        (sym,),
                    ).fetchall()
                    dedup_dates: List[str] = []
                    dedup_px: List[float] = []
                    seen_d: Dict[str, int] = {}
                    for pr in px_rows:
                        d_s = str(pr[0])
                        px_v = float(pr[1]) if pr[1] is not None else float("nan")
                        if not np.isfinite(px_v) or px_v <= 0:
                            continue
                        if d_s in seen_d:
                            dedup_px[seen_d[d_s]] = px_v
                        else:
                            seen_d[d_s] = len(dedup_dates)
                            dedup_dates.append(d_s)
                            dedup_px.append(px_v)
                    symbol_series_cache[sym] = (dedup_dates, dedup_px)

                s_dates, s_px = symbol_series_cache[sym]
                if not s_dates:
                    continue

                # Find entry session >= raw_dt (and verify both entry & exit are canonical sessions)
                import bisect
                entry_pos = bisect.bisect_left(s_dates, raw_dt)
                exit_pos = entry_pos + HORIZON_SESSIONS
                if entry_pos >= len(s_dates) or exit_pos >= len(s_dates):
                    continue  # Unresolved or immature (< 20 trading sessions)

                entry_d, exit_d = s_dates[entry_pos], s_dates[exit_pos]
                ok_in, _ = is_trading_session(entry_d)
                ok_out, _ = is_trading_session(exit_d)
                if not (ok_in and ok_out):
                    continue

                entry_p, exit_p = s_px[entry_pos], s_px[exit_pos]
                if entry_p <= 0 or exit_p <= 0 or not (np.isfinite(entry_p) and np.isfinite(exit_p)):
                    continue

                realized_20d_ret_pct = ((exit_p / entry_p) - 1.0) * 100.0
                vec = [
                    float(feats.get("ret_20d_pct", 0.0) or 0.0),
                    float(feats.get("roe_pct", 15.0) or 15.0),
                    float(feats.get("ttm_pe", 25.0) or 25.0),
                    float(feats.get("debt_to_equity", 0.5) or 0.5),
                    float(feats.get("ml_20d_bps", 0.0) or 0.0),
                    float(feats.get("price_above_sma200", 0.0) or 0.0),
                ]
                X_emp.append(vec)
                y_emp.append(realized_20d_ret_pct)
                row_outcomes[idx_r] = round(realized_20d_ret_pct, 4)

        ridge = None
        conviction_trained = False
        conviction_status = "WARMING_UP"
        val_mae = None
        if len(X_emp) >= MIN_EMPIRICAL_EPISODES:
            split_idx = max(1, int(len(X_emp) * 0.8))
            X_arr = np.asarray(X_emp, dtype=np.float64)
            y_arr = np.asarray(y_emp, dtype=np.float64)
            ridge_val = Ridge(alpha=1.0)
            ridge_val.fit(X_arr[:split_idx], y_arr[:split_idx])
            if split_idx < len(X_arr):
                preds_val = ridge_val.predict(X_arr[split_idx:])
                val_mae = round(float(np.mean(np.abs(preds_val - y_arr[split_idx:]))), 4)
            ridge = Ridge(alpha=1.0)
            ridge.fit(X_arr, y_arr)
            conviction_trained = True
            conviction_status = "TRAINED"

        os.makedirs(os.path.dirname(os.path.abspath(self.model_path)), exist_ok=True)
        artifact = {
            "vectorizer": vectorizer,
            "tfidf_matrix": tfidf_matrix,
            "templates": templates,
            "rows": rows,
            "row_outcomes": row_outcomes,
            "ridge": ridge,
            "conviction_model_status": conviction_status,
        }
        joblib.dump(artifact, self.model_path, compress=3)
        self._cached_artifact = artifact

        now_iso = datetime.now(timezone.utc).isoformat()
        meta = {
            "trained": True,
            "trained_at": now_iso,
            "trace_count": len(rows),
            "corpus_size": len(rows),
            "vocabulary_size": len(vectorizer.vocabulary_),
            "conviction_trained": conviction_trained,
            "conviction_model_status": conviction_status,
            "empirical_episode_count": len(X_emp),
            "min_empirical_episodes": MIN_EMPIRICAL_EPISODES,
            "chronological_val_mae": val_mae,
            "model_path": self.model_path,
        }
        with open(self.meta_path, "w", encoding="utf-8") as f:
            json.dump(meta, f, indent=2)

        logger.info(
            f"[DISTILLER] Successfully trained distillation engine with {len(rows)} traces (vocab={len(vectorizer.vocabulary_)})."
        )
        return meta

    def _load_artifact(self) -> Optional[Dict[str, Any]]:
        if self._cached_artifact is not None:
            return self._cached_artifact
        if os.path.exists(self.model_path):
            try:
                self._cached_artifact = joblib.load(self.model_path)
                return self._cached_artifact
            except Exception as e:
                logger.warning(f"[DISTILLER] Failed to load {self.model_path}: {e}")
        return None

    def retrieve_and_hydrate(
        self,
        prompt: str,
        intent: str = "DIRECT_QA",
        symbol: str = "NIFTY 50",
        grounded_data: Optional[Dict[str, Any]] = None,
        min_similarity: float = 0.35,
        stock_telemetry: Optional[Dict[str, Any]] = None,
        return_score: bool = False,
    ) -> Any:
        """
        Matches user prompt against distilled corpus using cosine similarity on TF-IDF.
        If similarity >= min_similarity, hydrates canonical placeholders with live grounded data.
        """
        artifact = self._load_artifact()
        if not artifact:
            return None

        data = grounded_data or stock_telemetry or {}
        vectorizer: TfidfVectorizer = artifact["vectorizer"]
        tfidf_matrix = artifact["tfidf_matrix"]
        templates: List[str] = artifact["templates"]
        rows: List[Dict[str, Any]] = artifact["rows"]

        abstracted = abstract_prompt_text(prompt, symbol, data.get("company_name"))
        q_vec = vectorizer.transform([abstracted])
        sims = cosine_similarity(q_vec, tfidf_matrix).flatten()

        best_idx = int(np.argmax(sims))
        best_score = float(sims[best_idx])

        if best_score < min_similarity:
            return None

        # Prefer matching intent when possible, and when the empirical Ridge conviction model
        # is TRAINED (>= 100 matured episodes), re-rank eligible TF-IDF candidates by
        # outcome-calibrated affinity so learned empirical outcomes actively guide selection.
        ridge = artifact.get("ridge")
        row_outcomes: List[Optional[float]] = artifact.get("row_outcomes") or [None] * len(rows)
        pred_outcome: Optional[float] = None
        if ridge is not None and artifact.get("conviction_model_status") == "TRAINED":
            tech = data.get("technicals", {})
            fund = data.get("fundamentals", {})
            fc_20 = (data.get("ml_forecast") or {}).get("forecasts", {}).get("20D", {})
            live_vec = np.array([[
                float(tech.get("ret_20d_pct", 0.0) or 0.0),
                float(fund.get("roe_pct", 15.0) or 15.0),
                float(fund.get("ttm_pe", 25.0) or 25.0),
                float(fund.get("debt_to_equity", 0.5) or 0.5),
                float(fc_20.get("expected_excess_bps", 0.0) or 0.0),
                1.0 if tech.get("price_above_sma200") else 0.0,
            ]], dtype=np.float64)
            try:
                pred_outcome = float(ridge.predict(live_vec)[0])
            except Exception:
                pred_outcome = None

        eligible_indices = [int(i) for i in np.argsort(-sims)[:10] if float(sims[i]) >= min_similarity]
        if eligible_indices:
            def _rank_key(idx: int) -> Tuple[int, float]:
                intent_match = 1 if rows[idx].get("intent") == intent else 0
                sim_val = float(sims[idx])
                if pred_outcome is not None and row_outcomes[idx] is not None:
                    outcome_affinity = float(np.exp(-abs(pred_outcome - float(row_outcomes[idx])) / 10.0))
                    combined = 0.65 * sim_val + 0.35 * outcome_affinity
                else:
                    combined = sim_val
                return (intent_match, combined)

            chosen_idx = max(eligible_indices, key=_rank_key)
            candidate_template = templates[chosen_idx]
            best_score = float(sims[chosen_idx])
        else:
            candidate_template = templates[best_idx]

        # Hydrate all slots with live target data
        hydrated = self._hydrate_template(candidate_template, symbol, data)
        return (hydrated, best_score) if return_score else hydrated

    def _hydrate_template(self, template: str, symbol: str, data: Dict[str, Any]) -> str:
        """Fills canonical {{...}} slots with live values from grounded target data."""
        price = data.get("current_price") or data.get("latest_close") or 0.0
        comp_name = data.get("company_name") or symbol
        tech = data.get("technicals", {})
        fund = data.get("fundamentals", {})
        draw = data.get("historical_drawdowns", {})
        ml = data.get("ml_forecast", {})
        fc_20 = ml.get("forecasts", {}).get("20D", {})

        sma200 = tech.get("sma_200")
        ret20d = tech.get("ret_20d_pct", 0.0) or 0.0
        roe = fund.get("roe_pct")
        pe = fund.get("ttm_pe")
        ml_ret = fc_20.get("expected_return_pct", 0.0) or 0.0
        ml_bps = fc_20.get("expected_excess_bps", 0.0) or 0.0

        h52 = draw.get("high_52w", {}).get("price", 0.0) or 0.0
        l52 = draw.get("low_52w", {}).get("price", 0.0) or 0.0
        target = data.get("target_price") or round(price * 1.05, 2)
        floor = data.get("stop_loss") or round(price * 0.95, 2)

        replacements = {
            "{{SYMBOL}}": symbol,
            "{{COMPANY_NAME}}": comp_name,
            "{{PRICE}}": f"₹{price:.2f}",
            "{{SMA200}}": f"₹{sma200:.2f}" if sma200 else "N/A",
            "{{RET20D}}": f"{ret20d:+.2f}%",
            "{{ROE}}": f"{roe:.1f}%" if roe is not None else "—",
            "{{PE}}": f"{pe:.1f}x" if pe is not None else "—",
            "{{ML_20D_RET}}": f"{ml_ret:+.2f}%",
            "{{ML_20D_BPS}}": f"{ml_bps:+.1f}",
            "{{TARGET_20D}}": f"₹{target:.2f}",
            "{{FLOOR_20D}}": f"₹{floor:.2f}",
            "{{HIGH_52W}}": f"₹{h52:.2f}",
            "{{LOW_52W}}": f"₹{l52:.2f}",
        }

        out = template
        for slot, val in replacements.items():
            out = out.replace(slot, str(val))
        return out

    def get_distillation_stats(self) -> Dict[str, Any]:
        """Returns read-only distillation metrics for the Engine & Quota UI drawer without blocking or recursing."""
        trace_count = 0
        try:
            with self.db.get_readonly_connection() as conn:
                cur = conn.execute("SELECT COUNT(*) FROM copilot_distillation_corpus")
                row = cur.fetchone()
                if row:
                    trace_count = int(row[0] or 0)
        except Exception:
            pass

        meta: Dict[str, Any] = {}
        if os.path.exists(self.meta_path):
            try:
                with open(self.meta_path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                    if isinstance(loaded, dict):
                        meta = loaded
            except Exception:
                pass

        return {
            "trace_count": trace_count,
            "trained": bool(meta.get("trained", False)),
            "last_trained_at": meta.get("trained_at"),
            "vocabulary_size": int(meta.get("vocabulary_size", 0) or 0),
            "model_path": self.model_path,
        }

    def seed_from_existing_telemetry(self) -> Dict[str, Any]:
        """
        Bootstraps initial parameterized templates from canonical seed templates
        and existing market_catalysts or equity_news_feed if copilot_distillation_corpus
        has < 10 traces, and trains the TF-IDF + Ridge artifacts immediately.
        """
        try:
            with self.db.get_readonly_connection() as conn:
                cur = conn.execute("SELECT COUNT(*) FROM copilot_distillation_corpus")
                row = cur.fetchone()
                existing_count = row[0] if row else 0
        except Exception:
            existing_count = 0

        if existing_count >= 10:
            return {"status": "already_seeded", "trace_count": existing_count}

        seed_traces = [
            {
                "intent": "DIRECT_QA",
                "symbol": "SYSTEM",
                "sector": "Broad Market",
                "user_prompt": "Direct Alpha Brief for {{SYMBOL}}",
                "abstracted_prompt": "Direct Alpha Brief for {{SYMBOL}}",
                "teacher_model": "distilled/seed-v1",
                "teacher_response": (
                    "### **Alpha & Structural Momentum Brief: {{SYMBOL}} ({{COMPANY_NAME}})**\n\n"
                    "**Current Market Stance:**\n"
                    "- **Price Action:** Trading at {{PRICE}} (20D Momentum: {{RET20D}}), positioned relative to the 200-day moving average at {{SMA200}}.\n"
                    "- **ML Multi-Horizon Projection:** The 20D quantitative forecast anticipates {{ML_20D_RET}} (Excess Alpha: {{ML_20D_BPS}} bps).\n"
                    "- **Fundamental Quality:** ROE stands at {{ROE}}, trailing P/E is {{PE}}.\n\n"
                    "**Tactical Range & Invalidation:**\n"
                    "- **Upside Objective (20D):** {{TARGET_20D}}\n"
                    "- **Downside Invalidation Floor:** {{FLOOR_20D}}\n"
                    "- **52-Week Range:** Low {{LOW_52W}} — High {{HIGH_52W}}\n\n"
                    "**Quantitative Conviction:** Balanced systematic alpha with favorable risk-reward asymmetry."
                ),
                "abstracted_template": (
                    "### **Alpha & Structural Momentum Brief: {{SYMBOL}} ({{COMPANY_NAME}})**\n\n"
                    "**Current Market Stance:**\n"
                    "- **Price Action:** Trading at {{PRICE}} (20D Momentum: {{RET20D}}), positioned relative to the 200-day moving average at {{SMA200}}.\n"
                    "- **ML Multi-Horizon Projection:** The 20D quantitative forecast anticipates {{ML_20D_RET}} (Excess Alpha: {{ML_20D_BPS}} bps).\n"
                    "- **Fundamental Quality:** ROE stands at {{ROE}}, trailing P/E is {{PE}}.\n\n"
                    "**Tactical Range & Invalidation:**\n"
                    "- **Upside Objective (20D):** {{TARGET_20D}}\n"
                    "- **Downside Invalidation Floor:** {{FLOOR_20D}}\n"
                    "- **52-Week Range:** Low {{LOW_52W}} — High {{HIGH_52W}}\n\n"
                    "**Quantitative Conviction:** Balanced systematic alpha with favorable risk-reward asymmetry."
                ),
                "telemetry": {"ret_20d_pct": 2.5, "roe_pct": 18.0, "ttm_pe": 22.0, "debt_to_equity": 0.4, "ml_20d_bps": 85.0, "price_above_sma200": 1.0},
                "tokens": 420
            },
            {
                "intent": "DEBATE_THESIS",
                "symbol": "SYSTEM",
                "sector": "Broad Market",
                "user_prompt": "Debate Bull vs Bear Thesis for {{SYMBOL}}",
                "abstracted_prompt": "Debate Bull vs Bear Thesis for {{SYMBOL}}",
                "teacher_model": "distilled/seed-v1",
                "teacher_response": (
                    "### **Committee Deliberation & Conviction Stance: {{SYMBOL}}**\n\n"
                    "**1. Bull Thesis (Alpha & Capital Efficiency):**\n"
                    "- Resilient capital allocation with verified ROE at {{ROE}}.\n"
                    "- Walk-forward ML engine models an expected 20D drift of {{ML_20D_RET}}.\n"
                    "- Tactical upside target sits at {{TARGET_20D}} supported by institutional accumulation.\n\n"
                    "**2. Bear Thesis (Risk Vectors & Vulnerabilities):**\n"
                    "- Trailing P/E multiple of {{PE}} leaves limited margin of safety for quarterly earnings misses.\n"
                    "- Structural invalidation floor is pegged at {{FLOOR_20D}}; a decisive breach exposes deeper retracement.\n"
                    "- Sector rotation and macro liquidity could compress near-term multiples.\n\n"
                    "**3. PM Verdict & Execution Stance:**\n"
                    "- Constructive allocation stance above {{SMA200}} with disciplined stop protection at {{FLOOR_20D}}."
                ),
                "abstracted_template": (
                    "### **Committee Deliberation & Conviction Stance: {{SYMBOL}}**\n\n"
                    "**1. Bull Thesis (Alpha & Capital Efficiency):**\n"
                    "- Resilient capital allocation with verified ROE at {{ROE}}.\n"
                    "- Walk-forward ML engine models an expected 20D drift of {{ML_20D_RET}}.\n"
                    "- Tactical upside target sits at {{TARGET_20D}} supported by institutional accumulation.\n\n"
                    "**2. Bear Thesis (Risk Vectors & Vulnerabilities):**\n"
                    "- Trailing P/E multiple of {{PE}} leaves limited margin of safety for quarterly earnings misses.\n"
                    "- Structural invalidation floor is pegged at {{FLOOR_20D}}; a decisive breach exposes deeper retracement.\n"
                    "- Sector rotation and macro liquidity could compress near-term multiples.\n\n"
                    "**3. PM Verdict & Execution Stance:**\n"
                    "- Constructive allocation stance above {{SMA200}} with disciplined stop protection at {{FLOOR_20D}}."
                ),
                "telemetry": {"ret_20d_pct": 1.2, "roe_pct": 16.5, "ttm_pe": 26.0, "debt_to_equity": 0.6, "ml_20d_bps": 40.0, "price_above_sma200": 1.0},
                "tokens": 480
            },
            {
                "intent": "COMPARE_PEER",
                "symbol": "SYSTEM",
                "sector": "Broad Market",
                "user_prompt": "Compare {{SYMBOL}} vs sector peer",
                "abstracted_prompt": "Compare {{SYMBOL}} vs sector peer",
                "teacher_model": "distilled/seed-v1",
                "teacher_response": (
                    "### **Comparative Factor Positioning: {{SYMBOL}}**\n\n"
                    "- **Valuation & Quality:** {{SYMBOL}} trades at {{PRICE}} with a P/E of {{PE}} and ROE of {{ROE}}, exhibiting robust quality rank.\n"
                    "- **Momentum Profile:** 20D return of {{RET20D}} relative to the 200-day simple moving average at {{SMA200}}.\n"
                    "- **Machine Learning Projection:** Multi-horizon walk-forward ML models {{ML_20D_RET}} return potential.\n"
                    "- **Risk Boundary:** Key invalidation floor at {{FLOOR_20D}} against target resistance at {{TARGET_20D}}."
                ),
                "abstracted_template": (
                    "### **Comparative Factor Positioning: {{SYMBOL}}**\n\n"
                    "- **Valuation & Quality:** {{SYMBOL}} trades at {{PRICE}} with a P/E of {{PE}} and ROE of {{ROE}}, exhibiting robust quality rank.\n"
                    "- **Momentum Profile:** 20D return of {{RET20D}} relative to the 200-day simple moving average at {{SMA200}}.\n"
                    "- **Machine Learning Projection:** Multi-horizon walk-forward ML models {{ML_20D_RET}} return potential.\n"
                    "- **Risk Boundary:** Key invalidation floor at {{FLOOR_20D}} against target resistance at {{TARGET_20D}}."
                ),
                "telemetry": {"ret_20d_pct": 3.1, "roe_pct": 21.0, "ttm_pe": 19.5, "debt_to_equity": 0.3, "ml_20d_bps": 110.0, "price_above_sma200": 1.0},
                "tokens": 390
            },
            {
                "intent": "WATCHLIST_AUDIT",
                "symbol": "SYSTEM",
                "sector": "Broad Market",
                "user_prompt": "Review my watchlist",
                "abstracted_prompt": "Review my watchlist",
                "teacher_model": "distilled/seed-v1",
                "teacher_response": (
                    "### **Systematic Watchlist & Portfolio Audit**\n\n"
                    "- **Momentum & Trend Leaders:** Focus capital on symbols sustaining positive 20D excess alpha above sector benchmarks.\n"
                    "- **Quality Filter:** Favor holdings with verified ROE > 15% and conservative debt-to-equity (< 0.8).\n"
                    "- **Risk Management:** Maintain strict discipline on equities violating their 200 SMA baseline."
                ),
                "abstracted_template": (
                    "### **Systematic Watchlist & Portfolio Audit**\n\n"
                    "- **Momentum & Trend Leaders:** Focus capital on symbols sustaining positive 20D excess alpha above sector benchmarks.\n"
                    "- **Quality Filter:** Favor holdings with verified ROE > 15% and conservative debt-to-equity (< 0.8).\n"
                    "- **Risk Management:** Maintain strict discipline on equities violating their 200 SMA baseline."
                ),
                "telemetry": {"ret_20d_pct": 0.5, "roe_pct": 17.0, "ttm_pe": 24.0, "debt_to_equity": 0.5, "ml_20d_bps": 30.0, "price_above_sma200": 1.0},
                "tokens": 350
            },
            {
                "intent": "DIRECT_QA",
                "symbol": "SYSTEM",
                "sector": "Broad Market",
                "user_prompt": "What was {{SYMBOL}}'s last major dip?",
                "abstracted_prompt": "What was {{SYMBOL}}'s last major dip?",
                "teacher_model": "distilled/seed-v1",
                "teacher_response": (
                    "### **Historical Drawdown & Volatility Analysis: {{SYMBOL}}**\n\n"
                    "- **52-Week Range:** {{SYMBOL}} has traded between a 52-week low of {{LOW_52W}} and a high of {{HIGH_52W}}.\n"
                    "- **Current Positioning:** At {{PRICE}}, the stock trades relative to its 200 SMA at {{SMA200}} with 20D return of {{RET20D}}.\n"
                    "- **Support Invalidation Floor:** Key tactical support is established at {{FLOOR_20D}}.\n"
                    "- **Target Rebound Potential:** Systematic model projects {{ML_20D_RET}} over the next 20 sessions toward {{TARGET_20D}}."
                ),
                "abstracted_template": (
                    "### **Historical Drawdown & Volatility Analysis: {{SYMBOL}}**\n\n"
                    "- **52-Week Range:** {{SYMBOL}} has traded between a 52-week low of {{LOW_52W}} and a high of {{HIGH_52W}}.\n"
                    "- **Current Positioning:** At {{PRICE}}, the stock trades relative to its 200 SMA at {{SMA200}} with 20D return of {{RET20D}}.\n"
                    "- **Support Invalidation Floor:** Key tactical support is established at {{FLOOR_20D}}.\n"
                    "- **Target Rebound Potential:** Systematic model projects {{ML_20D_RET}} over the next 20 sessions toward {{TARGET_20D}}."
                ),
                "telemetry": {"ret_20d_pct": -1.5, "roe_pct": 15.0, "ttm_pe": 25.0, "debt_to_equity": 0.5, "ml_20d_bps": 50.0, "price_above_sma200": 1.0},
                "tokens": 410
            },
            {
                "intent": "DIRECT_QA",
                "symbol": "SYSTEM",
                "sector": "Broad Market",
                "user_prompt": "Summarize {{SYMBOL}}'s 20D risk/reward",
                "abstracted_prompt": "Summarize {{SYMBOL}}'s 20D risk/reward",
                "teacher_model": "distilled/seed-v1",
                "teacher_response": (
                    "### **20D Quantitative Risk/Reward Profile: {{SYMBOL}}**\n\n"
                    "- **Expected Return:** Walk-forward ML engine projects {{ML_20D_RET}} ({{ML_20D_BPS}} bps excess return).\n"
                    "- **Asymmetry Metrics:** Upside target at {{TARGET_20D}} versus downside invalidation floor at {{FLOOR_20D}}.\n"
                    "- **Fundamental Anchor:** Verified ROE of {{ROE}} and P/E of {{PE}} support structural quality.\n"
                    "- **Trend Health:** Price {{PRICE}} vs 200 SMA {{SMA200}}."
                ),
                "abstracted_template": (
                    "### **20D Quantitative Risk/Reward Profile: {{SYMBOL}}**\n\n"
                    "- **Expected Return:** Walk-forward ML engine projects {{ML_20D_RET}} ({{ML_20D_BPS}} bps excess return).\n"
                    "- **Asymmetry Metrics:** Upside target at {{TARGET_20D}} versus downside invalidation floor at {{FLOOR_20D}}.\n"
                    "- **Fundamental Anchor:** Verified ROE of {{ROE}} and P/E of {{PE}} support structural quality.\n"
                    "- **Trend Health:** Price {{PRICE}} vs 200 SMA {{SMA200}}."
                ),
                "telemetry": {"ret_20d_pct": 1.8, "roe_pct": 19.0, "ttm_pe": 23.0, "debt_to_equity": 0.4, "ml_20d_bps": 75.0, "price_above_sma200": 1.0},
                "tokens": 380
            }
        ]

        # Ingest from existing market_catalysts if available
        try:
            with self.db.get_readonly_connection() as conn:
                cur = conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='market_catalysts'")
                if cur.fetchone():
                    cats = conn.execute(
                        "SELECT symbol, sector, causal_headline, causal_bullets, move_pct, rvol FROM market_catalysts ORDER BY id DESC LIMIT 5"
                    ).fetchall()
                    for cat in cats:
                        sym = cat["symbol"]
                        head = cat["causal_headline"]
                        bullets = json.loads(cat["causal_bullets"] or "[]")
                        b_text = "\n".join([f"- {b}" for b in bullets[:3]])
                        seed_traces.append({
                            "intent": "CATALYST_RADAR",
                            "symbol": sym,
                            "sector": cat["sector"] or "Equities",
                            "user_prompt": f"Why is {sym} moving today?",
                            "abstracted_prompt": "Why is {{SYMBOL}} moving today?",
                            "teacher_model": "distilled/seed-v1",
                            "teacher_response": f"### **Causal Anomaly Attribution: {sym}**\n\n**Headline:** {head}\n\n**Attribution Drivers:**\n{b_text}\n\n**Systematic Horizon:** Monitor support at {{{{FLOOR_20D}}}} and target at {{{{TARGET_20D}}}}.",
                            "abstracted_template": f"### **Causal Anomaly Attribution: {{{{SYMBOL}}}}**\n\n**Headline:** {head}\n\n**Attribution Drivers:**\n{b_text}\n\n**Systematic Horizon:** Monitor support at {{{{FLOOR_20D}}}} and target at {{{{TARGET_20D}}}}.",
                            "telemetry": {"ret_20d_pct": float(cat["move_pct"] or 0.0), "roe_pct": 16.0, "ttm_pe": 22.0, "debt_to_equity": 0.5, "ml_20d_bps": 50.0, "price_above_sma200": 1.0},
                            "tokens": 320
                        })
        except Exception as e:
            logger.debug(f"[DISTILLER] Note: unable to harvest from market_catalysts: {e}")

        now_iso = datetime.now(timezone.utc).isoformat()
        try:
            with self.db.write_transaction() as conn:
                for t in seed_traces:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO copilot_distillation_corpus (
                            created_at, intent, symbol, sector, user_prompt,
                            abstracted_prompt, telemetry_features_json, teacher_model,
                            teacher_response, abstracted_template, tokens_total
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            now_iso,
                            t["intent"],
                            t["symbol"],
                            t["sector"],
                            t["user_prompt"],
                            t["abstracted_prompt"],
                            json.dumps(t["telemetry"]),
                            t["teacher_model"],
                            t["teacher_response"],
                            t["abstracted_template"],
                            t["tokens"],
                        )
                    )
            logger.info(f"[DISTILLER] Bootstrapped {len(seed_traces)} seed traces into copilot_distillation_corpus.")
        except Exception as e:
            logger.warning(f"[DISTILLER] Failed to persist seed traces: {e}")

        # Train model immediately with the bootstrapped seeds
        train_res = self.train()
        return {"status": "seeded", "traces_seeded": len(seed_traces), "train_results": train_res}
