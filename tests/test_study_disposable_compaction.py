"""
Hermetic unit tests for scripts/study_disposable_compaction.py hash encoding
and query-plan contract checks (Phase 1 / C-12).

Never accesses data/market_lab.db, data/cloud_seed_snapshot.json.gz,
data/pit_warehouse_manifest.json, or data/archive/bhavcopy_15y.milz.
"""

from __future__ import annotations

import sqlite3

from scripts.study_disposable_compaction import (
    _table_multiset_hash,
    _typed_row_token,
    evaluate_plan_contract,
)


def test_typed_row_token_distinguishes_all_edge_cases() -> None:
    # Separator-containing text vs shifted column boundaries
    assert _typed_row_token(("a|b", "c")) != _typed_row_token(("a", "b|c"))
    assert _typed_row_token(("T1:a",)) != _typed_row_token(("a",))
    assert _typed_row_token(("a", "b")) != _typed_row_token(("ab",))

    # Empty text vs empty blob vs NULL
    assert _typed_row_token(("",)) != _typed_row_token((b"",))
    assert _typed_row_token(("",)) != _typed_row_token((None,))
    assert _typed_row_token((b"",)) != _typed_row_token((None,))

    # Integer vs float vs signed zero
    assert _typed_row_token((0,)) != _typed_row_token((0.0,))
    assert _typed_row_token((0.0,)) != _typed_row_token((-0.0,))
    assert _typed_row_token((1,)) != _typed_row_token((1.0,))
    assert _typed_row_token((True,)) != _typed_row_token((1,))
    assert _typed_row_token((False,)) != _typed_row_token((0,))


def test_table_multiset_hash_detects_value_insert_delete_and_ignores_order() -> None:
    def make_hash(rows):
        with sqlite3.connect(":memory:") as conn:
            conn.execute("CREATE TABLE t (a, b)")
            conn.executemany("INSERT INTO t VALUES (?, ?)", rows)
            return _table_multiset_hash(conn, "t")

    base_rows = [("RELIANCE", 100.0), ("TCS", 200), ("INFY", None)]
    reordered_rows = [("INFY", None), ("RELIANCE", 100.0), ("TCS", 200)]

    assert make_hash(base_rows) == make_hash(reordered_rows)
    assert make_hash(base_rows) != make_hash([("RELIANCE", -0.0), ("TCS", 200), ("INFY", None)])
    assert make_hash(base_rows) != make_hash([("RELIANCE", 100), ("TCS", 200), ("INFY", None)])
    assert make_hash(base_rows) != make_hash([("RELIANCE", 100.0), ("TCS", 200), ("INFY", "")])
    assert make_hash(base_rows) != make_hash([("RELIANCE", 100.0), ("TCS", 200), ("INFY", b"")])
    assert make_hash(base_rows) != make_hash(base_rows + [("SBIN", 50.0)])
    assert make_hash(base_rows) != make_hash(base_rows[:-1])
    assert make_hash(base_rows) != make_hash(base_rows + [base_rows[0]])


def test_evaluate_plan_contract_allows_equivalent_substitution_and_catches_regressions() -> None:
    contract_range = {
        "allowed_indexes": ("idx_ohlcv_symbol_date", "idx_ohlcv_sym_date_desc"),
        "require_search": True,
        "require_covering": False,
        "forbid_temp_btree": True,
    }
    base_plan = [[5, 0, 62, "SEARCH ohlcv_daily USING INDEX idx_ohlcv_symbol_date (symbol=? AND trading_date>? AND trading_date<?)"]]
    sub_plan = [[5, 0, 62, "SEARCH ohlcv_daily USING INDEX idx_ohlcv_sym_date_desc (symbol=? AND trading_date>? AND trading_date<?)"]]

    res_sub = evaluate_plan_contract(contract_range, base_plan, sub_plan)
    assert res_sub["ok"] is True
    assert res_sub["equivalent_index_substitution"] is True
    assert res_sub["violations"] == []

    # Temp B-tree sort regression must be caught even without a full table SCAN
    temp_btree_plan = [
        [5, 0, 62, "SEARCH ohlcv_daily USING INDEX idx_ohlcv_sym_date_desc (symbol=?)"],
        [12, 0, 0, "USE TEMP B-TREE FOR ORDER BY"],
    ]
    res_tmp = evaluate_plan_contract(contract_range, base_plan, temp_btree_plan)
    assert res_tmp["ok"] is False
    assert "TEMP_BTREE_SORT_OR_GROUP" in res_tmp["violations"]

    # Unexpected index must be caught
    other_idx_plan = [[5, 0, 62, "SEARCH ohlcv_daily USING INDEX idx_other (symbol=?)"]]
    res_other = evaluate_plan_contract(contract_range, base_plan, other_idx_plan)
    assert res_other["ok"] is False
    assert any(v.startswith("UNEXPECTED_INDEX:") for v in res_other["violations"])

    # Covering-index loss & full table SCAN must both be caught
    contract_cd = {
        "allowed_indexes": ("idx_cd_id",),
        "require_search": True,
        "require_covering": True,
        "forbid_temp_btree": True,
    }
    cd_base = [[2, 0, 39, "SEARCH corporate_disclosures USING COVERING INDEX idx_cd_id (id=?)"]]
    cd_non_covering = [[2, 0, 39, "SEARCH corporate_disclosures USING INDEX idx_cd_id (id=?)"]]
    cd_scan = [[2, 0, 191, "SCAN corporate_disclosures"]]

    res_cov = evaluate_plan_contract(contract_cd, cd_base, cd_non_covering)
    assert res_cov["ok"] is False
    assert "LOST_COVERING_INDEX" in res_cov["violations"]

    res_scan = evaluate_plan_contract(contract_cd, cd_base, cd_scan)
    assert res_scan["ok"] is False
    assert "NEW_TABLE_SCAN" in res_scan["violations"]
    assert "LOST_INDEXED_SEARCH" in res_scan["violations"]
    assert "LOST_COVERING_INDEX" in res_scan["violations"]
