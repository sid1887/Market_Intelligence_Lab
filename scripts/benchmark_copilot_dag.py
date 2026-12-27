"""
Reproducible local Copilot DAG & sanitization benchmark harness (A-14).

Measures deterministic local context-compaction and output-sanitization latency
across repeated runs. Explicitly tagged `LOCAL_MOCK_REPLAY` so local timings
are never conflated with live Groq/Gemini provider latency.
"""

from __future__ import annotations

import argparse
import json
import time
from pathlib import Path
from typing import Any, Dict, List

import numpy as np

from src.copilot.deliberation import MultiAgentDeliberationEngine
from src.copilot.llm_client import sanitize_assistant_output


def run_local_copilot_benchmark(iterations: int = 25) -> Dict[str, Any]:
    engine = MultiAgentDeliberationEngine.__new__(MultiAgentDeliberationEngine)
    sample_context = {
        "symbol": "RELIANCE",
        "regime": "HIGH_VOL_CHOP",
        "price_date": "2026-12-24",
        "close": 1245.5,
        "fundamentals": {"debt_to_equity": None, "pe_ratio": 24.1, "roe_pct": 11.4},
        "factors": {f"f_{i}": float(i) * 0.1 for i in range(40)},
        "transcript_blobs": ["long reasoning text " * 250],
    }
    sample_raw_output = (
        "<think>Internal chain of thought scratchpad...</think>\n"
        "RELIANCE closes at ₹1,245.50 (2026-12-24); D/E: N/A."
    )

    compact_ms: List[float] = []
    sanitize_ms: List[float] = []
    total_ms: List[float] = []

    for _ in range(max(1, iterations)):
        t0 = time.perf_counter()
        compacted = engine._compact_deliberation_context(sample_context)
        t1 = time.perf_counter()
        cleaned = sanitize_assistant_output(sample_raw_output)
        t2 = time.perf_counter()
        assert "RELIANCE" in cleaned
        assert len(json.dumps(compacted)) < 4000
        compact_ms.append((t1 - t0) * 1000.0)
        sanitize_ms.append((t2 - t1) * 1000.0)
        total_ms.append((t2 - t0) * 1000.0)

    return {
        "benchmark_mode": "LOCAL_MOCK_REPLAY",
        "live_provider_tested": False,
        "iterations": int(iterations),
        "compact_context_p50_ms": round(float(np.percentile(compact_ms, 50)), 3),
        "compact_context_p95_ms": round(float(np.percentile(compact_ms, 95)), 3),
        "sanitize_output_p50_ms": round(float(np.percentile(sanitize_ms, 50)), 3),
        "sanitize_output_p95_ms": round(float(np.percentile(sanitize_ms, 95)), 3),
        "local_dag_overhead_p95_ms": round(float(np.percentile(total_ms, 95)), 3),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run local Copilot DAG overhead benchmark (mock/replay only).")
    parser.add_argument("--iterations", type=int, default=25)
    parser.add_argument("--output-json", default=None)
    args = parser.parse_args()
    res = run_local_copilot_benchmark(iterations=args.iterations)
    if args.output_json:
        Path(args.output_json).write_text(json.dumps(res, indent=2), encoding="utf-8")
    print(json.dumps(res, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
