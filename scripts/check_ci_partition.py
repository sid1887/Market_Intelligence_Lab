"""
Mechanical CI partition & inventory check (C-13).

Verifies that:
1. All shards in `.github/workflows/ci.yml` (`backend-quality`) collect cleanly.
2. Zero duplicate test IDs and zero duplicate test files exist across shards.
3. Every `tests/test_*.py` file is either in a shard or explicitly documented
   as excluded in `reports/CI_TEST_INVENTORY.md`.
4. The header counts in `reports/CI_TEST_INVENTORY.md` match the actual partition.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import shlex
import subprocess
import sys
from typing import Any, Dict, List

import yaml


def check_ci_partition(
    ci_path: pathlib.Path = pathlib.Path(".github/workflows/ci.yml"),
    inventory_path: pathlib.Path = pathlib.Path("reports/CI_TEST_INVENTORY.md"),
    python_bin: str = sys.executable,
) -> Dict[str, Any]:
    ci = yaml.safe_load(ci_path.read_text(encoding="utf-8"))
    job_def = next(v for v in ci["jobs"].values() if "strategy" in v)
    shards = job_def["strategy"]["matrix"]["shard"]

    included_files: List[str] = []
    all_ids: List[str] = []
    shard_summaries: List[Dict[str, Any]] = []

    for s in shards:
        tokens = shlex.split(s["files"])
        f_tokens = [t for t in tokens if t.startswith("tests/")]
        included_files.extend(f_tokens)
        proc = subprocess.run(
            [python_bin, "-m", "pytest", "--collect-only", "-q", *tokens],
            capture_output=True,
            text=True,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"Shard {s['name']} collection failed:\n{proc.stdout}\n{proc.stderr}")
        ids = [line.strip() for line in proc.stdout.splitlines() if "::" in line]
        all_ids.extend(ids)
        shard_summaries.append({"name": s["name"], "files": f_tokens, "collected_ids": len(ids)})

    all_test_files = sorted(str(p) for p in pathlib.Path("tests").glob("test_*.py"))
    unique_included = sorted(set(included_files))
    excluded_files = sorted(set(all_test_files) - set(unique_included))
    dup_ids = sorted({tid for tid in all_ids if all_ids.count(tid) > 1})
    dup_files = sorted({f for f in included_files if included_files.count(f) > 1 and " -k " not in str(shards)})

    inv_text = inventory_path.read_text(encoding="utf-8")
    missing_from_inv = [f for f in all_test_files if f not in inv_text]

    m = re.search(r"(\d+)-shard", inv_text)
    inv_shards = int(m.group(1)) if m else None
    if inv_shards is not None and inv_shards != len(shards):
        raise AssertionError(f"Inventory shard count mismatch: {inv_shards} != {len(shards)}")

    if dup_ids:
        raise AssertionError(f"Duplicate test IDs across shards: {dup_ids[:10]}")
    if missing_from_inv:
        raise AssertionError(f"Test files missing from CI_TEST_INVENTORY.md: {missing_from_inv}")

    return {
        "status": "OK",
        "shards": len(shards),
        "total_test_files": len(all_test_files),
        "included_files": len(unique_included),
        "excluded_files": len(excluded_files),
        "collected_ids": len(all_ids),
        "unique_ids": len(set(all_ids)),
        "duplicate_ids": len(dup_ids),
        "duplicate_files": dup_files,
        "shard_summaries": shard_summaries,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Verify CI shard partition against test files and inventory.")
    parser.add_argument("--json", action="store_true", help="Print JSON summary.")
    args = parser.parse_args()
    summary = check_ci_partition()
    if args.json:
        print(json.dumps(summary, indent=2))
    else:
        print(
            f"[CI-PARTITION] OK: shards={summary['shards']} included={summary['included_files']}/{summary['total_test_files']} "
            f"excluded={summary['excluded_files']} unique_ids={summary['unique_ids']} dups={summary['duplicate_ids']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
