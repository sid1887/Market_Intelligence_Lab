"""
Read-only universe data-quality audit & reconciliation script.

Usage:
    .venv/bin/python scripts/audit_universe_quality.py --db data/market_lab.db --symbols HAL INDUSINDBK BSE EFCIL HBTOWN
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from src.quant.universe_audit import build_universe_data_audit  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Run read-only universe data-quality audit.")
    parser.add_argument("--db", default="data/market_lab.db", help="SQLite DB path (opened read-only).")
    parser.add_argument("--symbols", nargs="*", default=["HAL", "INDUSINDBK", "BSE", "EFCIL", "HBTOWN"], help="Spot-check symbols.")
    parser.add_argument("--json-out", default=None, help="Optional disposable output path for full JSON inventory.")
    args = parser.parse_args()

    full_audit = build_universe_data_audit(args.db, limit=None)
    by_sym = {rec["symbol"]: rec for rec in full_audit["symbols"]}
    spot: Dict[str, Any] = {}
    for sym in args.symbols:
        u = sym.upper().strip()
        if u in by_sym:
            spot[u] = by_sym[u]
        else:
            res = build_universe_data_audit(args.db, symbol=u, limit=1)
            spot[u] = res["symbols"][0] if res["symbols"] else None

    report = {
        "db_path": args.db,
        "summary": full_audit["summary"],
        "spot_checks": spot,
    }
    if args.json_out:
        Path(args.json_out).write_text(json.dumps({"full_audit": full_audit, "spot_checks": spot}, indent=2), encoding="utf-8")

    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
