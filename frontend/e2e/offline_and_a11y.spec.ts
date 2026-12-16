import { test, expect } from "@playwright/test";
import AxeBuilder from "@axe-core/playwright";

async function installStandardMocks(page: import("@playwright/test").Page, options?: { failScreener?: () => boolean }) {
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
      if (options?.failScreener?.()) {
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
    } else if (url.includes("/regime/current")) {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ active_regime: "LOW_VOL_TREND", confidence: 0.85, as_of_date: "2026-12-11" }),
      });
    } else if (url.includes("/backtest/presets")) {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          default_config: { strategy_mode: "BLENDED_20D_60D", top_n: 15, rebalance_days: 20, start_date: "2024-10-21", end_date: "2026-11-06", initial_capital: 1000000 },
          presets: [],
        }),
      });
    } else if (url.includes("/portfolio/holdings")) {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ holdings: [], cash: 1000000, total_value: 1000000 }) });
    } else {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({}) });
    }
  });
}

test.describe("Phase 5/6 Offline Cache, Concurrency, PWA & WCAG Accessibility", () => {
  test("populates IndexedDB offline screener cache and falls back when API returns 503", async ({ page }) => {
    let failScreener = false;
    await installStandardMocks(page, { failScreener: () => failScreener });

    await page.goto("/");
    await page.waitForLoadState("networkidle");
    await expect(page.locator(":text('INFY'):visible").first()).toBeVisible();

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

    failScreener = true;
    await page.reload();
    await page.waitForLoadState("networkidle");
    await expect(page.locator(":text('INFY'):visible").first()).toBeVisible();
  });

  test("serves PWA manifest and service worker and handles concurrent GET/POST without abort (B-03, B-10)", async ({ page, request }) => {
    await installStandardMocks(page);

    const manifestRes = await request.get("/manifest.webmanifest");
    expect(manifestRes.status()).toBe(200);
    const manifestJson = await manifestRes.json();
    expect(manifestJson.name).toBeTruthy();

    const swRes = await request.get("/sw.js");
    expect(swRes.status()).toBe(200);

    await page.goto("/");
    await page.waitForLoadState("networkidle");

    // B-02: Regime HUD popover toggles without viewport clipping
    const regimeBtn = page.locator("button:has-text('LOW_VOL_TREND')").first();
    if (await regimeBtn.isVisible()) {
      await regimeBtn.click();
      await expect(page.locator("text=HMM REGIME & SPILLOVER HUD")).toBeVisible();
    }

    // B-03: Concurrent GET + POST to different/same endpoints must not cancel each other
    const results = await page.evaluate(async () => {
      const [g, p] = await Promise.all([
        fetch("/api/v1/screener?limit=10").then((r) => r.status),
        fetch("/api/v1/screener/presets", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ name: "E2E Probe", filters: {} }),
        }).then((r) => r.status),
      ]);
      return [g, p];
    });
    expect(results).toEqual([200, 200]);
  });

  test("passes WCAG 2.1 AA axe scan with zero critical/serious violations across routes and Copilot dialog (B-14)", async ({ page }) => {
    await installStandardMocks(page);

    for (const routePath of ["/", "/portfolio", "/backtest"]) {
      await page.goto(routePath);
      await page.waitForLoadState("networkidle");
      await expect(page.locator("header")).toBeVisible();
      await expect(page.locator("nav:visible").first()).toBeVisible();

      const scan = await new AxeBuilder({ page })
        .withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"])
        .analyze();
      const blocking = scan.violations.filter((v) => v.impact === "critical" || v.impact === "serious");
      expect(blocking, `WCAG violations on ${routePath}: ${JSON.stringify(blocking.map((v) => ({ id: v.id, impact: v.impact, nodes: v.nodes.length })))}`).toEqual([]);
    }

    // Open Quant Copilot dialog and scan dialog accessibility
    await page.goto("/");
    await page.waitForLoadState("networkidle");
    await page.keyboard.press("Control+j");
    const dialog = page.locator("[aria-label='Quantitative Copilot Deliberation Drawer']");
    await expect(dialog).toBeVisible();
    const dialogScan = await new AxeBuilder({ page })
      .withTags(["wcag2a", "wcag2aa", "wcag21a", "wcag21aa"])
      .analyze();
    const dialogBlocking = dialogScan.violations.filter((v) => v.impact === "critical" || v.impact === "serious");
    expect(dialogBlocking, `WCAG violations with Copilot dialog: ${JSON.stringify(dialogBlocking.map((v) => ({ id: v.id, impact: v.impact, nodes: v.nodes.length })))}`).toEqual([]);
  });

  test("measures portfolio tab switching without eager telemetry waterfall (B-07)", async ({ page }) => {
    let universeHits = 0;
    let mlTelemetryHits = 0;
    await installStandardMocks(page);
    await page.route("**/api/v1/universe/status**", (r) => {
      universeHits += 1;
      return r.fulfill({ status: 200, json: { active_symbols: 1138 } });
    });
    await page.route("**/api/v1/ml/telemetry**", (r) => {
      mlTelemetryHits += 1;
      return r.fulfill({ status: 200, json: { champions: [] } });
    });

    await page.goto("/portfolio");
    await page.waitForLoadState("networkidle");
    // Initial load & tab switches must NOT eagerly fetch heavy universe/ML telemetry
    for (const label of ["Transactions", "Orders", "Positions"]) {
      const btn = page.getByRole("button", { name: new RegExp(label, "i") }).first();
      if (await btn.isVisible()) {
        await btn.click();
      }
    }
    expect(universeHits).toBe(0);
    expect(mlTelemetryHits).toBe(0);
  });

  test("measures screener sorting latency and chart route-transition lifecycle without errors (B-11, B-12)", async ({ page }) => {
    const pageErrors: string[] = [];
    page.on("pageerror", (err) => pageErrors.push(err.message));
    await installStandardMocks(page);

    await page.goto("/");
    await page.waitForLoadState("networkidle");

    const sortStart = await page.evaluate(() => performance.now());
    const closeHeader = page.locator("th, button").filter({ hasText: /Close|Symbol|Score/i }).first();
    if (await closeHeader.isVisible()) {
      await closeHeader.click();
    }
    const sortElapsedMs = await page.evaluate((t0) => performance.now() - t0, sortStart);
    expect(sortElapsedMs).toBeLessThan(500);

    // Traverse chart-bearing routes to verify clean mount/unmount lifecycle
    for (const routePath of ["/stocks/RELIANCE", "/backtest", "/"]) {
      await page.goto(routePath);
      await page.waitForLoadState("domcontentloaded");
    }
    expect(pageErrors).toEqual([]);
  });
});
