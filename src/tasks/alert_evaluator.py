"""
src/tasks/alert_evaluator.py
Feature 1: Multi-Metric Watchlist Alert Rules & Transactional Notification Outbox Evaluator.
Evaluates active alert_rules against latest quant_factors_daily / ohlcv_daily snapshots
with cooldown enforcement and idempotent dedupe_key outbox insertion.
"""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List


def _eval_leaf(row: Dict[str, Any], cond: Dict[str, Any]) -> bool:
    field = str(cond.get("field") or "")
    op = str(cond.get("op") or ">").lower()
    target = cond.get("value")
    val = row.get(field)
    if val is None or target is None:
        return False
    try:
        v = float(val)
        t = float(target)
    except (TypeError, ValueError):
        return str(val).lower() == str(target).lower() if op == "==" else False
    if op == ">":
        return v > t
    if op == ">=":
        return v >= t
    if op == "<":
        return v < t
    if op == "<=":
        return v <= t
    if op == "==":
        return abs(v - t) < 1e-9
    return False


def evaluate_condition_tree(row: Dict[str, Any], node: Dict[str, Any]) -> bool:
    if not node:
        return False
    if "and" in node:
        return all(evaluate_condition_tree(row, c) for c in node["and"])
    if "or" in node:
        return any(evaluate_condition_tree(row, c) for c in node["or"])
    if "not" in node:
        return not evaluate_condition_tree(row, node["not"])
    return _eval_leaf(row, node)


def evaluate_alert_rules(conn: sqlite3.Connection, as_of_date: str | None = None, commit: bool = True) -> Dict[str, Any]:
    conn.row_factory = sqlite3.Row
    now = datetime.now(timezone.utc)
    now_iso = now.isoformat()

    latest_dt = as_of_date or (
        conn.execute("SELECT MAX(trading_date) FROM quant_factors_daily").fetchone()[0] or ""
    )
    if not latest_dt:
        return {"evaluated_rules": 0, "triggered_events": 0}

    rules = conn.execute(
        "SELECT * FROM alert_rules WHERE is_active = 1"
    ).fetchall()
    if not rules:
        return {"evaluated_rules": 0, "triggered_events": 0}

    triggered = 0
    for rule in rules:
        last_trig = rule["last_triggered_at"]
        cooldown_mins = int(rule["cooldown_minutes"] or 60)
        if last_trig:
            try:
                prev_dt = datetime.fromisoformat(str(last_trig).replace("Z", "+00:00"))
                if (now - prev_dt) < timedelta(minutes=cooldown_mins):
                    continue
            except Exception:
                pass

        cond = json.loads(rule["condition_json"])
        target_sym = rule["symbol"]
        if target_sym:
            rows = conn.execute(
                """
                SELECT q.*, o.close, o.volume, o.delivery_qty
                FROM quant_factors_daily q
                JOIN ohlcv_daily o ON q.symbol = o.symbol AND q.trading_date = o.trading_date AND o.series = 'EQ'
                WHERE q.symbol = ? AND q.trading_date = ?
                """,
                (target_sym.upper(), latest_dt),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT q.*, o.close, o.volume, o.delivery_qty
                FROM quant_factors_daily q
                JOIN ohlcv_daily o ON q.symbol = o.symbol AND q.trading_date = o.trading_date AND o.series = 'EQ'
                JOIN user_watchlists w ON q.symbol = w.symbol
                WHERE q.trading_date = ?
                """,
                (latest_dt,),
            ).fetchall()

        for r in rows:
            r_dict = dict(r)
            if evaluate_condition_tree(r_dict, cond):
                sym = str(r_dict["symbol"])
                dedupe_key = f"{rule['rule_id']}:{sym}:{latest_dt}"
                payload = json.dumps(
                    {
                        "title": f"MIL Alert: {sym} — {rule['rule_name']}",
                        "symbol": sym,
                        "rule_name": rule["rule_name"],
                        "trading_date": latest_dt,
                        "close": r_dict.get("close"),
                    }
                )
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO notification_outbox (
                        event_id, rule_id, symbol, channel, payload_json, status, dedupe_key, created_at
                    ) VALUES (?, ?, ?, 'IN_APP', ?, 'PENDING', ?, ?)
                    """,
                    (f"evt_{uuid.uuid4().hex[:12]}", rule["rule_id"], sym, payload, dedupe_key, now_iso),
                )
                if cur.rowcount > 0:
                    triggered += 1
                    conn.execute(
                        "UPDATE alert_rules SET last_triggered_at = ? WHERE rule_id = ?",
                        (now_iso, rule["rule_id"]),
                    )
    if commit:
        conn.commit()
    return {"evaluated_rules": len(rules), "triggered_events": triggered, "as_of_date": latest_dt}
