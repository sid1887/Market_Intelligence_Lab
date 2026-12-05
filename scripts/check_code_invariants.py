#!/usr/bin/env python3
"""
scripts/check_code_invariants.py
Automated Static AST Truth, Causal & Security Invariant Linter:
  1. Bans non-deterministic builtin hash() in src/ and scripts/ production logic.
  2. Bans destructive INSERT OR REPLACE on ohlcv_daily / quant_factors_daily / corporate_action_adjustments.
  3. Bans bare sqlite3.connect() inside src/api/.
  4. Bans literal EC PRIVATE KEY blocks in .env.example.
  5. Bans np.abs(.coef_) sign destruction in src/.
"""
from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def scan_invariants() -> list[str]:
    errors: list[str] = []

    # 1. Ban non-deterministic builtin hash() inside src/ & scripts/ production logic
    for folder in ("src", "scripts"):
        for py in (ROOT / folder).rglob("*.py"):
            if "legacy_archived" in py.parts:
                continue
            tree = ast.parse(py.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "hash":
                    errors.append(
                        f"NON_DETERMINISTIC_HASH: {py.relative_to(ROOT)}:{node.lineno} (use hashlib/zlib.crc32)"
                    )

    # 2. Ban destructive INSERT OR REPLACE on time-series / action tables preserving columns
    for py in (ROOT / "src").rglob("*.py"):
        txt = py.read_text(encoding="utf-8")
        if re.search(
            r"INSERT\s+OR\s+REPLACE\s+INTO\s+(ohlcv_daily|quant_factors_daily|corporate_action_adjustments)",
            txt,
            re.I,
        ):
            errors.append(
                f"DESTRUCTIVE_INSERT_OR_REPLACE: {py.relative_to(ROOT)} (use ON CONFLICT DO UPDATE)"
            )

    # 3. Ban bare sqlite3.connect outside DatabaseManager / approved CLI entrypoints
    for py in (ROOT / "src/api").rglob("*.py"):
        txt = py.read_text(encoding="utf-8")
        if "sqlite3.connect(" in txt:
            errors.append(
                f"BARE_SQLITE_CONNECT_IN_API: {py.relative_to(ROOT)} (must use DatabaseManager pool)"
            )

    # 4. Ban literal PEM / ECDSA private keys inside .env.example or config templates
    env_ex = ROOT / ".env.example"
    if env_ex.exists() and "BEGIN EC PRIVATE KEY" in env_ex.read_text(encoding="utf-8"):
        errors.append("CREDENTIAL_SAMPLE_LEAK: .env.example still contains literal EC PRIVATE KEY block")

    # 5. Ban np.abs(coef) patterns inside ML trainers
    for py in (ROOT / "src").rglob("*.py"):
        txt = py.read_text(encoding="utf-8")
        if re.search(r"np\.abs\([^)]*\.coef_", txt):
            errors.append(
                f"SIGN_DESTRUCTION_COEF: {py.relative_to(ROOT)} (np.abs(.coef_) destroys risk factor polarity)"
            )

    return errors


if __name__ == "__main__":
    issues = scan_invariants()
    if issues:
        print("CODE INVARIANT FAILURES:")
        for item in issues:
            print(" -", item)
        sys.exit(1)
    print("All static AST, causal, security, and truth invariants passed.")
