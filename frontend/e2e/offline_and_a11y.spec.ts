import { test, expect } from "@playwright/test";

test.describe("Phase 5/6 Offline Cache & Accessibility Invariants", () => {
  test("populates IndexedDB offline screener cache and falls back when API returns 503", async ({ page }) => {
    let failScreener = false;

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
        if (failScreener) {
          await route.fulfill({ status: 503, contentType: "application/json", body: JSON.stringify({ detail: "offline" }) });
          return;
        }
        await route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({
            as_of_date: "2026-12-11",
            total: 1,
            coverage: { eligible_count: 1, active_universe_count: 1, coverage_pct: 100 },
            results: [{
              symbol: "INFY",
              company_name: "Infosys Ltd",
              sector: "IT",
              close: 1850,
              sma_200: 1700,
              ret_1d: 0.01,
              ret_5d: 0.02,
              ret_20d: 0.05,
              blended_score: 0.81,
              score_60d: 82.0,
              roe_pct: 31.0,
              opm_pct: 24.0,
              debt_to_equity: 0.08,
              ttm_pe: 28.0,
              market_cap_cr: 750000,
              volume: 2000000,
              turnover: 3700000000,
              turnover_cr: 370.0,
              delivery_pct: 62.0,
              regime_label: "NORMAL",
              signal_verdict: "BUY",
            }],
          }),
        });
      } else {
        await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({}) });
      }
    });

    await page.goto("/");
    await page.waitForLoadState("networkidle");
    await expect(page.locator("text=INFY").first()).toBeVisible();

    // Verify IndexedDB snapshot was written
    const cachedCount = await page.evaluate(async () => {
      return await new Promise<number>((resolve) => {
        const req = window.indexedDB.open("mil-offline-cache", 1);
        req.onsuccess = () => {
          const db = req.result;
          const tx = db.transaction("screenerSnapshots", "readonly");
          const getAll = tx.objectStore("screenerSnapshots").getAll();
          getAll.onsuccess = () => resolve((getAll.result || []).length);
          getAll.onerror = () => resolve(0);
        };
        req.onerror = () => resolve(0);
      });
    });
    expect(cachedCount).toBeGreaterThan(0);

    // Simulate backend 503 and reload; cached INFY row should still render
    failScreener = true;
    await page.reload();
    await page.waitForLoadState("networkidle");
    await expect(page.locator("text=INFY").first()).toBeVisible();
  });

  test("exposes core accessibility landmarks and ARIA controls", async ({ page }) => {
    await page.route("**/api/auth/session", async (route) => {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ authenticated: true, configured: true }),
      });
    });
    await page.route("**/api/v1/**", async (route) => {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ results: [], presets: [], alerts: [] }) });
    });

    await page.goto("/");
    await page.waitForLoadState("networkidle");
    await expect(page.locator("header")).toBeVisible();
    await expect(page.locator("nav").first()).toBeVisible();
    await expect(page.locator("button[aria-label='Lock session']")).toBeVisible();
    await expect(page.locator("button[aria-label='Open Quant Copilot Committee']")).toBeVisible();
  });
});
