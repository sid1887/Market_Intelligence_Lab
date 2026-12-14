/**
 * Market Intelligence Lab — End-to-End Playwright Test Suite
 * Workstream A9 — Critical user interaction journeys & validation invariants
 */

import { test, expect } from "@playwright/test";

test.describe("MIL Cockpit Critical Paths", () => {
  test.beforeEach(async ({ page }) => {
    await page.route("**/api/auth/session", async (route) => {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ authenticated: true, configured: true }),
      });
    });
    await page.route("**/api/v1/**", async (route) => {
      const url = route.request().url();
      if (url.includes("/screener/presets") || url.includes("/alerts/outbox")) {
        await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ presets: [], alerts: [] }) });
      } else if (url.includes("/screener")) {
        await route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({
            as_of_date: "2026-12-11",
            total: 1,
            coverage: { eligible_count: 1, active_universe_count: 1, coverage_pct: 100 },
            results: [{
              symbol: "ITC",
              company_name: "ITC Ltd",
              sector: "FMCG",
              close: 450,
              sma_200: 420,
              ret_1d: 0.01,
              ret_5d: 0.02,
              ret_20d: 0.04,
              blended_score: 0.72,
              score_60d: 75.0,
              roe_pct: 28.5,
              opm_pct: 32.0,
              debt_to_equity: 0.05,
              ttm_pe: 24.0,
              market_cap_cr: 560000,
              volume: 1000000,
              turnover: 450000000,
              turnover_cr: 45.0,
              delivery_pct: 55.0,
              regime_label: "NORMAL",
              signal_verdict: "HOLD",
            }],
          }),
        });
      } else if (url.includes("/stocks/ITC/bundle")) {
        await route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({
            symbol: "ITC",
            company_name: "ITC Ltd",
            sector: "FMCG",
            as_of_date: "2026-12-11",
            latest_price: 450,
            ohlcv: [],
            factors: {},
            fundamentals: {},
          }),
        });
      } else if (url.includes("/regime/current")) {
        await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ regime: "BULL_TREND", confidence: 0.85, as_of_date: "2026-12-11" }) });
      } else if (url.includes("/portfolio/holdings")) {
        await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ holdings: [], cash: 1000000, total_value: 1000000 }) });
      } else if (url.includes("/backtest/presets")) {
        await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ default_config: { strategy_mode: "BLENDED_20D_60D", top_n: 15, rebalance_days: 20, start_date: "2024-10-21", end_date: "2026-11-06", initial_capital: 1000000 }, presets: [] }) });
      } else {
        await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({}) });
      }
    });
    await page.goto("/");
    await page.waitForLoadState("networkidle");
  });

  test("should render the cockpit header and brand identity", async ({ page }) => {
    await expect(page.locator("text=MIL.QUANT")).toBeVisible();
    await expect(page.locator("text=V8")).toBeVisible();
  });

  test("should toggle view modes: table, heatmap, and cards", async ({ page }) => {
    // 1. Default table view
    const tableButton = page.locator("button[aria-label='Table view mode']");
    await expect(tableButton).toBeVisible();

    // 2. Switch to Cards mode (L1)
    const cardsButton = page.locator("button[aria-label='Cards view mode']");
    await expect(cardsButton).toBeVisible();
    await cardsButton.click();
    await expect(page).toHaveURL(/view=cards/);

    // 3. Switch to Heatmap mode
    const heatmapButton = page.locator("button[aria-label='Heatmap view mode']");
    await expect(heatmapButton).toBeVisible();
    await heatmapButton.click();
    await expect(page).toHaveURL(/view=heatmap/);
  });

  test("should open Command Palette via ⌘K shortcut", async ({ page }) => {
    await page.keyboard.press("Meta+k");
    const searchInput = page.locator("input[placeholder*='Search']");
    await expect(searchInput).toBeVisible();
  });

  test("should open Quant Copilot drawer via ⌘J shortcut", async ({ page }) => {
    await page.keyboard.press("Control+j");
    await expect(page.locator("[aria-label='Quantitative Copilot Deliberation Drawer']")).toBeVisible();
  });

  test("should navigate to Portfolio and verify positions blotter", async ({ page }) => {
    await page.click("a[href='/portfolio']");
    await expect(page).toHaveURL("/portfolio");
    await expect(page.locator("text=Portfolio Command Center")).toBeVisible();
  });

  test("should navigate to Backtest terminal and verify strategy presets", async ({ page }) => {
    await page.click("a[href='/backtest']");
    await expect(page).toHaveURL(/\/backtest/);
    await expect(page.locator("text=Institutional Backtesting & Analytics")).toBeVisible();
  });
});
