# Phase 1 Dry-Run Remediation Manifest (Read-Only)

**Database Audited (Read-Only `?mode=ro`):** `data/market_lab.db`  
**Total `ohlcv_daily` Rows:** `682,046` (`2024-11-28` to `2026-12-04`)  
**Series:** `EQ = 682,033`, `T0 = 7`, `BL = 6`  
**Verified Research Eligible (`sql_verified_research_filter` incl. PIT listing bounds):** `9,716` (`672,330` excluded)  
**Verified Live Analytics Eligible (`sql_verified_live_analytics_filter`):** `20,201`  
**PIT Listing Bounds (`listing_date <= trading_date <= delisting_date`):** `pre_listing = 0`, `post_delisting = 0`, `missing_in_securities_master = 159,724`  

> **STOP GATE:** This manifest is **dry-run / report-only**. No rows in `data/market_lab.db` have been modified. Before any future execution: (1) create a verified backup in `data/backups/` with SHA-256 checksum, (2) dry-run the exact SQL on a copy, and (3) verify before/after counts.

---

## Row Group Inventory & Proposed Remediation Actions

| # | `source` | `provenance_class` | `price_basis` | `data_status` | `synth` | Current `elig (L,B,T)` | Count | Proposed Action (Pending Review) |
|---:|---|---|---|---|---:|---|---:|---|
| 1 | `exchange_eod` | `VENDOR_ADJUSTED` | `VENDOR_ADJUSTED` | `final_settled` | 0 | `(1, 1, 1)` | `314,153` | Re-tag `source='yfinance_expander'`, `data_status='provisional_vendor'`, `elig=(0,0,0)` (or re-fetch unadjusted / archive-reconcile). |
| 2 | `NSE_BHAVCOPY_ARCHIVE` | `VENDOR_ADJUSTED` | `VENDOR_ADJUSTED` | `final_settled` | 0 | `(1, 1, 1)` | `284,201` | Audit against raw NSE Bhavcopy archive files: if raw unadjusted OHLC matches, restore `provenance_class='EXCHANGE_OFFICIAL'`, `price_basis='RAW_EXCHANGE'`; otherwise keep quarantined `(0,0,0)`. |
| 3 | `nse_bhavcopy` | `VENDOR_ADJUSTED` | `VENDOR_ADJUSTED` | `final_settled` | 0 | `(1, 1, 1)` | `44,510` | Same as #2: verify raw unadjusted OHLC against NSE Bhavcopy source before restoring `EXCHANGE_OFFICIAL` / `RAW_EXCHANGE`. |
| 4 | `nse_mcp` | `VENDOR_ADJUSTED` | `VENDOR_ADJUSTED` | `final_settled` | 0 | `(1, 1, 1)` | `17,596` | Same as #2: verify against NSE MCP source before restoring `EXCHANGE_OFFICIAL` / `RAW_EXCHANGE`. |
| 5 | `NSE_BHAVCOPY_ARCHIVE` | `EXCHANGE_OFFICIAL` | `RAW_EXCHANGE` | `final_settled` | 0 | `(1, 1, 1)` | `9,621` | **Keep unchanged** (already compliant; passes `sql_verified_research_filter`). |
| 6 | `yfinance_backfill` | `YFINANCE_BACKFILL` | `RAW_EXCHANGE` | `final_settled` | 0 | `(1, 1, 1)` | `4,066` | Re-tag `provenance_class='VENDOR_OBSERVED'`, `data_status='provisional_vendor'`, `elig=(1,0,0)` (if unadjusted) or `(0,0,0)` if adjusted. |
| 7 | `exchange_eod` | `EXCHANGE_OFFICIAL` | `RAW_EXCHANGE` | `final_settled` | 0 | `(1, 1, 1)` | `3,415` | Re-tag `source='yfinance_expander'`, `provenance_class='VENDOR_OBSERVED'`, `data_status='provisional_vendor'`, `elig=(1,0,0)` (or replace with official Bhavcopy). |
| 8 | `yfinance_reconciled` | `VENDOR_OBSERVED` | `RAW_EXCHANGE` | `final_settled` | 0 | `(1, 1, 1)` | `1,985` | Set `data_status='provisional_vendor'`, `elig=(1,0,0)`. |
| 9 | `yfinance` | `VENDOR_OBSERVED` | `RAW_EXCHANGE` | `final_settled` | 0 | `(1, 1, 1)` | `1,016` | Set `data_status='provisional_vendor'`, `elig=(1,0,0)`. |
| 10 | `NSE_BHAVCOPY_ARCHIVE` | `EXCHANGE_OFFICIAL` | `VENDOR_ADJUSTED` | `final_settled` | 0 | `(1, 1, 1)` | `679` | Quarantine `(0,0,0)` unless raw OHLC is verified against Bhavcopy. |
| 11 | `nse_mcp` | `EXCHANGE_OFFICIAL` | `VENDOR_ADJUSTED` | `final_settled` | 0 | `(1, 1, 1)` | `374` | Quarantine `(0,0,0)` unless raw OHLC is verified against NSE MCP. |
| 12 | `cm_udiff` | `VENDOR_ADJUSTED` | `VENDOR_ADJUSTED` | `final_settled` | 0 | `(1, 1, 1)` | `121` | Verify against CM UDiFF Bhavcopy before restoring `EXCHANGE_OFFICIAL` / `RAW_EXCHANGE`. |
| 13 | `NSE_BHAVCOPY_ARCHIVE` | `VENDOR_ADJUSTED` | `VENDOR_ADJUSTED` | `final_settled` | 0 | `(0, 1, 1)` | `118` | Set `elig=(0,0,0)` unless raw OHLC is verified. |
| 14 | `NSE_BHAVCOPY_ARCHIVE` | `EXCHANGE_OFFICIAL` | `RAW_EXCHANGE` | `VERIFIED` | 0 | `(1, 1, 1)` | `90` | Normalize `data_status='final_settled'` (or keep `VERIFIED` — passes filter). |
| 15 | `nse_mcp_alias_zomato` | `VENDOR_ADJUSTED` | `VENDOR_ADJUSTED` | `final_settled` | 0 | `(1, 1, 1)` | `90` | Verify against NSE MCP before restoring `EXCHANGE_OFFICIAL` / `RAW_EXCHANGE`. |
| 16 | `nse_bhavcopy` | `EXCHANGE_OFFICIAL` | `RAW_EXCHANGE` | `VERIFIED` | 0 | `(1, 1, 1)` | `5` | Normalize `data_status='final_settled'` (passes filter). |
| 17 | `YFINANCE_DYNAMIC_BACKFILL` | `THIRD_PARTY_PROXY` | `RAW_EXCHANGE` | `final_settled` | 0 | `(1, 1, 1)` | `3` | Re-tag `provenance_class='VENDOR_OBSERVED'`, `data_status='provisional_vendor'`, `elig=(1,0,0)`. |
| 18 | `INTERNAL_SYNC` | `VENDOR_ADJUSTED` | `VENDOR_ADJUSTED` | `QUARANTINED` | 0 | `(0, 0, 0)` | `1` | Keep quarantined `(0,0,0)`. |
| 19 | `INTERNAL_SYNC` | `VENDOR_ADJUSTED` | `VENDOR_ADJUSTED` | `final_settled` | 0 | `(1, 1, 1)` | `1` | Quarantine `(0,0,0)` or re-ingest official. |
| 20 | `cm_udiff_alias_zomato` | `VENDOR_ADJUSTED` | `VENDOR_ADJUSTED` | `final_settled` | 0 | `(1, 1, 1)` | `1` | Verify against CM UDiFF before restoring `EXCHANGE_OFFICIAL` / `RAW_EXCHANGE`. |
| — | **Invalid OHLC bars** | *(not `QUARANTINED`)* | — | — | — | — | `17` | Quarantine (`data_status='QUARANTINED'`, `elig=(0,0,0)`) and log to `quarantined_ohlcv_observations`. |
