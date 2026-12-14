import { test, expect } from "@playwright/test";

test.describe("Backtest Date Range Controls (B-06)", () => {
  test("selecting custom Start Date and End Date updates the submitted backtest payload", async ({ page }) => {
    const capturedPayloads: Array<Record<string, unknown>> = [];

    await page.route("**/api/auth/session", async (route) => {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ authenticated: true, configured: true }),
      });
    });

    await page.route("**/api/v1/backtest/presets", async (route) => {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          default_config: {
            strategy_mode: "BLENDED_20D_60D",
            top_n: 15,
            rebalance_days: 20,
            start_date: "2024-10-21",
            end_date: "2026-11-06",
            initial_capital: 1000000,
          },
          presets: [],
        }),
      });
    });

    await page.route("**/api/v1/backtest/run", async (route) => {
      const postData = route.request().postDataJSON() as Record<string, unknown>;
      capturedPayloads.push(postData);
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          metrics: {
            portfolio: {
              initial_value: 1000000,
              final_value: 1120000,
              total_return_pct: 12.0,
              cagr_pct: 10.5,
              annualized_volatility_pct: 14.2,
              sharpe_ratio: 1.15,
              sortino_ratio: 1.55,
              calmar_ratio: 1.4,
              max_drawdown_pct: 7.5,
              mdd_duration_days: 25,
              alpha_pct: 3.1,
              beta: 0.85,
              win_rate_pct: 60.0,
              turnover_pct: 40.0,
              total_friction_inr: 1500,
              stt_paid_inr: 800,
              dp_charges_paid_inr: 100,
              turnover_charges_paid_inr: 100,
              slippage_cost_inr: 500,
            },
            benchmark: {
              initial_value: 1000000,
              final_value: 1080000,
              total_return_pct: 8.0,
              cagr_pct: 7.0,
              annualized_volatility_pct: 13.0,
              sharpe_ratio: 0.8,
              sortino_ratio: 1.1,
              calmar_ratio: 0.9,
              max_drawdown_pct: 8.5,
            },
            simulation: {
              start_date: String(postData.start_date),
              end_date: String(postData.end_date),
              total_trading_days: 200,
              calendar_years: 1.0,
              risk_free_rate_pct: 6.5,
            },
          },
          equity_curve: [],
          rebalance_log: [],
        }),
      });
    });

    await page.goto("/backtest");

    const startInput = page.locator("#backtest-start-date");
    const endInput = page.locator("#backtest-end-date");
    await expect(startInput).toBeVisible();
    await expect(endInput).toBeVisible();

    await startInput.fill("2025-02-03");
    await endInput.fill("2026-06-15");

    const runButton = page.locator("button:has-text('Run Simulation')");
    await expect(runButton).toBeEnabled();
    await runButton.click();

    await expect.poll(() => capturedPayloads.length).toBeGreaterThan(0);
    const latest = capturedPayloads[capturedPayloads.length - 1];
    expect(latest.start_date).toBe("2025-02-03");
    expect(latest.end_date).toBe("2026-06-15");
  });
});
