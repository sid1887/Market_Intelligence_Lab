# Market Data Source, Basis, Settlement & Eligibility Policy (Phase 1)

**Ratified:** 2026-12-06  
**Governs:** `ohlcv_daily` writers, upserts, and downstream readers (`ADR-0002`, `ADR-0003`, `ADR-0005`, `ADR-0012`).  
**Canonical Implementation:** `src/data/price_policy.py`

---

## 1. Installed Vendor Library Behavior (Verified)
- Installed `yfinance` version: **`1.8.0`**.
- Both `yf.download(..., auto_adjust=True)` and `yf.Ticker(...).history(..., auto_adjust=True)` default to **`auto_adjust=True`** (returning split/dividend-adjusted OHLC).
- **Rule:** Every `yfinance` call in MIL MUST pass `auto_adjust=False` explicitly when writing to `ohlcv_daily` so raw unadjusted prices remain immutable (`ADR-0003`).

---

## 2. Source / Basis / Settlement / Eligibility Contract

| Provenance Class | Permitted Sources | `price_basis` | `data_status` | `is_synthetic` | `live_analytics` | `backtest` | `training` |
|---|---|---|---|---|---|---|---|
| `EXCHANGE_OFFICIAL` | `NSE_BHAVCOPY_ARCHIVE`, `nse_bhavcopy`, `nse_mcp`, `cm_udiff` | `RAW_EXCHANGE` | `final_settled` | `0` | `1` | `1` | `1` |
| `VENDOR_OBSERVED` | `yfinance`, `yfinance_backfill`, `YFINANCE_DYNAMIC_BACKFILL`, `yfinance_reconciled`, `yfinance_expander`, `yfinance_daemon` (`auto_adjust=False`) | `RAW_EXCHANGE` | `provisional_vendor` | `0` | `1` | `0` | `0` |
| `VENDOR_ADJUSTED` | Any vendor feed fetched with `auto_adjust=True` | `VENDOR_ADJUSTED` | `provisional_vendor` | `0` | `0` | `0` | `0` |
| `SYNTHETIC_FIXTURE` | `synthetic*` or `is_synthetic=1` | `SYNTHETIC` | `QUARANTINED` | `1` | `0` | `0` | `0` |
| `QUARANTINED` | Invalid OHLC (`H < max(O,C)`, `L > min(O,C)`, `<= 0`) or quarantined row | `RAW_EXCHANGE` / `SYNTHETIC` | `QUARANTINED` | `0` / `1` | `0` | `0` | `0` |

### Conflict & Upsert Precedence
1. **Atomic Metadata Sync:** Every `ON CONFLICT(symbol, trading_date, series) DO UPDATE` MUST update `source`, `retrieval_timestamp`, `data_status`, `provenance_class`, `price_basis`, `is_synthetic`, `is_eligible_for_live_analytics`, `is_eligible_for_backtest`, and `is_eligible_for_training`.
2. **Quarantine Wins:** Any incoming `QUARANTINED` or `is_synthetic=1` classification quarantines the row (`0, 0, 0`).
3. **Official Protection:** A `VENDOR_OBSERVED` (`provisional_vendor`) row MUST NOT overwrite an existing `EXCHANGE_OFFICIAL` (`final_settled`) row.
4. **Official Upgrade:** A validated `EXCHANGE_OFFICIAL` row upgrades a `VENDOR_OBSERVED` row to `final_settled` and `(1, 1, 1)`.

---

## 3. Downstream Reader Mandate
- **Factors / Screener (Live Analytics):** Filter `series = 'EQ'`, `COALESCE(is_synthetic, 0) = 0`, `COALESCE(is_eligible_for_live_analytics, 1) = 1`, `COALESCE(price_basis, 'RAW_EXCHANGE') != 'VENDOR_ADJUSTED'`, `COALESCE(data_status, '') != 'QUARANTINED'`.
- **Backtest / Calibration / ML Training (`sql_verified_research_filter`):** Fail closed unless `series = 'EQ'`, `COALESCE(is_synthetic, 0) = 0`, `COALESCE(is_eligible_for_*, 1) = 1`, `COALESCE(price_basis, 'RAW_EXCHANGE') = 'RAW_EXCHANGE'`, `provenance_class = 'EXCHANGE_OFFICIAL'`, `data_status IN ('final_settled', 'VERIFIED')`, non-vendor source, **and** a matching `securities_master` row exists with `listing_date <= trading_date <= delisting_date` (allowing `NULL` `delisting_date`). Apply `corporate_actions` / `corporate_action_adjustments` dynamically (`ADR-0003`).
- **`.milz` Archive Format (`v1.1` vs Legacy `v1.0`):**
  - `v1.1` stores a per-row `uint8` presence bitmask (`1=VWAP_OBSERVED`, `2=TRADES_OBSERVED`, `4=DELIV_OBSERVED`) so missing fields decode as `NaN` and remain distinguishable from genuine `0`.
  - Legacy `v1.0` archives lack presence metadata and previously encoded missing `trades_count`/`deliv_pct` as `0` and missing `vwap` as HLC3; therefore `MilzArchiveEngine` decodes `v1.0` microstructure fields (`vwap`, `trades_count`, `deliv_pct`) as `NaN` (excluded) until migrated/re-packed to `v1.1` via `FullSpectrumHarvester.pack_milz_archive()`.
