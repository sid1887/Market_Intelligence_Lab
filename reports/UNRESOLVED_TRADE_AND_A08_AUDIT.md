# Unresolved Selected Trades & Policy Calibration (`A-08`) Audit Report

**Scope:** Read-only audit against Part A `data/market_lab.db` (`659,279` research-eligible official OHLCV rows across `1,147` symbols through `2026-12-24`; SHA-256 unchanged). No production writes, no vendor-adjusted substitution, and no relaxation of promotion gates.

---

## 1. Unresolved Selected Trades (`scripts/audit_unresolved_trades.py`)

Reproduced `WalkForwardMLTrainer` (`Ridge`, `alpha=1.0`, 5 purged walk-forward folds) across `5D`, `20D`, and `60D` horizons against `evaluate_executable_portfolio`:

| Horizon | Symbol | Signal Date | Entry Date | Expected Exit | Missing Session(s) | Existing DB Provenance on Missing Dates | `is_active` | `delisting_date` | CA in Window | Gap Classification |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | ---: | :--- | :--- | :--- |
| **5D** | `ARTNIRMAN` | `2026-11-04` | `2026-11-05` | `2026-11-11` | `2026-11-08` (Muhurat) | *No rows* | `1` | `None` | `[]` | `NO_ROW_GAP` (genuine missing official bar) |
| **20D** | `ARTNIRMAN` | `2025-12-24` | `2025-12-26` | `2026-01-23` | `2026-01-09`, `2026-01-14` | `VENDOR_ADJUSTED` (`close=47.05`, `47.0`) | `1` | `None` | `[]` | `NON_OFFICIAL_OR_INELIGIBLE_PROVENANCE` |
| **20D** | `HALEOSLABS` | `2026-08-05..11` (`5` signals) | `2026-08-06..12` | `2026-09-02..08` | `2026-08-20` | `VENDOR_ADJUSTED` (`close=1456.4`) | `1` | `None` | `[]` | `NON_OFFICIAL_OR_INELIGIBLE_PROVENANCE` |
| **60D** | `DBREALTY` | `2025-05-12`, `2025-07-02` (`2` signals) | `2025-05-13`, `2025-07-03` | `2025-08-04`, `2025-09-26` | `2025-07-18..31` (`10` sessions) | `VENDOR_ADJUSTED` (`close=178.11..199.47`) | `1` | `None` | `[]` | `NON_OFFICIAL_OR_INELIGIBLE_PROVENANCE` |
| **60D** | `ARTNIRMAN` | `2025-12-22`, `2025-12-31` (`2` signals) | `2025-12-23`, `2026-01-01` | `2026-03-19`, `2026-03-30` | `2026-01-09`, `2026-01-14` | `VENDOR_ADJUSTED` (`close=47.05`, `47.0`) | `1` | `None` | `[]` | `NON_OFFICIAL_OR_INELIGIBLE_PROVENANCE` |

### Determination
- **Zero evaluator bugs:** All `1` (`5D`), `6` (`20D`), and `4` (`60D`) unresolved selected trades are genuine data/provenance gaps (`sql_verified_research_filter` intentionally rejects `VENDOR_ADJUSTED` rows, and `2026-11-08` has no `ARTNIRMAN` bar).
- **Required closure path:** Only an authorized official NSE Bhavcopy / exchange-official backfill (or explicit documented exclusion of incomplete symbols from the tradeable universe) can close these gaps; fail-closed `evaluation_valid = False` behavior is preserved.

---

## 2. Policy Calibration & Conformal Cones (`A-08`, Read-Only on Part A DB)

### 2.1 Conformal Cones Corporate-Action Fix (`src/quant/conformal_cones.py`)
- **Defect fixed:** `calibrate_and_export_conformal_cones` previously selected raw `close` without applying corporate-action split/bonus/dividend adjustments, exposing residual quantiles to unadjusted split drops.
- **Fix:** Selected `COALESCE(NULLIF(adj_close, 0), close)` and applied `CorporateActionsManager.apply_adjustments_to_ohlcv(..., include_dividends=True)` before computing rolling volatility and forward `h`-day residuals (verified by `test_conformal_cones_adjusts_for_stock_splits`).
- **Post-fix Part A measurement (active regime `HIGH_VOL_CHOP`, all 9 cells `CALIBRATED`):**
  - `LOW_VOL_TREND`: `5D` `cov80=0.7933` (`q80=1.2733`), `10D` `0.7957` (`1.2838`), `20D` `0.8123` (`1.3208`)
  - `HIGH_VOL_CHOP`: `5D` `cov80=0.8015` (`q80=1.3319`), `10D` `0.7981` (`1.3230`), `20D` `0.7869` (`1.3459`)
  - `STRESS_DRAWDOWN`: `5D` `cov80=0.8183` (`q80=1.2787`), `10D` `0.8310` (`1.3584`), `20D` `0.8438` (`1.3815`)

### 2.2 `HOLD_CASH` / `ABSTAIN_CASH` Policy Grid & Purged Chronological Study (`src/quant/policy_optimizer.py`, `scripts/study_a08_policy_calibration.py`)
- **Runtime source & artifact status:**
  - `src/quant/policy_optimizer.py` (`v1.1.0`) includes canonical `DEFAULT_SLIPPAGE_RATE` (`10 bps` per side / `20 bps` round-trip) plus statutory `PROFILE_ZERO` friction, and resolves return history in order: `MILZ_EQUITY_PANEL` (when `milz_path` exists — note `data/archive/bhavcopy_10y.milz` exists on disk with `585,019` verified rows ending `2026-11-20`) -> `SQLITE_EQUITY_PANEL` (top `100` most-represented `EXCHANGE_OFFICIAL` symbols with `CorporateActionsManager` adjustments) -> `NIFTY_50_INDEX` proxy.
  - The tracked `data/models/optimal_execution_policy.json` (`2026-11-25`, `v1.0.0`) predates `action_mode` (`LEGACY_NO_ACTION_MODE`); live regeneration remains authorization-gated.
- **Consumer enforcement & validation fixes:**
  - `load_optimal_execution_policy_with_status` (`src/quant/policy_optimizer.py`) validates schema version, `payload_sha256` integrity (`POLICY_CHECKSUM_MISMATCH` when present), `generated_at` freshness, authoritative source (`MILZ_EQUITY_PANEL` / `SQLITE_EQUITY_PANEL`), valid regime, bounded ticket size (`[500, 10_000_000]` mapped to nearest tier `mapped_ticket_tier`), and uses path+`mtime_ns` cache keying.
  - `FrictionAwarePositionSizer` (`src/portfolio/position_sizer.py`) defaults `fail_closed_on_missing_policy=True` so production callers (`MultiAgentDeliberationEngine` — the sole production constructor) fail closed on missing, stale, malformed, checksum-mismatched, non-authoritative, or `LEGACY_NO_ACTION_MODE` policies, and vetoes `ABSTAIN_CASH` (`POLICY_ABSTAIN_CASH`, `can_trade=False`, `verdict="NO_TRADE"`). Non-production unit tests (`TestFrictionAwarePositionSizer`) opt out explicitly with `fail_closed_on_missing_policy=False`.
  - `WalkForwardMLTrainer.predict_for_symbol` (`src/quant/ml_trainer.py`) and `GET /api/v1/regime/status` (`src/api/main.py`) surface `execution_policy` (`action_mode`, `status`).
- **Reproducible lookahead-free purged Part A study (`scripts/study_a08_policy_calibration.py`, read-only `SQLITE_EQUITY_PANEL`):**
  - **Four distinct chronological windows (zero lookahead):**
    - **HMM Fit Window:** `2007-10-16..2026-03-25` (`4,525` NIFTY 50 `index_daily` sessions strictly `<= cal_end_date`, `CALIBRATION_PREFIX_FIT_FORWARD_FILTER`). Pre-2024 index history is used only to estimate the 3-state Gaussian HMM regime parameters across multiple market cycles (`<= cal_end_date`); no policy thresholds use pre-2024 equity data. Evaluation features (`> 2026-03-25`) pass only through `forward_filter` after HMM parameters are fixed.
    - **Policy Calibration Window:** `2024-01-01..2026-03-25` (`553` `EXCHANGE_OFFICIAL` equity sessions; universe frozen strictly on `<= 2026-03-25` with `min_cal_sessions=120`: `1,147` DB symbols -> `1,012` in calibration -> `960` eligible [`52` excluded for `<120` sessions] -> top `100` frozen [`860` rank overflow]).
    - **Purge Interval:** `30` trading sessions (`2026-03-26..2026-05-13`, `>= max(H_GRID)=30` so no calibration forward label touches evaluation).
    - **Untouched Evaluation Window:** `2026-05-14..2026-12-24` (`155` sessions). Candidate exported to `/tmp/optimal_execution_policy_parta_candidate.json` (`consumer_verify_high_vol_chop_5000`: `status="OK"`, `action_mode="ABSTAIN_CASH"`).
  - **`HIGH_VOL_CHOP` (`85` eval sessions, `8,260` obs, `SUFFICIENT`):** Calibration selected `ABSTAIN_CASH` (`cal_ev = -1.879%..-1.086%`). Canonical gated outcome took no trades (`action_rate=0.0`, `net_ev=0.0%`). The always-active counterfactual (`2,753..3,159` positive vs `5,507..5,101` negative trades) had negative average net return across all 4 tickets: `-1.300%` (`₹2.5k`, BB 95% CI `[-2.456%, +0.236%]`, `Sharpe=-0.2046`), `-0.889%` (`₹5k`, `[-2.045%, +0.647%]`), `-0.643%` (`₹10k`, `[-1.799%, +0.893%]`), `-0.507%` (`₹25k`, `[-1.663%, +1.029%]`), `p05_dd=-11.662%` (fixed `(2.0, 1.5, 20)` counterfactual: `-1.681%..-0.888%`).
  - **`LOW_VOL_TREND` (`23` eval sessions, `2,252` obs, `SPARSE_INSUFFICIENT_EVIDENCE`):** Calibration selected `ACTIVE` (`cal_ev = +0.379%..+1.172%`). Evaluation had only `23 < 30` sessions (`SPARSE_INSUFFICIENT_EVIDENCE`): counterfactual net EV `-0.390%` (`₹2.5k`), `+0.020%` (`₹5k`), `+0.267%` (`₹10k`), `+0.402%` (`₹25k`).
  - **`STRESS_DRAWDOWN` (`17` eval sessions, `1,659` obs, `SPARSE_INSUFFICIENT_EVIDENCE`):** Calibration selected `ACTIVE` (`cal_ev = +9.818%..+10.610%`). Evaluation had only `17 < 30` sessions (`SPARSE_INSUFFICIENT_EVIDENCE`): counterfactual net EV `+1.557%..+2.350%`.
  - **Statistical note:** Uncertainty intervals use moving-block bootstrap (`block_len=H`, `500` resamples) over daily session means; overlapping `H`-day forward labels still limit nominal CI precision, and neither sparse cell (`23` or `17` sessions) is promoted. This is a historical counterfactual for this exact split and assumptions, not a guarantee of future return.
- **Remaining `A-08` gate:** Live `HOLD_CASH` / `optimal_execution_policy.json` artifact regeneration (`data/models/`) and post-deploy verification remain authorization-gated.
