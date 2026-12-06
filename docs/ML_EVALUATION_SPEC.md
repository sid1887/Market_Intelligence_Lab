# ML Tournament & Research Evaluation Specification (Phase 2)

**Governs:** `src/ml/labels/builder.py`, `src/ml/training/tournament.py`, `src/ml/registry/manager.py`  
**ADRs Enforced:** `ADR-0003` (Corporate-action adjusted total return), `ADR-0004` (`NIFTY 50 TRI` benchmark), `ADR-0008` (Matured excess return labels), `ADR-0009` (`t+1` open execution + Indian statutory delivery costs).

---

## 1. Label Specification (`MaturedForwardLabelBuilder`)
- **Price Series:** Corporate-action-adjusted `adj_close` (splits, bonuses, and cash dividends applied via `CorporateActionsManager.apply_adjustments_to_ohlcv(..., include_dividends=True)` on `sql_verified_research_filter` rows).
- **Benchmark:** Official `NIFTY 50 TRI` (`index_daily` where `index_name='NIFTY 50' AND index_type='TRI'`).
- **Horizon & Maturity:** $h \in \{5, 20, 60\}$ trading sessions. `target_date = calendar[idx + h]`. Labels are `matured=False` until `latest_settled_session >= target_date`.
- **Target:** `label_excess_ret_net = (adj_close[t+h] / adj_close[t] - 1) - (TRI[t+h] / TRI[t] - 1) - friction_drag`.

## 2. Executable Portfolio Evaluation (`evaluate_executable_portfolio`)
- **Signal Timestamp:** Session $t$ close (`trading_date`).
- **Entry Timing & Price:** Session $t+1$ open (`adj_open`, ADR-0009; no same-day close fallback). Signals lacking a valid $t+1$ open are skipped.
- **Position Overlap & Capital Constraint:** $1/h$ capital-constrained overlapping tranches. Each signal date $t$ allocates $1/h$ of portfolio equity equally across the top-quintile signals (`pred >= q80`), capped at `1.0x` gross exposure across $h$ active tranches.
- **Exit Rule & Missing-Bar Handling:** Scheduled exit at $t+h$ close (`adj_close`). Trades whose horizon extends past the end of the dataset (`idx + h >= len(calendar)`) are skipped (`n_skipped_incomplete_horizon`). Trades missing a verified close on the entry day or missing bars without explicit delisting evidence (`securities_master.delisting_date`) are marked unresolved (`n_unresolved_trades`) and excluded from PnL, setting `evaluation_valid = False` and blocking promotion (`UNRESOLVED_TRADES`). Positions with explicit `securities_master.delisting_date` on or before $t+h$ execute a documented last-verified-session exit (`n_early_exited_trades`).
- **Costs & Slippage:** `src/portfolio/fee_engine.py` statutory delivery schedule (0.10% STT buy/sell, 0.00297% NSE, 0.0001% SEBI, 0.015% buy stamp duty, 18% GST, DP charge on sell, plus 10 bps slippage).
- **Daily Return & Annualization:** Daily portfolio excess return $e_d = r_{\text{port}, d} - r_{\text{TRI}, d}$ computed across the **full OOS trading calendar** (`min_entry_idx` through `max_exit_idx`), including zero-exposure days (`port_ret = 0.0`, `e_d = -r_{\text{TRI}, d}`). Every expected OOS session must have a valid single-session benchmark return (`calendar[idx_e - 1] -> d_str`); any missing benchmark session sets `n_missing_benchmark_days > 0`, `evaluation_valid = False`, `dsr_valid = False`, and blocks promotion (`MISSING_BENCHMARK_DAYS`).
  $$\text{Sharpe} = \frac{\bar{e}_d}{s_{e_d}} \sqrt{252}$$
  (Overlapping $h$-day outcome means scaled by $\sqrt{252/h}$ are **prohibited**.)
- **Multiple-Testing Safeguard:** `compute_newey_west_hac_dsr` (`src/ml/validation/purged_cpcv.py`) evaluated on the daily excess return series across cumulative evaluated trials recorded in `ml_trial_ledger` (including failed/unregistered runs). Requires at least `MIN_DSR_EVAL_DAYS = 60` daily excess return observations (`dsr_valid = True`, `n_missing_benchmark_days == 0`) and `hac_dsr >= MIN_HAC_DSR (0.50)`.

## 3. Walk-Forward Split & Promotion Gate
- **Purging & Embargo:** Every training observation must satisfy `trading_date <= train_cutoff` **and** `target_date < test_start`.
- **Baseline Comparison:** Candidate must beat an executable deterministic baseline (`baseline_sharpe`) and report per-fold IC, per-fold executable Sharpe, sample count, and benchmark identity.
- **Minimum Coverage & Fail-Closed DSR Gate:** Requires `oos_samples >= 100`, `oos_dates >= 20`, `n_excess_days >= 60` (`dsr_valid = True`), and `hac_dsr >= 0.50` (plus `ic > min_ic_hurdle`, `portfolio_sharpe > min_sharpe_hurdle`, `portfolio_sharpe > baseline_sharpe`, and valid SHA-256 artifact checksum). When benchmark coverage is sparse or `< 60` daily excess return observations exist, promotion fails closed with `status = "NOT_PROMOTED"` and an explicit `promotion_reason` (`INSUFFICIENT_DSR_OBSERVATIONS` / `BELOW_HAC_DSR_HURDLE`).
