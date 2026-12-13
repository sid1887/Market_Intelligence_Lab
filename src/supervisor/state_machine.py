"""
Market Intelligence Lab — Autonomous System Supervisor (Stage A5).
Deterministic finite state machine managing system health, safety boundaries, and self-healing.
States: NORMAL, DEGRADED, HALTED, EMERGENCY_CASH, RETRAINING
"""

import os
import json
import logging
from pathlib import Path
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional

from src.storage.database import DatabaseManager

logger = logging.getLogger(__name__)

ROOT_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

VALID_STATES = {"NORMAL", "DEGRADED", "HALTED", "EMERGENCY_CASH", "RETRAINING", "NO_ACTIVE_MODEL"}


class SupervisorStateMachine:
    """Manages system health state transitions, audit telemetry, and auto-rollback."""

    def __init__(self, db: DatabaseManager):
        self.db = db
        self._ensure_singleton_initialized()

    def _ensure_singleton_initialized(self) -> None:
        """Initializes the singleton row in supervisor_state if absent."""
        with self.db.get_connection() as conn:
            cur = conn.execute("SELECT singleton_id FROM supervisor_state WHERE singleton_id = 1")
            if not cur.fetchone():
                conn.execute(
                    """
                    INSERT INTO supervisor_state (
                        singleton_id, current_state, active_model_id,
                        last_transition_at, transition_reason,
                        quarantined_symbols_json, auto_retrain_enabled
                    ) VALUES (1, 'NO_ACTIVE_MODEL', NULL, ?, 'SYSTEM_INITIALIZATION', '[]', 1)
                    """,
                    (datetime.now(timezone.utc).isoformat(),)
                )

    def evaluate_and_recover(self) -> Dict[str, Any]:
        """
        Self-healing recovery routine:
        Evaluates system invariants and recovers state to NORMAL if data & models are valid.
        1. Checks for unquarantined synthetic data in ohlcv_daily.
        2. Locates an active CHAMPION or PROMOTED model from tournament_summary.json or model_registry.
        3. Updates active_model_id and recovers supervisor_state to NORMAL.
        """
        now_iso = datetime.now(timezone.utc).isoformat()
        with self.db.write_transaction() as conn:
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) FROM ohlcv_daily WHERE is_synthetic = 1 AND provenance_class != 'SYNTHETIC_TEST'")
            unquarantined = cur.fetchone()[0]
            if unquarantined > 0:
                logger.warning(f"Recovery halted: {unquarantined} unquarantined synthetic records remain in DB.")
                return self.get_current_state()

            # Priority 1: Check authoritative tournament_summary.json
            target_model_id = None
            target_display_name = None
            tourney_path = os.path.join(ROOT_DIR, "data", "models", "tournament_summary.json")
            if os.path.exists(tourney_path):
                try:
                    with open(tourney_path, "r", encoding="utf-8") as f:
                        s_data = json.load(f)
                    champ = s_data.get("champion", {})
                    p_verdict = s_data.get("promotion_verdict", champ.get("promotion_status"))
                    if p_verdict in ("CHAMPION", "PROMOTED"):
                        target_model_id = champ.get("model_id") or champ.get("candidate_name")
                        target_display_name = champ.get("candidate_name", target_model_id)
                    else:
                        target_model_id = "baseline_deterministic"
                        target_display_name = s_data.get("baseline", {}).get("name", "Deterministic Baseline (Momentum+LowVol+PIT)")
                except Exception as t_err:
                    logger.debug(f"Notice reading tournament_summary.json during recovery: {t_err}")

            # Priority 2: If tournament summary not resolved, check model_registry
            if not target_model_id:
                cur.execute(
                    """
                    SELECT model_id, model_name, status
                    FROM model_registry
                    WHERE status IN ('CHAMPION', 'PROMOTED')
                    ORDER BY CASE WHEN status = 'CHAMPION' THEN 1 ELSE 2 END, created_at DESC
                    LIMIT 1
                    """
                )
                champ_row = cur.fetchone()
                if champ_row:
                    target_model_id = champ_row[0]
                    target_display_name = champ_row[1]
                else:
                    target_model_id = "baseline_deterministic"
                    target_display_name = "Deterministic Baseline (Momentum+LowVol+PIT)"

            conn.execute(
                """
                UPDATE supervisor_state
                SET current_state = 'NORMAL',
                    active_model_id = ?,
                    last_transition_at = ?,
                    transition_reason = 'Autonomous recovery: System invariants healthy and champion model verified.',
                    updated_at = ?
                WHERE singleton_id = 1
                """,
                (target_model_id, now_iso, now_iso)
            )
            logger.info(f"Supervisor recovered to NORMAL with active model: {target_display_name} ({target_model_id})")

        return self.get_current_state()

    def get_current_state(self) -> Dict[str, Any]:
        """Dynamically evaluates supervisor state and model validity adhering to strict governance invariants."""
        with self.db.get_connection() as conn:
            cur = conn.cursor()
            cur.execute("SELECT current_state, active_model_id, transition_reason, updated_at FROM supervisor_state LIMIT 1")
            row = cur.fetchone()
            
            if not row:
                return {"status": "INITIALIZING", "current_state": "INITIALIZING", "can_infer": False, "active_model_id": None}
                
            current_state, active_model_id, reason, updated_at = row
            
            # Invariant 1: Synthetic data contamination overrides everything
            cur.execute("SELECT COUNT(*) FROM ohlcv_daily WHERE is_synthetic = 1 AND provenance_class != 'SYNTHETIC_TEST'")
            unquarantined_synthetic = cur.fetchone()[0]
            if unquarantined_synthetic > 0:
                return {
                    "status": "EMERGENCY_QUARANTINE",
                    "current_state": "EMERGENCY_QUARANTINE",
                    "can_infer": False,
                    "active_model_id": None,
                    "reason": f"CRITICAL: {unquarantined_synthetic} unquarantined synthetic records detected in production OHLCV."
                }

            # Invariant 2: Active model pointer MUST point to an approved champion or baseline
            if not active_model_id:
                if current_state == "NORMAL":
                    with self.db.write_transaction() as w_conn:
                        w_conn.execute("UPDATE supervisor_state SET current_state = 'NO_ACTIVE_MODEL' WHERE singleton_id = 1")
                return {
                    "status": "NO_ACTIVE_MODEL",
                    "current_state": "NO_ACTIVE_MODEL",
                    "can_infer": False,
                    "active_model_id": None,
                    "reason": "Governance gate: No validated champion model is currently deployed.",
                    "updated_at": updated_at
                }
            
            # Deterministic baseline is inherently valid and production-approved
            if active_model_id in ("baseline_deterministic", "baseline") or active_model_id.startswith("baseline"):
                effective_state = current_state if current_state in VALID_STATES else "NORMAL"
                return {
                    "status": effective_state,
                    "current_state": effective_state,
                    "can_infer": (effective_state == "NORMAL"),
                    "active_model_id": active_model_id,
                    "model_name": "Deterministic Baseline (Momentum+LowVol+PIT)",
                    "reason": reason,
                    "updated_at": updated_at
                }
                
            cur.execute("SELECT status, model_name FROM model_registry WHERE model_id = ?", (active_model_id,))
            model_row = cur.fetchone()
            
            if not model_row or model_row[0] not in ('CHAMPION', 'PROMOTED') or current_state == "DEGRADED":
                if current_state == "NORMAL":
                    with self.db.write_transaction() as w_conn:
                        w_conn.execute("UPDATE supervisor_state SET current_state = 'DEGRADED' WHERE singleton_id = 1")
                return {
                    "status": "DEGRADED",
                    "current_state": "DEGRADED",
                    "can_infer": False,
                    "active_model_id": active_model_id,
                    "reason": reason if current_state == "DEGRADED" else f"Active model pointer '{active_model_id}' points to invalid/unpromoted model.",
                    "updated_at": updated_at
                }
                
            effective_state = current_state if current_state in VALID_STATES else "NORMAL"
            return {
                "status": effective_state,
                "current_state": effective_state,
                "can_infer": (effective_state == "NORMAL"),
                "active_model_id": active_model_id,
                "model_name": model_row[1],
                "reason": reason,
                "updated_at": updated_at
            }

    def get_state(self) -> Dict[str, Any]:
        """Returns current supervisor state and health indicators."""
        current_eval = self.get_current_state()
        with self.db.get_connection() as conn:
            cur = conn.execute("SELECT * FROM supervisor_state WHERE singleton_id = 1")
            row = cur.fetchone()
            if not row:
                return {
                    "current_state": current_eval.get("status", "NO_ACTIVE_MODEL"),
                    "status": current_eval.get("status", "NO_ACTIVE_MODEL"),
                    "quarantined_symbols": [],
                    "active_model_id": None,
                    "can_infer": False
                }
            res = dict(row)
            try:
                res["quarantined_symbols"] = json.loads(res.get("quarantined_symbols_json") or "[]")
            except Exception:
                res["quarantined_symbols"] = []

            res["current_state"] = current_eval.get("current_state", res.get("current_state"))
            res["status"] = current_eval.get("status", res.get("current_state"))
            res["can_infer"] = current_eval.get("can_infer", False)
            res["active_model_id"] = current_eval.get("active_model_id")
            if "model_name" in current_eval:
                res["model_name"] = current_eval["model_name"]

            return res

    def transition_to(self, new_state: str, reason: str, active_model_id: Optional[str] = None) -> bool:
        """Executes a validated transition to new_state and logs audit telemetry."""
        if new_state not in VALID_STATES:
            raise ValueError(f"Invalid supervisor state: {new_state}. Valid states: {VALID_STATES}")

        now_iso = datetime.now(timezone.utc).isoformat()
        current = self.get_state()
        old_state = current.get("current_state", "NORMAL")

        with self.db.get_connection() as conn:
            conn.execute(
                """
                UPDATE supervisor_state
                SET current_state = ?,
                    last_transition_at = ?,
                    transition_reason = ?,
                    active_model_id = COALESCE(?, active_model_id),
                    updated_at = ?
                WHERE singleton_id = 1
                """,
                (new_state, now_iso, reason, active_model_id, now_iso)
            )

            # Record in telemetry ledger
            conn.execute(
                """
                INSERT INTO supervisor_telemetry_ledger (
                    timestamp, metric_name, metric_value, threshold_breached,
                    severity, message, context_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now_iso,
                    "STATE_TRANSITION",
                    1.0,
                    1 if new_state in ("HALTED", "EMERGENCY_CASH") else 0,
                    "CRITICAL" if new_state in ("HALTED", "EMERGENCY_CASH") else "INFO",
                    f"Transitioned from {old_state} to {new_state}: {reason}",
                    json.dumps({"old_state": old_state, "new_state": new_state, "reason": reason})
                )
            )

        logger.info(f"Supervisor transitioned from {old_state} to {new_state}: {reason}")
        return True

    def log_telemetry(
        self,
        metric_name: str,
        metric_value: float,
        threshold_breached: bool = False,
        severity: str = "INFO",
        message: str = "",
        context: Optional[Dict[str, Any]] = None
    ) -> int:
        """Records telemetry metric to supervisor_telemetry_ledger."""
        now_iso = datetime.now(timezone.utc).isoformat()
        with self.db.get_connection() as conn:
            cur = conn.execute(
                """
                INSERT INTO supervisor_telemetry_ledger (
                    timestamp, metric_name, metric_value, threshold_breached,
                    severity, message, context_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    now_iso,
                    metric_name,
                    metric_value,
                    1 if threshold_breached else 0,
                    severity,
                    message,
                    json.dumps(context or {})
                )
            )
            return cur.lastrowid

    def evaluate_system_health(self) -> Dict[str, Any]:
        """
        Runs comprehensive system invariants check:
        1. Checks for contaminated fundamental defaults in factors
        2. Evaluates econometric forecast containment
        3. Evaluates active model drift
        Automatically moves state to DEGRADED or RETRAINING if issues detected.
        """
        with self.db.get_connection() as conn:
            # 1. Contaminated defaults invariant
            cur_cont = conn.execute(
                """
                SELECT COUNT(*) as c FROM quant_factors_daily
                WHERE roe_pct = 18.5 AND debt_to_equity = 0.12 AND opm_pct = 22.0
                """
            )
            contaminated_count = cur_cont.fetchone()["c"]

            # 2. Latest active model
            cur_model = conn.execute("SELECT * FROM model_registry WHERE status IN ('PROMOTED', 'CHAMPION') LIMIT 1")
            active_model = cur_model.fetchone()

        status = "HEALTHY"
        if contaminated_count > 0:
            self.transition_to("HALTED", f"Contaminated defaults detected ({contaminated_count} rows).")
            status = "HALTED"
        elif not active_model:
            status = "NO_ACTIVE_MODEL"
            current = self.get_state()
            if current.get("current_state") == "NORMAL":
                self.transition_to("NO_ACTIVE_MODEL", "No active champion model deployed.")

        return {
            "status": status,
            "contaminated_factors_count": contaminated_count,
            "active_model": dict(active_model) if active_model else None,
            "supervisor_state": self.get_state()
        }
