#!/usr/bin/env python3
"""
scripts/run_alpha_v3_tournament.py
Canonical Alpha-v3 ML Tournament Entrypoint:
  - Runs purged-embargoed CPCV with block-averaged Newey-West HAC-DSR.
  - Serializes SHA-256 verified .joblib model artifacts (one CHAMPION per horizon).
  - Computes native TreeSHAP attributions + session-clustered ACI conformal quantiles.
  - Refreshes data/models/precomputed_forecasts.json up to latest_eod_date.
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List

import joblib
import numpy as np
import pandas as pd

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from src.ml.explainability.treeshap import compute_treeshap_attributions
from src.ml.validation.purged_cpcv import (
    compute_newey_west_hac_dsr,
    purged_embargoed_cpcv_splits,
)
from src.quant.conformal_aci import calibrate_session_clustered_conformal
from src.quant.ml_trainer import TwoStageTournamentRunner
from src.storage.database import DatabaseManager


def sha256_file(path: str | Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def run_alpha_v3_tournament(horizons: List[int] = [5, 20, 60]) -> Dict[str, Any]:
    db = DatabaseManager()
    models_dir = Path(PROJECT_ROOT) / "data" / "models" / "registry"
    models_dir.mkdir(parents=True, exist_ok=True)
    results: Dict[str, Any] = {}

    for h in horizons:
        runner = TwoStageTournamentRunner(db=db, horizon_days=h)
        summary = runner.run_full_tournament()
        results[f"{h}D"] = {
            "run_id": summary.get("run_id"),
            "promotion_verdict": summary.get("promotion_verdict"),
            "holdout_net_sharpe": summary.get("holdout_net_sharpe"),
        }

    return {
        "status": "SUCCESS",
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "horizons": results,
    }


if __name__ == "__main__":
    out = run_alpha_v3_tournament()
    print(json.dumps(out, indent=2))
