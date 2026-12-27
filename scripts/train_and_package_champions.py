#!/usr/bin/env python3
"""
Canonical WalkForwardMLTrainer training, snapshot hydration, promotion-gate,
artifact-packaging, and authenticated Render sync CLI.

On a clean runner, explicitly hydrates a verified snapshot (--snapshot-path) into
a working SQLite DB if --db-path is empty/absent, records exact data provenance
(source, schema_version, max dates, verified symbol & TRI counts), fails closed
as INSUFFICIENT_DATA if requirements are unmet, and transfers verified promoted
artifacts to Render via POST /api/v1/internal/sync-champion-artifacts.
"""
from __future__ import annotations

import argparse
import base64
import json
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from scripts.fetch_research_snapshot import verify_research_snapshot_file
from src.data.price_policy import sql_verified_research_filter
from src.quant.ml_trainer import (
    FEATURE_SCHEMA_VERSION,
    WalkForwardMLTrainer,
    _compute_file_sha256,
)
from src.storage.database import DatabaseManager
from src.storage.hydration import hydrate_from_snapshot


def _collect_data_provenance(
    db: DatabaseManager,
    source_label: str,
    snapshot_path: Optional[str],
) -> Dict[str, Any]:
    res_filter = sql_verified_research_filter(eligibility_col="is_eligible_for_training")
    res_filter_o = sql_verified_research_filter(alias="o", eligibility_col="is_eligible_for_training")
    with db.connection_scope(read_only=True) as conn:
        schema_ver = int(conn.execute("PRAGMA user_version").fetchone()[0])
        ohlcv_stats = conn.execute(
            f"SELECT COUNT(DISTINCT symbol), MAX(trading_date) FROM ohlcv_daily WHERE {res_filter}"
        ).fetchone()
        factor_stats = conn.execute(
            f"""
            SELECT COUNT(*), MAX(q.trading_date)
            FROM quant_factors_daily q
            JOIN ohlcv_daily o ON o.symbol = q.symbol AND o.trading_date = q.trading_date
            WHERE COALESCE(q.is_orphaned, 0) = 0 AND {res_filter_o}
            """
        ).fetchone()
        tri_count = int(
            conn.execute(
                "SELECT COUNT(*) FROM index_daily WHERE index_name = 'NIFTY 50' AND index_type = 'TRI'"
            ).fetchone()[0]
        )
    return {
        "source": source_label,
        "snapshot_path": snapshot_path,
        "schema_version": schema_ver,
        "verified_symbol_count": int(ohlcv_stats[0] or 0),
        "max_ohlcv_date": ohlcv_stats[1],
        "verified_factor_count": int(factor_stats[0] or 0),
        "max_factor_date": factor_stats[1],
        "nifty50_tri_count": tri_count,
    }


def build_sync_payload(
    db: DatabaseManager,
    models_dir: Path,
    manifest: Dict[str, Any],
) -> Dict[str, Any]:
    """Builds the authenticated /internal/sync-champion-artifacts payload from promoted horizons."""
    artifacts: List[Dict[str, Any]] = []
    with db.connection_scope(read_only=True) as conn:
        for h_key, h_info in (manifest.get("horizons") or {}).items():
            if not h_info.get("promoted"):
                continue
            h = int(h_key.rstrip("D"))
            art_path = models_dir / h_info["artifact"]
            raw_bytes = art_path.read_bytes()
            row = conn.execute(
                """
                SELECT run_id, model_family, horizon_days, train_start_date, train_end_date,
                       total_samples, unique_symbols, oos_ic_mean, oos_rank_ic_mean, oos_ic_ir,
                       oos_hit_rate_pct, top_decile_spread_bps, feature_weights_json, hyperparameters_json
                FROM ml_training_runs
                WHERE run_id = ?
                """,
                (h_info["run_id"],),
            ).fetchone()
            if not row:
                continue
            artifacts.append({
                "horizon_days": h,
                "run_id": row["run_id"],
                "model_family": row["model_family"],
                "train_start_date": row["train_start_date"],
                "train_end_date": row["train_end_date"],
                "feature_schema_version": FEATURE_SCHEMA_VERSION,
                "sha256": h_info["sha256"],
                "artifact_b64": base64.b64encode(raw_bytes).decode("ascii"),
                "total_samples": int(row["total_samples"] or 0),
                "unique_symbols": int(row["unique_symbols"] or 0),
                "oos_ic_mean": float(row["oos_ic_mean"] or 0.0),
                "oos_rank_ic_mean": float(row["oos_rank_ic_mean"] or 0.0),
                "oos_ic_ir": float(row["oos_ic_ir"] or 0.0),
                "oos_hit_rate_pct": float(row["oos_hit_rate_pct"] or 50.0),
                "top_decile_spread_bps": float(row["top_decile_spread_bps"] or 0.0),
                "feature_weights_json": row["feature_weights_json"] or "{}",
                "hyperparameters_json": row["hyperparameters_json"] or "{}",
            })
    return {"manifest": manifest, "artifacts": artifacts}


def push_artifacts_to_render(
    payload: Dict[str, Any],
    render_url: str,
    artifact_sync_token: str,
    timeout: float = 60.0,
    client: Optional[httpx.Client] = None,
) -> Dict[str, Any]:
    """Transfers verified champion artifacts to Render's dedicated artifact sync endpoint."""
    url = f"{render_url.rstrip('/')}/api/v1/internal/sync-champion-artifacts"
    headers = {"X-Artifact-Sync-Secret": artifact_sync_token}
    if client is not None:
        resp = client.post(url, json=payload, headers=headers)
        resp.raise_for_status()
        return resp.json()
    with httpx.Client(timeout=timeout) as http_client:
        resp = http_client.post(url, json=payload, headers=headers)
        resp.raise_for_status()
        return resp.json()


def _summarize_horizon_candidate(h_runs: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Extracts best evaluated candidate metrics and gate verdict for manifest auditability."""
    if not h_runs:
        return {}
    best = max(
        h_runs,
        key=lambda x: (
            1 if (x.get("hyperparameters") or {}).get("promotion_verdict") == "PROMOTED" else 0,
            float((x.get("hyperparameters") or {}).get("oos_net_sharpe") or 0.0),
            float(x.get("oos_rank_ic_mean") or -999.0),
        ),
    )
    hp = best.get("hyperparameters") or {}
    is_promoted = hp.get("promotion_verdict") == "PROMOTED"
    return {
        "best_run_id": best.get("run_id"),
        "best_model_family": best.get("model_family"),
        "selection_policy": "promoted_then_net_sharpe_then_rank_ic",
        "promoted": is_promoted,
        "candidate_role": "promoted_champion" if is_promoted else "audit_only",
        "train_start_date": best.get("train_start_date"),
        "train_end_date": best.get("train_end_date"),
        "oos_rank_ic_mean": best.get("oos_rank_ic_mean"),
        "oos_ic_ir": best.get("oos_ic_ir"),
        "oos_hit_rate_pct": best.get("oos_hit_rate_pct"),
        "top_decile_spread_bps": best.get("top_decile_spread_bps"),
        "oos_net_sharpe": hp.get("oos_net_sharpe"),
        "baseline_sharpe": hp.get("baseline_sharpe"),
        "oos_dsr": hp.get("oos_dsr"),
        "n_oos_dates": hp.get("n_oos_dates"),
        "n_excess_days": hp.get("n_excess_days"),
        "total_return_pct": hp.get("total_return_pct"),
        "gross_return_pct": hp.get("gross_return_pct"),
        "total_fees_paid": hp.get("total_fees_paid"),
        "total_buy_fees": hp.get("total_buy_fees"),
        "total_sell_fees": hp.get("total_sell_fees"),
        "total_slippage_cost": hp.get("total_slippage_cost"),
        "total_turnover_notional": hp.get("total_turnover_notional"),
        "annualized_turnover_x": hp.get("annualized_turnover_x"),
        "n_trades": hp.get("n_trades"),
        "max_drawdown_pct": hp.get("max_drawdown_pct"),
        "evaluation_valid": hp.get("evaluation_valid"),
        "invalid_reason": hp.get("invalid_reason"),
        "n_unresolved_trades": hp.get("n_unresolved_trades"),
        "unresolved_trade_samples": hp.get("unresolved_trade_samples", []),
        "n_missing_benchmark_days": hp.get("n_missing_benchmark_days"),
        "failed_gates": hp.get("failed_gates", []),
        "per_fold_metrics": hp.get("per_fold_metrics", []),
        "promotion_verdict": hp.get("promotion_verdict"),
    }


def _assess_horizon_trainability(
    df_h: Any,
    horizon_days: int,
    n_folds: int = 5,
) -> Dict[str, Any]:
    """
    Mirrors WalkForwardMLTrainer.run_training_tournament requirements:
    - >= 200 labeled rows (or >= 100 for synthetic DataFrames lacking trading_date)
    - >= n_folds * 10 (50) unique labeled trading dates
    - >= 1 feasible purged walk-forward fold (train_rows >= 50, test_rows >= 20)
    """
    n_rows = 0 if df_h is None else int(len(df_h))
    if df_h is None or n_rows == 0:
        return {
            "trainable": False,
            "trainable_rows": 0,
            "unique_dates": 0,
            "feasible_folds": 0,
            "reason": "INSUFFICIENT_DATA:TRAINABLE_ROWS_0",
        }
    if "trading_date" not in df_h.columns:
        ok = n_rows >= 100
        return {
            "trainable": ok,
            "trainable_rows": n_rows,
            "unique_dates": None,
            "feasible_folds": None,
            "reason": None if ok else f"INSUFFICIENT_DATA:TRAINABLE_ROWS_{n_rows}",
        }
    if n_rows < 200:
        return {
            "trainable": False,
            "trainable_rows": n_rows,
            "unique_dates": int(df_h["trading_date"].nunique()),
            "feasible_folds": 0,
            "reason": f"INSUFFICIENT_DATA:TRAINABLE_ROWS_{n_rows}_LT_200",
        }
    unique_dates = sorted(df_h["trading_date"].unique())
    n_dates = len(unique_dates)
    min_dates = n_folds * 10
    if n_dates < min_dates:
        return {
            "trainable": False,
            "trainable_rows": n_rows,
            "unique_dates": n_dates,
            "feasible_folds": 0,
            "reason": f"INSUFFICIENT_DATA:UNIQUE_DATES_{n_dates}_LT_{min_dates}",
        }
    fold_size = n_dates // (n_folds + 1)
    purged_embargo = max(max(int(horizon_days), 5), int(horizon_days))
    feasible_folds = 0
    for fold in range(n_folds):
        train_end_idx = (fold + 1) * fold_size
        test_start_idx = train_end_idx + purged_embargo
        test_end_idx = min(test_start_idx + fold_size, n_dates)
        if test_start_idx >= n_dates:
            break
        train_dates = set(unique_dates[:train_end_idx])
        test_dates = set(unique_dates[test_start_idx:test_end_idx])
        train_cnt = int(df_h["trading_date"].isin(train_dates).sum())
        test_cnt = int(df_h["trading_date"].isin(test_dates).sum())
        if train_cnt >= 50 and test_cnt >= 20:
            feasible_folds += 1
    if feasible_folds == 0:
        return {
            "trainable": False,
            "trainable_rows": n_rows,
            "unique_dates": n_dates,
            "feasible_folds": 0,
            "reason": f"INSUFFICIENT_DATA:NO_FEASIBLE_FOLDS_DATES_{n_dates}_EMBARGO_{purged_embargo}",
        }
    return {
        "trainable": True,
        "trainable_rows": n_rows,
        "unique_dates": n_dates,
        "feasible_folds": feasible_folds,
        "reason": None,
    }


def run_and_verify(
    db_path: Optional[str] = None,
    models_dir: str = "data/models",
    horizons: Optional[List[int]] = None,
    archive_path: Optional[Path] = None,
    snapshot_path: Optional[str] = None,
    research_snapshot_path: Optional[str] = None,
    research_manifest_path: Optional[str] = None,
    require_research_snapshot: bool = False,
) -> Dict[str, Any]:
    """Hydrate snapshot if requested, train WalkForwardMLTrainer, and verify artifact checksums."""
    horizons = horizons or [5, 20, 60]
    m_dir = Path(models_dir)
    m_dir.mkdir(parents=True, exist_ok=True)
    db = DatabaseManager(db_path) if db_path else DatabaseManager()

    if require_research_snapshot and not research_snapshot_path:
        manifest = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "feature_schema_version": FEATURE_SCHEMA_VERSION,
            "status": "INSUFFICIENT_DATA",
            "is_runtime_fault": True,
            "reason": "RESEARCH_SNAPSHOT_REQUIRED_BUT_UNSET",
            "data_provenance": {"source": "RESEARCH_SNAPSHOT_REQUIRED", "snapshot_path": None},
            "horizons": {f"{h}D": {"promoted": False, "status": "NOT_PROMOTED", "artifact": None, "sha256": None} for h in horizons},
        }
        (m_dir / "champion_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        return manifest

    effective_snapshot = research_snapshot_path if (research_snapshot_path or require_research_snapshot) else snapshot_path
    verified_research_meta: Optional[Dict[str, Any]] = None

    if research_snapshot_path and research_manifest_path:
        try:
            m_path = Path(research_manifest_path)
            if not m_path.exists():
                raise RuntimeError(f"RESEARCH_MANIFEST_NOT_FOUND:{research_manifest_path}")
            manifest_obj = json.loads(m_path.read_text(encoding="utf-8"))
            verified_research_meta = verify_research_snapshot_file(
                Path(research_snapshot_path),
                manifest=manifest_obj,
            )
        except Exception as ver_err:
            manifest = {
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "feature_schema_version": FEATURE_SCHEMA_VERSION,
                "status": "INSUFFICIENT_DATA",
                "is_runtime_fault": True,
                "reason": str(ver_err),
                "data_provenance": {
                    "source": "HYDRATED_RESEARCH_SNAPSHOT",
                    "snapshot_path": research_snapshot_path,
                    "manifest_path": research_manifest_path,
                },
                "horizons": {f"{h}D": {"promoted": False, "status": "NOT_PROMOTED", "artifact": None, "sha256": None} for h in horizons},
            }
            (m_dir / "champion_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
            return manifest

    source_label = "EXISTING_DB"
    if effective_snapshot:
        snap_file = Path(effective_snapshot)
        if not snap_file.exists():
            manifest = {
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "feature_schema_version": FEATURE_SCHEMA_VERSION,
                "status": "INSUFFICIENT_DATA",
                "is_runtime_fault": True,
                "reason": f"SNAPSHOT_NOT_FOUND:{effective_snapshot}",
                "data_provenance": {"source": "SNAPSHOT", "snapshot_path": effective_snapshot},
                "horizons": {f"{h}D": {"promoted": False, "status": "NOT_PROMOTED", "artifact": None, "sha256": None} for h in horizons},
            }
            (m_dir / "champion_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
            return manifest
        with db.connection_scope(read_only=True) as conn:
            existing_rows = int(conn.execute("SELECT COUNT(*) FROM ohlcv_daily").fetchone()[0])
        if existing_rows == 0:
            hydrate_from_snapshot(db, snapshot_path=str(snap_file))
            source_label = "HYDRATED_RESEARCH_SNAPSHOT" if research_snapshot_path else "HYDRATED_SNAPSHOT"

    provenance = _collect_data_provenance(db, source_label=source_label, snapshot_path=effective_snapshot)
    if verified_research_meta:
        provenance["dataset_version"] = verified_research_meta.get("dataset_version")
        provenance["snapshot_sha256"] = verified_research_meta.get("sha256")
        provenance["metadata_checksum"] = verified_research_meta.get("metadata_checksum")
    if provenance["verified_symbol_count"] == 0 or provenance["nifty50_tri_count"] == 0 or provenance["verified_factor_count"] == 0:
        if provenance["verified_symbol_count"] == 0:
            reason = "NO_VERIFIED_OHLCV"
        elif provenance["nifty50_tri_count"] == 0:
            reason = "MISSING_NIFTY_50_TRI_BENCHMARK"
        else:
            reason = "NO_VERIFIED_FACTORS"
        manifest = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "feature_schema_version": FEATURE_SCHEMA_VERSION,
            "status": "INSUFFICIENT_DATA",
            "is_runtime_fault": True,
            "reason": reason,
            "data_provenance": provenance,
            "horizons": {f"{h}D": {"promoted": False, "status": "NOT_PROMOTED", "artifact": None, "sha256": None} for h in horizons},
        }
        (m_dir / "champion_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        return manifest

    trainer_kwargs: Dict[str, Any] = {
        "models_dir": m_dir,
        "summary_path": str(m_dir / "walkforward_tournament_summary.json"),
    }
    if archive_path is not None:
        trainer_kwargs["archive_path"] = archive_path
    trainer = WalkForwardMLTrainer(db, **trainer_kwargs)

    # Per-horizon trainability preflight: avoid crashing on empty/insufficient labeled panels,
    # while propagating extraction exceptions as runtime faults (never masked as INSUFFICIENT_DATA).
    manifest_horizons: Dict[str, Any] = {}
    horizon_preflight: Dict[int, Dict[str, Any]] = {}
    trainable_horizons: List[int] = []
    for h in horizons:
        try:
            df_h = trainer.extract_training_dataset(horizon_days=int(h))
            assess = _assess_horizon_trainability(df_h, horizon_days=int(h), n_folds=5)
        except Exception as prep_err:
            manifest_horizons[f"{h}D"] = {
                "promoted": False,
                "status": "RUNTIME_FAULT",
                "evaluation_status": "FAILED",
                "reason": f"PREFLIGHT_ERROR:{prep_err}",
                "artifact": None,
                "sha256": None,
            }
            manifest = {
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "feature_schema_version": FEATURE_SCHEMA_VERSION,
                "status": "RUNTIME_FAULT",
                "is_runtime_fault": True,
                "reason": f"PREFLIGHT_ERROR:{prep_err}",
                "data_provenance": provenance,
                "horizons": manifest_horizons,
                "tournament_status": "FAILED_PREFLIGHT",
            }
            (m_dir / "champion_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
            return manifest
        horizon_preflight[int(h)] = assess
        if not assess["trainable"]:
            manifest_horizons[f"{h}D"] = {
                "promoted": False,
                "status": "NOT_PROMOTED",
                "evaluation_status": "SKIPPED_INSUFFICIENT_DATA",
                "reason": assess["reason"],
                "trainable_rows": assess["trainable_rows"],
                "unique_dates": assess["unique_dates"],
                "feasible_folds": assess["feasible_folds"],
                "artifact": None,
                "sha256": None,
            }
        else:
            trainable_horizons.append(int(h))

    if not trainable_horizons:
        manifest = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "feature_schema_version": FEATURE_SCHEMA_VERSION,
            "status": "NOT_PROMOTED",
            "is_runtime_fault": False,
            "reason": "INSUFFICIENT_DATA:NO_TRAINABLE_ROWS_AFTER_PREFLIGHT",
            "data_provenance": provenance,
            "horizons": manifest_horizons,
            "tournament_status": "SKIPPED_INSUFFICIENT_DATA",
        }
        (m_dir / "champion_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        return manifest

    results = trainer.run_training_tournament(horizons=trainable_horizons)
    if not isinstance(results, list):
        raise RuntimeError(f"Unexpected run_training_tournament return type: {type(results).__name__}")

    evaluated_horizons: List[int] = []
    with db.connection_scope(read_only=True) as conn:
        for h in trainable_horizons:
            h_runs = [
                r for r in results
                if isinstance(r, dict) and int(r.get("horizon_days") or -1) == int(h)
            ]
            pf = horizon_preflight[int(h)]
            if not h_runs:
                manifest_horizons[f"{h}D"] = {
                    "promoted": False,
                    "status": "NOT_PROMOTED",
                    "evaluation_status": "SKIPPED_INSUFFICIENT_DATA",
                    "reason": "INSUFFICIENT_DATA:NO_EVALUATED_RUNS_IN_TOURNAMENT",
                    "trainable_rows": pf["trainable_rows"],
                    "unique_dates": pf["unique_dates"],
                    "feasible_folds": pf["feasible_folds"],
                    "artifact": None,
                    "sha256": None,
                }
                continue
            evaluated_horizons.append(int(h))
            cand_summary = _summarize_horizon_candidate(h_runs)
            promoted_runs = [
                r for r in h_runs
                if (r.get("hyperparameters") or {}).get("promotion_verdict") == "PROMOTED"
                and r.get("run_id")
            ]
            if not promoted_runs:
                manifest_horizons[f"{h}D"] = {
                    "promoted": False,
                    "status": "NOT_PROMOTED",
                    "evaluation_status": "COMPLETED",
                    "trainable_rows": pf["trainable_rows"],
                    "unique_dates": pf["unique_dates"],
                    "feasible_folds": pf["feasible_folds"],
                    **cand_summary,
                    "artifact": None,
                    "sha256": None,
                }
                continue

            best_current = max(
                promoted_runs,
                key=lambda x: (
                    float((x.get("hyperparameters") or {}).get("oos_net_sharpe") or 0.0),
                    float(x.get("oos_rank_ic_mean") or 0.0),
                ),
            )
            current_run_id = str(best_current["run_id"])

            row = conn.execute(
                """
                SELECT run_id, model_family, train_end_date, hyperparameters_json
                FROM ml_training_runs
                WHERE horizon_days = ? AND run_id = ? AND is_champion = 1
                ORDER BY trained_at DESC LIMIT 1
                """,
                (int(h), current_run_id),
            ).fetchone()

            if not row:
                manifest_horizons[f"{h}D"] = {
                    "promoted": False,
                    "status": "NOT_PROMOTED",
                    "artifact": None,
                    "sha256": None,
                }
                continue

            hp = {}
            try:
                hp = json.loads(row["hyperparameters_json"] or "{}")
            except Exception:
                hp = {}

            if hp.get("promotion_verdict") != "PROMOTED":
                manifest_horizons[f"{h}D"] = {
                    "promoted": False,
                    "status": "NOT_PROMOTED",
                    "run_id": row["run_id"],
                    "artifact": None,
                    "sha256": None,
                }
                continue

            art_path = m_dir / f"ml_champion_{h}d.joblib"
            sha_path = m_dir / f"ml_champion_{h}d.sha256"
            if not art_path.exists() or not sha_path.exists():
                manifest_horizons[f"{h}D"] = {
                    "promoted": False,
                    "status": "ARTIFACT_MISSING",
                    "run_id": row["run_id"],
                    "artifact": str(art_path),
                    "sha256": None,
                }
                continue

            actual_sha = _compute_file_sha256(art_path)
            recorded_sha = sha_path.read_text(encoding="utf-8").strip()
            if actual_sha != recorded_sha:
                manifest_horizons[f"{h}D"] = {
                    "promoted": False,
                    "status": "ARTIFACT_CHECKSUM_MISMATCH",
                    "run_id": row["run_id"],
                    "artifact": str(art_path),
                    "sha256": None,
                }
                continue

            manifest_horizons[f"{h}D"] = {
                "promoted": True,
                "status": "PROMOTED",
                "evaluation_status": "COMPLETED",
                "run_id": row["run_id"],
                "model_family": row["model_family"],
                "train_end_date": row["train_end_date"],
                "feature_schema_version": FEATURE_SCHEMA_VERSION,
                "artifact": art_path.name,
                "sha256": actual_sha,
            }

    any_promoted = any(v.get("promoted") for v in manifest_horizons.values())
    if len(evaluated_horizons) == 0:
        t_status = "SKIPPED_INSUFFICIENT_DATA"
    elif len(evaluated_horizons) < len(horizons):
        t_status = "PARTIAL_INSUFFICIENT_DATA"
    else:
        t_status = "COMPLETED"
    manifest = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "feature_schema_version": FEATURE_SCHEMA_VERSION,
        "candidate_selection_policy": "promoted_then_net_sharpe_then_rank_ic",
        "status": "PROMOTED" if any_promoted else "NOT_PROMOTED",
        "is_runtime_fault": False,
        "data_provenance": provenance,
        "horizons": manifest_horizons,
        "tournament_status": t_status,
    }
    (m_dir / "champion_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


def main() -> None:
    if not logging.getLogger().handlers:
        logging.basicConfig(
            level=logging.INFO,
            format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        )
    parser = argparse.ArgumentParser(description="Train and package canonical WalkForwardMLTrainer champions.")
    parser.add_argument("--db-path", default="/tmp/mil_runner_train.db", help="Working SQLite DB path.")
    parser.add_argument("--snapshot-path", default="data/cloud_seed_snapshot.json.gz", help="Runtime snapshot fallback to hydrate if DB is empty.")
    parser.add_argument("--research-snapshot-path", default=None, help="Dedicated research snapshot (full verified OHLCV + factor history) to hydrate if DB is empty.")
    parser.add_argument("--research-manifest-path", default=None, help="Manifest JSON containing expected dataset_version and SHA-256 for the research snapshot.")
    parser.add_argument("--require-research-snapshot", action="store_true", help="Fail closed if research snapshot is missing/unverified; never fall back to runtime seed.")
    parser.add_argument("--models-dir", default="data/models", help="Output directory for champion artifacts.")
    parser.add_argument("--push-to-render", action="store_true", help="Transfer promoted artifacts to Render internal sync endpoint.")
    args = parser.parse_args()

    manifest = run_and_verify(
        db_path=args.db_path,
        models_dir=args.models_dir,
        snapshot_path=args.snapshot_path,
        research_snapshot_path=args.research_snapshot_path,
        research_manifest_path=args.research_manifest_path,
        require_research_snapshot=args.require_research_snapshot,
    )
    print(json.dumps(manifest, indent=2))

    if manifest.get("is_runtime_fault") or (manifest.get("status") == "INSUFFICIENT_DATA" and manifest.get("is_runtime_fault", True)):
        print(f"[TRAIN-GATE] Failing closed: {manifest.get('status')} ({manifest.get('reason')})", file=sys.stderr)
        sys.exit(2)
    if manifest.get("status") == "INSUFFICIENT_DATA":
        print(f"[TRAIN-GATE] Preflight completed with INSUFFICIENT_DATA ({manifest.get('reason')}); no artifacts promoted.")
        return

    if args.push_to_render:
        db = DatabaseManager(args.db_path)
        payload = build_sync_payload(db, Path(args.models_dir), manifest)
        if not payload["artifacts"]:
            print("[TRAIN-GATE] No horizons promoted; skipping Render artifact transfer (live forecasts remain NOT_PROMOTED).")
            return
        render_url = os.getenv("RENDER_API_URL") or os.getenv("RENDER_BACKEND_URL")
        token = os.getenv("MIL_ARTIFACT_SYNC_SECRET", "").strip()
        if not render_url or not token:
            print("[TRAIN-GATE] Missing RENDER_API_URL or MIL_ARTIFACT_SYNC_SECRET for --push-to-render.", file=sys.stderr)
            sys.exit(3)
        res = push_artifacts_to_render(payload, render_url=render_url, artifact_sync_token=token)
        print(f"[TRAIN-GATE] Render sync response: {json.dumps(res)}")


if __name__ == "__main__":
    main()
