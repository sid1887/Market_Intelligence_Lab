"""
scripts/inspect_deployment_consistency.py
Post-deploy / cold-start consistency inspector for MIL.

Can run against:
1. Local/staging SQLite DB (`--db-path data/market_lab.db`)
2. Live deployed backend (`--base-url https://...`) to verify screener universe
   coverage (detects 1,129 -> 35 collapse), flagship chart depth (<60 bars),
   and execution policy state after every Render/Vercel redeploy.
"""
from __future__ import annotations

import argparse
import json
import urllib.request
from typing import Any, Dict

from src.api.routes_market import build_deployment_consistency_report


def inspect_remote(base_url: str, symbol: str = "HAL") -> Dict[str, Any]:
    base = base_url.rstrip("/")
    with urllib.request.urlopen(f"{base}/api/v1/system/deployment-consistency", timeout=20) as resp:
        consistency = json.loads(resp.read().decode("utf-8"))
    with urllib.request.urlopen(f"{base}/api/v1/stocks/{symbol}/tearsheet", timeout=20) as resp:
        ts = json.loads(resp.read().decode("utf-8"))
    return {
        "base_url": base,
        "consistency": consistency,
        "sample_tearsheet": {
            "symbol": symbol,
            "history_bar_count": len(ts.get("history") or []),
            "history_backfill_pending": ts.get("history_backfill_pending"),
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Inspect MIL deployment consistency")
    parser.add_argument("--db-path", default="data/market_lab.db")
    parser.add_argument("--base-url", default=None, help="Optional live backend URL to inspect")
    parser.add_argument("--symbol", default="HAL")
    args = parser.parse_args()

    if args.base_url:
        out = inspect_remote(args.base_url, symbol=args.symbol)
    else:
        out = build_deployment_consistency_report(args.db_path)
    print(json.dumps(out, indent=2))


if __name__ == "__main__":
    main()
