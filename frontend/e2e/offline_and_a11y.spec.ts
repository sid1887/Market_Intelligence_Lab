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

  test("handles /history 202 INGESTING without caching, polls /status to READY, and renders verified candles (C-07)", async ({ page }) => {
    const pageErrors: string[] = [];
    page.on("pageerror", (err) => pageErrors.push(err.message));

    await installStandardMocks(page);

    let historyCalls = 0;
    let statusCalls = 0;

    await page.route("**/api/v1/stocks/ZERO202/memo**", (r) =>
      r.fulfill({ status: 404, json: { detail: "Memo pending" } })
    );
    await page.route("**/api/v1/stocks/ZERO202/history**", (r) => {
      historyCalls += 1;
      if (historyCalls === 1) {
        return r.fulfill({
          status: 202,
          json: {
            status: "INGESTING",
            symbol: "ZERO202",
            message: "Ingesting exchange price history...",
            progress_pct: 25,
            step: "QUEUED",
          },
        });
      }
      return r.fulfill({
        status: 200,
        json: [
          { time: "2026-12-10", open: 100, high: 105, low: 99, close: 104, volume: 1000, provenance_class: "EXCHANGE_OFFICIAL", is_synthetic: false },
          { time: "2026-12-11", open: 999, high: 999, low: 999, close: 999, volume: 1, provenance_class: "VENDOR_SECONDARY", is_synthetic: true },
        ],
      });
    });
    await page.route("**/api/v1/stocks/ZERO202/status**", (r) => {
      statusCalls += 1;
      if (statusCalls === 1) {
        return r.fulfill({ status: 200, json: { symbol: "ZERO202", status: "INGESTING", progress_pct: 60 } });
      }
      return r.fulfill({ status: 200, json: { symbol: "ZERO202", status: "READY", progress_pct: 100 } });
    });

    await page.goto("/?quickInspect=ZERO202");
    await expect(page.getByText(/Ingesting exchange price history/i)).toBeVisible();

    // Verify 202 INGESTING response was NOT cached in sessionStorage L2 cache
    const cachedIngesting = await page.evaluate(() => {
      for (let i = 0; i < sessionStorage.length; i += 1) {
        const k = sessionStorage.key(i);
        if (k && k.includes("ZERO202/history")) {
          return sessionStorage.getItem(k);
        }
      }
      return null;
    });
    expect(cachedIngesting).toBeNull();

    // Wait for polling to complete and verified candles to render (synthetic 999 bar excluded)
    await expect(page.getByText("High: ₹105.00 | Low: ₹99.00")).toBeVisible({ timeout: 10000 });
    expect(statusCalls).toBeGreaterThanOrEqual(2);
    expect(historyCalls).toBe(2);
    expect(pageErrors).toEqual([]);
  });

  test("renders sparse 200 Candle[] and unknown 404 in QuickInspectDrawer without polling /status (C-07)", async ({ page }) => {
    const pageErrors: string[] = [];
    page.on("pageerror", (err) => pageErrors.push(err.message));

    await installStandardMocks(page);
    let statusHits = 0;
    await page.route("**/api/v1/stocks/*/status**", (r) => {
      statusHits += 1;
      return r.fulfill({ status: 200, json: { status: "READY" } });
    });
    await page.route("**/api/v1/stocks/SPARSE200/memo**", (r) =>
      r.fulfill({
        status: 200,
        json: {
          symbol: "SPARSE200",
          company_name: "Sparse Corp",
          verdict: "HOLD",
          institutional_conviction_score: 62,
          health_checklist: [],
          bull_case: ["Steady margins"],
          bear_case: ["Thin history"],
          key_metrics: { current_price: 210 },
        },
      })
    );
    await page.route("**/api/v1/stocks/SPARSE200/history**", (r) =>
      r.fulfill({
        status: 200,
        json: [
          { time: "2026-12-10", open: 200, high: 215, low: 198, close: 210, volume: 5000, is_synthetic: false },
          { time: "2026-12-11", open: 210, high: 218, low: 205, close: 212, volume: 6000, is_synthetic: false },
        ],
      })
    );

    await page.goto("/?quickInspect=SPARSE200");
    await expect(page.getByText("High: ₹218.00 | Low: ₹198.00")).toBeVisible();
    expect(statusHits).toBe(0);

    // Unknown symbol 404 case
    await page.route("**/api/v1/stocks/UNKNOWN404/memo**", (r) =>
      r.fulfill({ status: 404, json: { detail: "Symbol not found" } })
    );
    await page.route("**/api/v1/stocks/UNKNOWN404/history**", (r) =>
      r.fulfill({ status: 404, json: { detail: "No price history found" } })
    );

    await page.goto("/?quickInspect=UNKNOWN404");
    await expect(page.getByText(/Symbol not found|No price history found|Failed to load/i)).toBeVisible();
    expect(statusHits).toBe(0);
    expect(pageErrors).toEqual([]);
  });

  test("stops polling and shows unavailable state when ingestion completes without verified candles (C-07)", async ({ page }) => {
    const pageErrors: string[] = [];
    page.on("pageerror", (err) => pageErrors.push(err.message));

    await installStandardMocks(page);
    let historyCalls = 0;
    let statusCalls = 0;

    await page.route("**/api/v1/stocks/QUAR202/memo**", (r) =>
      r.fulfill({ status: 404, json: { detail: "Memo unavailable" } })
    );
    await page.route("**/api/v1/stocks/QUAR202/history**", (r) => {
      historyCalls += 1;
      return r.fulfill({
        status: 202,
        json: { status: "INGESTING", symbol: "QUAR202", message: "Ingesting exchange price history..." },
      });
    });
    await page.route("**/api/v1/stocks/QUAR202/status**", (r) => {
      statusCalls += 1;
      return r.fulfill({
        status: 200,
        json: {
          symbol: "QUAR202",
          status: "NO_VERIFIED_HISTORY",
          verified_history_ready: false,
          quarantined_only: true,
          ingestion_completed: true,
          detail: "Verified history unavailable (quarantined rows only).",
        },
      });
    });

    await page.goto("/?quickInspect=QUAR202");
    await expect(page.getByText(/Verified history unavailable/i)).toBeVisible({ timeout: 10000 });
    await expect(page.getByRole("button", { name: /Retry History/i })).toBeVisible();
    expect(statusCalls).toBe(1);
    expect(historyCalls).toBe(1);
    expect(pageErrors).toEqual([]);
  });

  test("verifies client-side navigation, mobile inspector Back/Forward, and ?symbol= deep links (B-10)", async ({ page, isMobile }) => {
    const pageErrors: string[] = [];
    page.on("pageerror", (err) => pageErrors.push(err.message));

    await installStandardMocks(page);

    if (isMobile) {
      // 1. Direct load with ?symbol=RELIANCE selects symbol without auto-opening mobile inspector or pushing overlay history
      await page.goto("/?symbol=RELIANCE");
      await page.waitForLoadState("networkidle");
      await expect(page).toHaveURL(/symbol=RELIANCE/);
      await expect(page.getByRole("button", { name: "Back to Screener" })).toBeHidden();

      // 2. Direct load with ?symbol=RELIANCE&inspect=1 opens mobile inspector slide-over
      await page.goto("/?symbol=RELIANCE&inspect=1");
      await page.waitForLoadState("networkidle");
      await expect(page.getByRole("button", { name: "Back to Screener" })).toBeVisible();
      await expect(page.getByText("RELIANCE").locator("visible=true").first()).toBeVisible();
    }

    // 3. In-app client-side UI navigation & Back/Forward stack
    await page.goto("/");
    await page.waitForLoadState("networkidle");

    if (isMobile) {
      const lenBefore = await page.evaluate(() => window.history.length);

      // Click INFY row in screener to open Mobile Inspector via UI
      await page.getByText("INFY").first().click();
      await expect(page.getByRole("button", { name: "Back to Screener" })).toBeVisible();
      const lenAfterOpen = await page.evaluate(() => window.history.length);
      expect(lenAfterOpen).toBe(lenBefore + 1);

      // Browser Back closes Mobile Inspector without leaving cockpit
      await page.goBack();
      await expect(page.getByRole("button", { name: "Back to Screener" })).toBeHidden();
      await expect(page).toHaveURL(/\/(\?.*)?$/);
      expect(await page.evaluate(() => window.history.length)).toBe(lenAfterOpen);

      // Browser Forward reopens Mobile Inspector for the same symbol without duplicate history entries
      await page.goForward();
      await expect(page.getByRole("button", { name: "Back to Screener" })).toBeVisible();
      await expect(page.getByText("INFY").locator("visible=true").first()).toBeVisible();
      await expect(page).toHaveURL(/\/(\?.*)?$/);
      expect(await page.evaluate(() => window.history.length)).toBe(lenAfterOpen);

      // Close via Back before route navigation
      await page.goBack();
      await expect(page.getByRole("button", { name: "Back to Screener" })).toBeHidden();
    }

    // Client-side <Link> navigation: / -> /portfolio -> /backtest
    await page.locator("a[href='/portfolio']:visible").first().click();
    await expect(page).toHaveURL(/\/portfolio/);
    await expect(page.locator("text=Portfolio Command Center")).toBeVisible();
    await page.getByRole("link", { name: "Backtest" }).click();
    await expect(page).toHaveURL(/\/backtest/);
    await expect(page.locator("text=Institutional Backtesting & Analytics")).toBeVisible();

    // Browser Back / Forward preserves route stack cleanly
    await page.goBack();
    await expect(page).toHaveURL(/\/portfolio/);
    await page.goBack();
    await expect(page).toHaveURL(/\/(\?.*)?$/);
    await page.goForward();
    await expect(page).toHaveURL(/\/portfolio/);
    expect(pageErrors).toEqual([]);
  });

  test("verifies deterministic chart.remove() disposal across client-side transitions and no global in normal mode (B-12)", async ({ page, isMobile }) => {
    const pageErrors: string[] = [];
    page.on("pageerror", (err) => pageErrors.push(err.message));

    await installStandardMocks(page);
    await page.route("**/api/v1/stocks/*/tearsheet**", (r) =>
      r.fulfill({
        status: 200,
        json: {
          symbol: r.request().url().includes("/TCS/") ? "TCS" : "RELIANCE",
          company_name: r.request().url().includes("/TCS/") ? "TCS Ltd" : "Reliance Industries",
          sector: "Energy",
          as_of_date: "2026-12-11",
          latest_ohlcv: { trading_date: "2026-12-11", open: 1295, high: 1310, low: 1290, close: 1300, volume: 1000000 },
          technicals: {
            sma_20: 1280,
            sma_50: 1250,
            sma_200: 1200,
            ret_1d: 0.01,
            ret_1d_pct: 1.0,
            ret_5d: 0.02,
            ret_20d: 0.05,
            beta_60d_nifty: 1.05,
            dist_sma200_pct: 8.3,
            delivery_pct: 58.0,
            turnover_cr: 130.0,
            volume_ratio_20d: 1.2,
            pct_from_52w_high: -3.2,
            volume_zscore_50d: 0.8,
            volatility_annualized: 0.22,
          },
          fundamentals: { ttm_pe: 25, roe_pct: 12, debt_to_equity: 0.4, opm_pct: 15 },
          history: [
            { time: "2026-12-09", open: 1280, high: 1295, low: 1275, close: 1290, volume: 900000, is_synthetic: false },
            { time: "2026-12-10", open: 1290, high: 1305, low: 1285, close: 1295, volume: 950000, is_synthetic: false },
            { time: "2026-12-11", open: 1295, high: 1310, low: 1290, close: 1300, volume: 1000000, is_synthetic: false },
          ],
          disclosures: [],
          quarterly_statements: [],
        },
      })
    );
    await page.route("**/api/v1/stocks/*/forecast**", (r) => r.fulfill({ status: 404, json: { detail: "none" } }));
    await page.route("**/api/v1/stocks/*/memo**", (r) => r.fulfill({ status: 404, json: { detail: "none" } }));
    await page.route("**/api/v1/stocks/*/news**", (r) => r.fulfill({ status: 200, json: [] }));
    await page.route("**/api/v1/backtest/compare", (r) =>
      r.fulfill({
        status: 200,
        json: {
          start_date: "2024-10-21",
          end_date: "2026-12-11",
          benchmark_symbol: "BENCHMARK",
          symbols: ["TCS", "INFY", "HCLTECH"],
          normalized_series: [
            { date: "2026-12-09", TCS: 100, INFY: 100, HCLTECH: 100, BENCHMARK: 100, EW_BASKET: 100 },
            { date: "2026-12-10", TCS: 102, INFY: 101, HCLTECH: 101.5, BENCHMARK: 100.5, EW_BASKET: 101.5 },
            { date: "2026-12-11", TCS: 103, INFY: 101.5, HCLTECH: 102, BENCHMARK: 101, EW_BASKET: 102.1 },
          ],
          drawdown_series: [
            { date: "2026-12-09", TCS: 0, INFY: 0, HCLTECH: 0, BENCHMARK: 0, EW_BASKET: 0 },
            { date: "2026-12-10", TCS: 0, INFY: 0, HCLTECH: 0, BENCHMARK: 0, EW_BASKET: 0 },
            { date: "2026-12-11", TCS: 0, INFY: 0, HCLTECH: 0, BENCHMARK: 0, EW_BASKET: 0 },
          ],
          comparison_metrics: {
            TCS: {
              symbol: "TCS",
              company_name: "TCS",
              sector: "IT",
              total_return_pct: 3.0,
              cagr_pct: 12.0,
              annualized_volatility_pct: 14.0,
              sharpe_ratio: 1.1,
              max_drawdown_pct: 4.0,
              beta_to_bench: 0.9,
            },
            INFY: {
              symbol: "INFY",
              company_name: "INFY",
              sector: "IT",
              total_return_pct: 1.5,
              cagr_pct: 8.0,
              annualized_volatility_pct: 15.0,
              sharpe_ratio: 0.8,
              max_drawdown_pct: 5.0,
              beta_to_bench: 1.0,
            },
            HCLTECH: {
              symbol: "HCLTECH",
              company_name: "HCLTECH",
              sector: "IT",
              total_return_pct: 2.0,
              cagr_pct: 9.0,
              annualized_volatility_pct: 14.5,
              sharpe_ratio: 0.9,
              max_drawdown_pct: 4.5,
              beta_to_bench: 0.95,
            },
          },
          correlation_matrix: {
            TCS: { TCS: 1, INFY: 0.7, HCLTECH: 0.65 },
            INFY: { TCS: 0.7, INFY: 1, HCLTECH: 0.68 },
            HCLTECH: { TCS: 0.65, INFY: 0.68, HCLTECH: 1 },
          },
          radar_scores: {
            TCS: { quality: 80, momentum: 75, trend: 70, volatility: 65 },
            INFY: { quality: 78, momentum: 68, trend: 65, volatility: 60 },
            HCLTECH: { quality: 76, momentum: 70, trend: 68, volatility: 62 },
          },
        },
      })
    );
    await page.route("**/api/v1/backtest/run", (r) =>
      r.fulfill({
        status: 200,
        json: {
          metrics: {
            portfolio: {
              initial_value: 1000000,
              final_value: 1120000,
              total_return_pct: 12.0,
              cagr_pct: 10.5,
              annualized_volatility_pct: 14.0,
              sharpe_ratio: 1.1,
              sortino_ratio: 1.5,
              calmar_ratio: 1.2,
              max_drawdown_pct: 7.5,
              total_trades: 20,
              win_rate_pct: 60.0,
              profit_factor: 1.8,
              total_brokerage_inr: 1500,
              total_stt_inr: 1200,
              total_sebi_charges_inr: 100,
              total_stamp_duty_inr: 200,
              total_gst_inr: 270,
              total_dp_charges_inr: 300,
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
              start_date: "2024-10-21",
              end_date: "2026-11-06",
              total_trading_days: 200,
              calendar_years: 1.0,
              risk_free_rate_pct: 6.5,
            },
          },
          equity_curve: [
            { date: "2026-12-09", strategy_nav: 1000000, benchmark_nav: 1000000, drawdown_pct: 0 },
            { date: "2026-12-10", strategy_nav: 1015000, benchmark_nav: 1005000, drawdown_pct: 0 },
            { date: "2026-12-11", strategy_nav: 1010000, benchmark_nav: 1002000, drawdown_pct: -0.49 },
          ],
          rebalance_log: [],
        },
      })
    );

    // 0. Normal production mode (without opt-in flag) must NOT allocate window.__milChartLifecycle
    await page.goto("/stocks/RELIANCE");
    await expect(page.locator(".tv-lightweight-charts").first()).toBeVisible();
    const prodGlobal = await page.evaluate(() => (window as any).__milChartLifecycle);
    expect(prodGlobal).toBeUndefined();

    // Enable test-only chart.remove() spy instrumentation for client-side transition assertions
    await page.addInitScript(() => {
      (window as any).__MIL_ENABLE_CHART_LIFECYCLE__ = true;
    });

    // 1. Mount StockChart on /stocks/RELIANCE
    await page.goto("/stocks/RELIANCE");
    await page.waitForFunction(() => (window as any).__milChartLifecycle?.byKind?.StockChart?.active === 1);

    // 1b. Client-side symbol-to-symbol transition on Desktop via Navbar ticker search (/stocks/RELIANCE -> /stocks/TCS)
    if (!isMobile) {
      const searchBox = page.locator("input[placeholder*='Search ticker']:visible").first();
      await searchBox.fill("TCS");
      await searchBox.press("Enter");
      await expect(page).toHaveURL(/\/stocks\/TCS/);
      await page.waitForFunction(() => {
        const lc = (window as any).__milChartLifecycle;
        return lc && lc.byKind.StockChart.created >= 2 && lc.byKind.StockChart.removed >= 1 && lc.byKind.StockChart.active === 1;
      });
    }

    // 2. Client-side transition to /backtest -> StockChart must be disposed via chart.remove()
    await page.locator("a[href='/backtest']:visible").first().click();
    await expect(page).toHaveURL(/\/backtest/);
    await page.waitForFunction(() => {
      const lc = (window as any).__milChartLifecycle;
      return lc && lc.byKind.StockChart.removed >= 1 && lc.byKind.StockChart.active === 0;
    });

    // Run simulation on /backtest and wait for BacktestChart (Equity + Drawdown) to mount
    const runBtn = page.locator("button:has-text('Run Simulation')");
    await expect(runBtn).toBeEnabled();
    await runBtn.click();
    await page.waitForFunction(() => {
      const lc = (window as any).__milChartLifecycle;
      return lc && lc.byKind.BacktestEquity.active === 1 && lc.byKind.BacktestDrawdown.active === 1;
    });

    // 2b. Switch to Multi-Asset Cross-Sectional Comparison tab -> BacktestCompareChart must mount
    await page.locator("button:has-text('Multi-Asset Cross-Sectional Comparison')").click();
    await page.waitForFunction(() => {
      const lc = (window as any).__milChartLifecycle;
      return lc && lc.byKind.BacktestCompare.created >= 1 && lc.byKind.BacktestCompare.active === 1;
    });

    // 3. Client-side transition back to / -> BacktestEquity, BacktestDrawdown, & BacktestCompare must all be disposed
    await page.locator("a[href='/']:visible").first().click();
    await expect(page).toHaveURL(/\/(\?.*)?$/);
    await page.waitForFunction(() => {
      const lc = (window as any).__milChartLifecycle;
      return (
        lc &&
        lc.byKind.BacktestEquity.removed >= 1 &&
        lc.byKind.BacktestDrawdown.removed >= 1 &&
        lc.byKind.BacktestCompare.removed >= 1 &&
        lc.total.active === 0
      );
    });

    const finalStats = await page.evaluate(() => (window as any).__milChartLifecycle);
    expect(finalStats.byKind.StockChart.removed).toBe(finalStats.byKind.StockChart.created);
    expect(finalStats.byKind.BacktestEquity.removed).toBe(finalStats.byKind.BacktestEquity.created);
    expect(finalStats.byKind.BacktestDrawdown.removed).toBe(finalStats.byKind.BacktestDrawdown.created);
    expect(finalStats.byKind.BacktestCompare.removed).toBe(finalStats.byKind.BacktestCompare.created);
    expect(finalStats.byKind.BacktestCompare.created).toBeGreaterThanOrEqual(1);
    expect(finalStats.total.active).toBe(0);
    expect(pageErrors).toEqual([]);
  });

  test("B-09/C-04: usePlatformEvents handles normal SSE events, malformed payloads, EOF reconnect with Last-Event-ID, and unmount abort", async ({ page }) => {
    const pageErrors: string[] = [];
    page.on("pageerror", (err) => pageErrors.push(err.message));

    await installStandardMocks(page);

    const streamRequests: Array<{ url: string; lastEventId: string | null }> = [];
    await page.route("**/api/v1/events/stream**", async (route) => {
      const req = route.request();
      const url = new URL(req.url());
      const lastEventId = req.headers()["last-event-id"] || url.searchParams.get("Last-Event-ID");
      streamRequests.push({ url: req.url(), lastEventId });

      if (streamRequests.length === 1) {
        const body = [
          "id: evt-1",
          "event: TELEMETRY_TICK",
          `data: ${JSON.stringify({ macro: { regime: "BULL", nifty_level: 24500, nifty_change_pct: 0.8 } })}`,
          "",
          "id: evt-2",
          "event: PROGRESS",
          `data: ${JSON.stringify({ job_id: "job-sse-1", stage: "INGEST", payload: { progress_pct: 45, message: "Fetching bhavcopy" } })}`,
          "",
          "event: PROGRESS",
          "data: {malformed-json",
          "",
        ].join("\n");
        await route.fulfill({
          status: 200,
          headers: { "Content-Type": "text/event-stream", "Cache-Control": "no-cache" },
          body,
        });
        return;
      }

      const body = [
        "id: evt-3",
        "event: TERMINAL",
        `data: ${JSON.stringify({ job_id: "job-sse-1", stage: "SUCCEEDED", payload: { status: "SUCCEEDED", message: "SSE Sync Complete" } })}`,
        "",
      ].join("\n");
      await route.fulfill({
        status: 200,
        headers: { "Content-Type": "text/event-stream", "Cache-Control": "no-cache" },
        body,
      });
    });

    await page.goto("/");
    await expect.poll(() => streamRequests.length, { timeout: 6000 }).toBeGreaterThanOrEqual(2);
    expect(streamRequests[1].lastEventId).toBe("evt-2");
    await expect(page.getByText("SSE Sync Complete")).toBeVisible({ timeout: 5000 });

    const countBeforeNav = streamRequests.length;
    await page.locator("a[href='/backtest']:visible").first().click();
    await expect(page).toHaveURL(/\/backtest/);
    await page.waitForTimeout(1500);
    expect(streamRequests.length).toBe(countBeforeNav);
    expect(pageErrors).toEqual([]);
  });

  test("B-09/C-04: usePlatformEvents aborts active open fetch/reader stream on client-side unmount without scheduling reconnect", async ({ page }) => {
    const pageErrors: string[] = [];
    page.on("pageerror", (err) => pageErrors.push(err.message));

    await installStandardMocks(page);

    await page.addInitScript(() => {
      const origFetch = window.fetch.bind(window);
      const state = {
        opened: 0,
        aborted: false,
        readerCancelled: false,
        abortedAfterUnmount: false,
      };
      (window as any).__sseActiveStreamState = state;

      window.fetch = (input: RequestInfo | URL, init?: RequestInit) => {
        const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
        if (!url.includes("/api/v1/events/stream")) {
          return origFetch(input, init);
        }

        state.opened += 1;
        const encoder = new TextEncoder();
        const stream = new ReadableStream<Uint8Array>({
          start(controller) {
            const firstEvent =
              "id: live-1\nevent: TELEMETRY_TICK\ndata: " +
              JSON.stringify({ macro: { regime: "BULL", nifty_level: 24500, nifty_change_pct: 0.5 } }) +
              "\n\n";
            controller.enqueue(encoder.encode(firstEvent));
          },
          cancel() {
            state.readerCancelled = true;
          },
        });

        if (init?.signal) {
          init.signal.addEventListener(
            "abort",
            () => {
              state.aborted = true;
            },
            { once: true }
          );
        }

        return Promise.resolve(
          new Response(stream, {
            status: 200,
            headers: { "Content-Type": "text/event-stream", "Cache-Control": "no-cache" },
          })
        );
      };
    });

    await page.goto("/");
    await page.waitForFunction(() => {
      const st = (window as any).__sseActiveStreamState;
      return st && st.opened === 1 && !st.aborted && !st.readerCancelled;
    });

    await page.locator("a[href='/backtest']:visible").first().click();
    await expect(page).toHaveURL(/\/backtest/);

    await page.waitForFunction(() => {
      const st = (window as any).__sseActiveStreamState;
      return st && st.aborted === true && st.readerCancelled === true;
    });

    await page.waitForTimeout(1500);
    const finalState = await page.evaluate(() => (window as any).__sseActiveStreamState);
    expect(finalState.opened).toBe(1);
    expect(finalState.aborted).toBe(true);
    expect(finalState.readerCancelled).toBe(true);
    expect(pageErrors).toEqual([]);
  });

  test("Tournament freshness badge shows stale run date beside leaderboard while keeping active champion distinct", async ({ page }) => {
    const pageErrors: string[] = [];
    page.on("pageerror", (err) => pageErrors.push(err.message));

    await installStandardMocks(page);
    await page.route("**/api/v1/models/tournament**", (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          status: "SUCCESS",
          run_id: "tourney-2026-11-25",
          created_at: "2026-11-25T10:00:00+00:00",
          age_days: 25,
          is_stale: true,
          freshness_status: "STALE",
          active_champion: "Deterministic Baseline (Momentum+LowVol+PIT)",
          promotion_verdict: "REJECTED_BELOW_BASELINE",
          baseline: { name: "Deterministic Baseline (Momentum+LowVol+PIT)", mean_net_sharpe: 0.4322 },
          candidates: [],
          champion: { candidate_name: "None", promotion_status: "REJECTED_BELOW_BASELINE" },
        }),
      })
    );

    await page.goto("/");
    await page.waitForLoadState("networkidle");
    await page.keyboard.press("Alt+l");

    const badge = page.getByTestId("tournament-freshness-badge");
    await expect(badge).toBeVisible({ timeout: 5000 });
    await expect(badge).toContainText("Run: 2026-11-25");
    await expect(badge).toContainText("25d ago");
    await expect(badge).toContainText("STALE");
    await expect(page.getByText("Last Tournament Run · CPCV(6, 2) 15-Fold Leaderboard")).toBeVisible();
    await expect(page.getByText("Active Production Champion")).toBeVisible();
    expect(pageErrors).toEqual([]);
  });

  test("InvestmentMemoCard displays D/E: N/A (never 0.00x) when debt_to_equity is null", async ({ page }) => {
    const pageErrors: string[] = [];
    page.on("pageerror", (err) => pageErrors.push(err.message));

    await installStandardMocks(page);
    const fineorgTearsheet = {
      symbol: "FINEORG",
      company_name: "Fine Organic Industries",
      sector: "Chemicals",
      industry: "Specialty Chemicals",
      as_of_date: "2026-12-11",
      latest_ohlcv: {
        trading_date: "2026-12-11",
        open: 6400,
        high: 6450,
        low: 6380,
        close: 6406,
        volume: 50000,
        delivery_pct: 55,
        turnover_cr: 32,
      },
      technicals: {
        ret_1d: 0.01,
        ret_1d_pct: 1.0,
        ret_5d: -0.02,
        ret_20d: null,
        sma_20: 6350,
        sma_50: null,
        sma_200: null,
        dist_sma200_pct: null,
        price_above_sma200: false,
        volatility_annualized: null,
        beta_60d_nifty: null,
        volume_ratio_20d: null,
        volume_zscore_50d: null,
        sessions_available: 23,
        delivery_pct: 55,
        turnover_cr: 32,
      },
      fundamentals: { ttm_pe: null, roe_pct: null, debt_to_equity: null, opm_pct: null },
      history: [
        { time: "2026-12-09", open: 6350, high: 6400, low: 6330, close: 6380, volume: 45000, is_synthetic: false },
        { time: "2026-12-10", open: 6380, high: 6420, low: 6360, close: 6400, volume: 48000, is_synthetic: false },
        { time: "2026-12-11", open: 6400, high: 6450, low: 6380, close: 6406, volume: 50000, is_synthetic: false },
      ],
      disclosures: [],
      quarterly_statements: [],
    };
    await page.route("**/api/v1/stocks/FINEORG/tearsheet**", (route) =>
      route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify(fineorgTearsheet) })
    );
    await page.route("**/api/v1/stocks/FINEORG/bundle**", (route) =>
      route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ tearsheet: fineorgTearsheet }) })
    );
    await page.route("**/api/v1/stocks/FINEORG/forecast**", (r) => r.fulfill({ status: 404, json: { detail: "none" } }));
    await page.route("**/api/v1/stocks/FINEORG/news**", (r) => r.fulfill({ status: 200, json: [] }));
    await page.route("**/api/v1/stocks/FINEORG/peer-quantiles**", (r) => r.fulfill({ status: 404, json: { detail: "none" } }));
    await page.route("**/api/v1/ml/forecast/**", (r) => r.fulfill({ status: 404, json: { detail: "none" } }));
    await page.route("**/api/v1/regime/status**", (r) => r.fulfill({ status: 404, json: { detail: "none" } }));
    await page.route("**/api/v1/catalysts/**", (r) => r.fulfill({ status: 200, json: [] }));
    await page.route("**/api/v1/stocks/FINEORG/memo**", (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          symbol: "FINEORG",
          company_name: "Fine Organic Industries",
          as_of_date: "2026-12-11",
          verdict: "HOLD_FAIRLY_VALUED",
          target_horizon: "20D",
          institutional_conviction_score: 50,
          business_profile: {
            sector: "Chemicals",
            industry: "Specialty Chemicals",
            macro_sector: "Chemicals",
            operating_segments: "Oleochemical additives",
            core_revenue_drivers: "Polymer & food additives",
            geographic_concentration: "India & Global",
          },
          bull_case: ["Market Breadth Context: 60-day rolling beta vs NIFTY 50 is awaiting calibration (insufficient verified history)."],
          bear_case: ["Systematic Beta Calibration Pending: 60-day rolling beta vs NIFTY 50 is unavailable until sufficient verified trading history is collected."],
          health_checklist: [],
          key_metrics: {
            current_price: 6406,
            sma_20: 6350,
            sma_50: null,
            sma_200: null,
            ttm_pe: null,
            roe_pct: null,
            debt_to_equity: null,
            opm_pct: null,
            beta_60d_nifty: null,
            volatility_annualized: null,
          },
          generated_at: "2026-12-11T10:00:00Z",
        }),
      })
    );

    await page.goto("/stocks/FINEORG");
    await expect(page.getByText(/D\/E:\s*N\/A/)).toBeVisible({ timeout: 5000 });
    await expect(page.getByText(/D\/E:\s*0\.00x/)).toHaveCount(0);
    expect(pageErrors).toEqual([]);
  });

  test("IngestStatusButton and IngestionProgressBanner stop polling on partial/incomplete/failed/dispatch terminal states", async ({ page }) => {
    test.setTimeout(60000);
    const pageErrors: string[] = [];
    page.on("pageerror", (err) => pageErrors.push(err.message));

    await installStandardMocks(page);

    const terminalCases = [
      {
        status: "partial",
        stage: "COMPLETED_WITH_ERRORS",
        expectedLabel: /Partial/i,
        message: "Batch 2 timed out on vendor download; 10/35 persisted.",
      },
      {
        status: "incomplete",
        stage: "RSS_HALTED",
        expectedLabel: /Halted/i,
        message: "Market ingestion halted early by RSS guard (1/4 batches).",
      },
      {
        status: "failed",
        stage: "FAILED",
        expectedLabel: /Failed/i,
        message: "Market ingestion failed: 0 bars inserted.",
      },
      {
        status: "dispatched",
        stage: "DISPATCH_ACCEPTED",
        expectedLabel: /Queued/i,
        message: "EOD workflow cloud_eod_sync.yml dispatch accepted by GitHub Actions.",
      },
      {
        status: "completed",
        stage: "COMPLETED",
        exchange_official_ready: false,
        expectedLabel: /Vendor Synced \(Provisional\)/i,
        message: "Provisional vendor sync completed in 1.2s (exchange-official EOD pending).",
      },
    ];

    for (const tc of terminalCases) {
      let pollCount = 0;
      await page.unroute("**/api/v1/system/ingest**");
      await page.unroute("**/api/v1/ingest/status**");
      await page.route("**/api/v1/system/ingest**", async (route) => {
        await route.fulfill({ status: 202, contentType: "application/json", body: JSON.stringify({ status: "running" }) });
      });
      await page.route("**/api/v1/ingest/status**", async (route) => {
        pollCount += 1;
        // Initial mount checks (desktop + mobile Navbar buttons) -> idle; 1st interval poll -> running; next -> terminal
        if (pollCount <= 2) {
          await route.fulfill({
            status: 200,
            contentType: "application/json",
            body: JSON.stringify({ status: "idle", progress: 0, total: 0, message: "" }),
          });
          return;
        }
        if (pollCount === 3) {
          await route.fulfill({
            status: 200,
            contentType: "application/json",
            body: JSON.stringify({
              status: "running",
              stage: "BATCH_SYNC",
              progress: 10,
              total: 35,
              current_batch: 2,
              total_batches: 4,
              last_symbol: "DIVISLAB",
              elapsed_sec: 14.2,
              message: "Batch 2/4 • Fetching DIVISLAB...",
            }),
          });
          return;
        }
        await route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({
            status: tc.status,
            stage: tc.stage,
            progress: 10,
            total: 35,
            persisted_count: 10,
            bars_inserted: tc.status === "failed" ? 0 : 10,
            exchange_official_ready: (tc as { exchange_official_ready?: boolean }).exchange_official_ready ?? false,
            elapsed_sec: 16.5,
            message: tc.message,
          }),
        });
      });

      await page.goto("/");
      const ingestBtn = page.locator("button:visible").filter({ hasText: /Dynamic Ingest|Ingest/i }).first();
      await expect(ingestBtn).toBeVisible();
      await ingestBtn.click();

      await expect(page.locator("button:visible").filter({ hasText: tc.expectedLabel }).first()).toBeVisible({ timeout: 8000 });
      const countAtTerminal = pollCount;
      await page.waitForTimeout(2500);
      expect(pollCount).toBe(countAtTerminal);
    }

    expect(pageErrors).toEqual([]);
  });

  test("surfaces partial API failure banners on /portfolio, /backtest, and /stocks/[symbol] plus watchlist rollback", async ({ page }) => {
    const pageErrors: string[] = [];
    page.on("pageerror", (err) => pageErrors.push(err.message));

    await installStandardMocks(page);

    // 1. /portfolio: fail /portfolio/orders while summary/positions/rebalance succeed
    await page.route("**/api/**/portfolio/summary*", async (route) => {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          account_id: "paper_alpha_2",
          initial_capital: 1600,
          net_capital_deployed: 1600,
          account_type: "SYSTEMATIC",
          engine_version: "V8",
          fee_tier: "RETAIL_MICRO",
          cash_balance: 1600,
          invested_value: 0,
          equity_value: 0,
          total_nav: 1600,
          unrealized_pnl: 0,
          unrealized_pnl_pct: 0,
          total_pnl: 0,
          total_pnl_pct: 0,
          total_friction_paid: 0,
          positions_count: 0,
          updated_at: "2026-12-24T10:00:00Z",
        }),
      });
    });
    await page.route("**/api/**/portfolio/positions*", async (route) => {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify([]) });
    });
    await page.route("**/api/**/portfolio/rebalance*", async (route) => {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          status: "OK",
          account_id: "paper_alpha_2",
          action_mode: "ACTIVE",
          proposals: [],
          candidate_buys: [],
          sells: [],
          total_estimated_friction: 0,
          regime: "LOW_VOL_TREND",
        }),
      });
    });
    await page.route("**/api/**/orders*", async (route) => {
      await route.fulfill({ status: 500, contentType: "application/json", body: JSON.stringify({ detail: "orders outage" }) });
    });
    await page.goto("/portfolio?tab=paper_alpha_2", { waitUntil: "domcontentloaded" });
    await expect(page.getByText(/Partial portfolio telemetry failed to load \(1 endpoint unavailable\)/i)).toBeVisible({ timeout: 8000 });

    // 2. /backtest: fail /backtest/presets
    await page.route("**/api/v1/backtest/presets*", async (route) => {
      await route.fulfill({ status: 500, contentType: "application/json", body: JSON.stringify({ detail: "presets outage" }) });
    });
    await page.goto("/backtest", { waitUntil: "domcontentloaded" });
    await expect(page.getByText("Backend backtest presets unavailable; using local default parameters.")).toBeVisible({ timeout: 8000 });

    // 3. /stocks/HAL: valid tearsheet, failed /forecast, failed watchlist POST -> rollback
    await page.route("**/api/v1/stocks/HAL/tearsheet*", async (route) => {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          symbol: "HAL",
          company_name: "Hindustan Aeronautics Ltd",
          isin: "INE066F01020",
          sector: "Industrials",
          industry: "Aerospace",
          is_nifty50: true,
          is_watchlist: false,
          as_of_date: "2026-12-24",
          latest_ohlcv: {
            trading_date: "2026-12-24",
            open: 4100,
            high: 4150,
            low: 4080,
            close: 4125,
            volume: 500000,
            delivery_pct: 52.0,
            turnover_cr: 206.25,
          },
          technicals: {
            ret_1d: 0.012,
            ret_1d_pct: 1.2,
            ret_5d: 0.03,
            ret_20d: 0.06,
            sma_20: 4050,
            sma_50: 3980,
            sma_200: 3800,
            dist_sma200_pct: 8.5,
            price_above_sma200: true,
            volatility_annualized: 0.24,
            beta_60d_nifty: 1.05,
            volume_ratio_20d: 1.1,
            volume_zscore_50d: 0.4,
            pct_from_52w_high: -4.2,
          },
          fundamentals: { roe_pct: 28.4, debt_to_equity: 0.01, ttm_pe: 34.2, opm_pct: 26.8 },
          recent_disclosures: [],
          quarterly_statements: [],
          history: [
            { time: "2026-12-23", open: 4060, high: 4100, low: 4050, close: 4075, volume: 420000 },
            { time: "2026-12-24", open: 4100, high: 4150, low: 4080, close: 4125, volume: 500000 },
          ],
        }),
      });
    });
    await page.route("**/api/v1/stocks/HAL/forecast*", async (route) => {
      await route.fulfill({ status: 500, contentType: "application/json", body: JSON.stringify({ detail: "forecast outage" }) });
    });
    await page.route("**/api/v1/stocks/HAL/news*", async (route) => {
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ articles: [] }) });
    });
    await page.route("**/api/v1/stocks/HAL/memo*", async (route) => {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ symbol: "HAL", verdict: "HOLD_FAIRLY_VALUED", conviction_score: 62, thesis: "Steady." }),
      });
    });
    await page.route("**/api/v1/watchlist*", async (route) => {
      if (route.request().method() === "POST") {
        await route.abort("failed");
        return;
      }
      await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ items: [] }) });
    });

    await page.goto("/stocks/HAL", { waitUntil: "domcontentloaded" });
    await expect(page.getByText("Partial telemetry unavailable (forecast failed to load).")).toBeVisible({ timeout: 8000 });

    const pinBtn = page.locator('button[title="Pin to Watchlist"]').first();
    await expect(pinBtn).toBeVisible();
    await pinBtn.click();
    await expect(page.getByText(/Watchlist update (failed|rejected)/i)).toBeVisible({ timeout: 5000 });
    await expect(page.locator('button[title="Pin to Watchlist"]').first()).toBeVisible();

    expect(pageErrors).toEqual([]);
  });

  test("QuarterlyFinancialsCard distinguishes missing/unavailable EBITDA from ₹0 and shows truthful NOT_INGESTED status", async ({ page }) => {
    const pageErrors: string[] = [];
    page.on("pageerror", (err) => pageErrors.push(err.message));

    await installStandardMocks(page);

    // 1. INDUSINDBK: null EBITDA must render "—" and "Not reported / unavailable", never "₹0 Cr"
    await page.route("**/api/v1/stocks/INDUSINDBK/tearsheet*", async (route) => {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          symbol: "INDUSINDBK",
          company_name: "IndusInd Bank Ltd",
          isin: "INE095A01012",
          sector: "Financial Services",
          industry: "Banking",
          is_nifty50: true,
          is_watchlist: false,
          as_of_date: "2026-12-24",
          latest_ohlcv: { trading_date: "2026-12-24", open: 950, high: 965, low: 942, close: 960, volume: 1200000, delivery_pct: 44.0, turnover_cr: 115.2 },
          technicals: { ret_1d: 0.01, ret_1d_pct: 1.0, ret_5d: 0.02, ret_20d: 0.04, sma_20: 940, sma_50: 930, sma_200: 910, dist_sma200_pct: 5.5, price_above_sma200: true, volatility_annualized: 0.25, beta_60d_nifty: 1.1, volume_ratio_20d: 1.0, volume_zscore_50d: 0.2, pct_from_52w_high: -6.0 },
          fundamentals: { roe_pct: 12.1, debt_to_equity: null, ttm_pe: 14.5, opm_pct: null },
          recent_disclosures: [],
          quarterly_status: {
            status: "AVAILABLE_PARTIAL",
            symbol_in_universe: true,
            rows_count: 1,
            latest_period: "2026-09-30",
            latest_source: "Vendor (yfinance / unattributed)",
            message: "1 quarterly periods loaded for INDUSINDBK; missing line items are marked unavailable instead of ₹0.",
          },
          quarterly_statements: [
            {
              period_end_date: "2026-09-30",
              filing_date: "2026-11-01",
              is_audited: false,
              filing_source: "Vendor (yfinance / unattributed)",
              statement_status: "PARTIAL_FIELDS",
              field_statuses: { revenue: "REPORTED", ebitda: "FIELD_UNAVAILABLE", net_profit: "REPORTED", eps: "REPORTED" },
              revenue: 6817.38,
              ebitda: null,
              net_profit: 1241.79,
              eps: 15.94,
              total_debt: 53780.91,
              total_equity: 67921.2,
              cash_flow_from_ops: 0.0,
            },
          ],
          history: [
            { time: "2026-12-23", open: 945, high: 955, low: 940, close: 950, volume: 900000, provenance_class: "EXCHANGE_OFFICIAL" },
            { time: "2026-12-24", open: 950, high: 965, low: 942, close: 960, volume: 1200000, provenance_class: "EXCHANGE_OFFICIAL" },
          ],
        }),
      });
    });

    await page.goto("/stocks/INDUSINDBK", { waitUntil: "domcontentloaded" });
    await expect(page.getByText(/Not reported \/ unavailable/i)).toBeVisible({ timeout: 8000 });
    await expect(page.getByText(/₹6,817\.4 Cr/).first()).toBeVisible();
    await expect(page.getByText(/Source: Vendor \(yfinance \/ unattributed\)/).first()).toBeVisible();
    await expect(page.getByText(/Latest EBITDA/).locator("..")).not.toContainText("₹0");

    // 2. EFCIL: NOT_INGESTED with no active job must never claim "queued for automated pipeline hydration"
    await page.route("**/api/v1/stocks/EFCIL/tearsheet*", async (route) => {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          symbol: "EFCIL",
          company_name: "EFC (I) Ltd",
          isin: "INE886D01026",
          sector: "Realty",
          industry: "Realty",
          is_nifty50: false,
          is_watchlist: false,
          as_of_date: "2026-12-24",
          latest_ohlcv: { trading_date: "2026-12-24", open: 210, high: 215, low: 205, close: 212, volume: 50000, delivery_pct: 55.0, turnover_cr: 1.06 },
          technicals: { ret_1d: 0.005, ret_1d_pct: 0.5, ret_5d: 0.01, ret_20d: 0.02, sma_20: 210, sma_50: 208, sma_200: 200, dist_sma200_pct: 6.0, price_above_sma200: true, volatility_annualized: 0.3, beta_60d_nifty: 0.9, volume_ratio_20d: 1.0, volume_zscore_50d: 0.1, pct_from_52w_high: -8.0 },
          fundamentals: { roe_pct: null, debt_to_equity: null, ttm_pe: null, opm_pct: null },
          recent_disclosures: [],
          quarterly_status: {
            status: "NOT_INGESTED",
            symbol_in_universe: true,
            rows_count: 0,
            active_job_id: null,
            message: "Discrete quarterly statements for EFCIL have not yet been ingested from exchange filings; no background hydration job is currently queued.",
          },
          quarterly_statements: [],
          history: [
            { time: "2026-12-23", open: 208, high: 212, low: 206, close: 210, volume: 40000, provenance_class: "VENDOR_OBSERVED" },
            { time: "2026-12-24", open: 210, high: 215, low: 205, close: 212, volume: 50000, provenance_class: "VENDOR_OBSERVED" },
          ],
        }),
      });
    });

    await page.goto("/stocks/EFCIL", { waitUntil: "domcontentloaded" });
    await expect(page.getByText("Quarterly Filings Not Ingested")).toBeVisible({ timeout: 8000 });
    await expect(page.getByText(/no background hydration job is currently queued/i)).toBeVisible();
    await expect(page.getByText("queued for automated pipeline hydration")).toHaveCount(0);
    await expect(page.getByText("Vendor Observed (Provisional)")).toBeVisible();

    expect(pageErrors).toEqual([]);
  });

  test("SystemLogsDrawer renders 4-domain coverage inspector and stock page distinguishes RETRY_WAIT and FAILED states", async ({ page }) => {
    const pageErrors: string[] = [];
    page.on("pageerror", (e) => pageErrors.push(e.message));

    await installStandardMocks(page);

    await page.route("**/api/v1/health", (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          status: "healthy",
          database: "ok",
          rss_mb: 245.1,
          memory_headroom_mb: 266.9,
          cgroup_memory_limit_mb: 512.0,
          durable_state_status: "IN_SYNC_AZURE",
          active_champion_model: "DETERMINISTIC_COMPOSITE",
          timestamp: "2027-01-01T12:00:00Z",
        }),
      })
    );
    await page.route("**/api/v1/models/tournament", (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          status: "NOT_PROMOTED",
          active_champion_model: "DETERMINISTIC_COMPOSITE",
          is_stale: false,
          timestamp: "2027-01-01T12:00:00Z",
        }),
      })
    );
    await page.route("**/api/v1/system/logs*", (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ rss_mb: 245.1, total_buffered: 0, count: 0, logs: [] }),
      })
    );
    await page.route("**/api/v1/system/data-readiness", (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          readiness_status: "PARTIAL",
          official_eligible_ohlcv_rows: 44868,
          official_symbols: 1145,
          vendor_adjusted_rows: 4377,
          latest_vendor_date: "2027-01-01",
          factor_rows: 6083,
          factor_symbols: 1116,
          missing_factor_count: 39305,
          tri_rows: 40,
          latest_tri_date: "2026-12-24",
          active_universe_count: 1153,
          ohlcv_covered_symbols: 1145,
          quarterly_covered_symbols: 585,
          quarterly_missing_symbols: 568,
        }),
      })
    );
    await page.route("**/api/v1/system/data-coverage*", (route) => {
      const url = new URL(route.request().url());
      const sym = (url.searchParams.get("symbol") || "").toUpperCase();
      const baseSymbols = [
        {
          symbol: "DSSL",
          in_universe: true,
          isin: "INE000000001",
          company_name: "Dynacons Systems & Solutions Ltd",
          sector: "IT",
          domains: {
            ohlcv: {
              domain: "ohlcv",
              status: "CURRENT",
              source: "yfinance_5y",
              provenance_class: "VENDOR_OBSERVED",
              rows_count: 1234,
              official_rows: 40,
              vendor_rows: 1194,
              min_date: "2022-01-03",
              max_date: "2027-01-01",
              last_attempt_at: "2027-01-01T11:55:00Z",
              last_success_at: "2027-01-01T11:55:00Z",
              next_retry_at: null,
              last_error: null,
              queue_status: "SUCCEEDED",
              survives_redeploy: true,
            },
            quarterly: {
              domain: "quarterly",
              status: "FAILED",
              source: "NSE_INTEGRATED_XBRL",
              provenance_class: "NONE",
              rows_count: 0,
              official_rows: 0,
              vendor_rows: 0,
              min_date: null,
              max_date: null,
              last_attempt_at: "2027-01-01T11:56:00Z",
              last_success_at: null,
              next_retry_at: null,
              last_error: "NSE WAF HTTP 403 after 5 retries",
              queue_status: "FAILED_PERMANENT",
              survives_redeploy: true,
            },
          },
        },
        {
          symbol: "HAL",
          in_universe: true,
          isin: "INE066F01020",
          company_name: "Hindustan Aeronautics Ltd",
          sector: "Capital Goods",
          domains: {
            ohlcv: {
              domain: "ohlcv",
              status: "STALE",
              source: "NSE_BHAVCOPY_ARCHIVE",
              provenance_class: "EXCHANGE_OFFICIAL",
              rows_count: 40,
              official_rows: 40,
              vendor_rows: 0,
              min_date: "2026-10-29",
              max_date: "2026-12-24",
              last_attempt_at: null,
              last_success_at: null,
              next_retry_at: null,
              last_error: null,
              queue_status: null,
              survives_redeploy: true,
            },
          },
        },
      ];
      const filtered = sym ? baseSymbols.filter((s) => s.symbol === sym) : baseSymbols;
      return route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          summary: {
            active_universe_count: 1153,
            common_verified_session_date: "2026-12-24",
            common_verified_session_symbols: 1111,
            latest_ohlcv_date: "2027-01-01",
            ohlcv_depth_distribution: { "0_bars": 8, sparse_1_59: 1141, medium_60_239: 0, partial_240_999: 0, deep_1000_plus: 4 },
            ohlcv_freshness_distribution: { current_within_7d: 154, stale_8_30d: 988, very_stale_gt30d: 3, no_ohlcv: 8 },
            durability: {
              durable_state_status: "IN_SYNC_AZURE",
              durable_backends_active: ["azure_blob"],
              azure_blob_configured: true,
              survives_redeploy: true,
              dirty_domains: [],
              last_domain_flush_at: "2027-01-01T11:58:00Z",
            },
            queue: { counts: { RETRY_WAIT: 2, FAILED_PERMANENT: 1 }, recent_failures: [] },
            domains: {
              ohlcv: {
                domain: "ohlcv", status: "PARTIAL", active_universe_count: 1153, covered_symbols: 1145,
                status_breakdown: { CURRENT: 4, STALE: 1141 }, total_rows: 49245, official_rows: 44868, vendor_rows: 4377,
                min_date: "2022-01-03", max_date: "2027-01-01", survives_redeploy: true, persistence_mode: "AZURE_DURABLE_DELTA",
                last_durable_sync_at: "2027-01-01T11:58:00Z", source_catalog: { primary_source: "NSE_BHAVCOPY_ARCHIVE" },
              },
              quarterly: {
                domain: "quarterly", status: "PARTIAL", active_universe_count: 1153, covered_symbols: 585,
                status_breakdown: { CURRENT: 402, PARTIAL: 183 }, total_rows: 2612, official_rows: 446, vendor_rows: 2166,
                min_date: "2024-03-31", max_date: "2026-09-30", survives_redeploy: true, persistence_mode: "AZURE_DURABLE_DELTA",
                last_durable_sync_at: "2027-01-01T11:58:00Z", source_catalog: { primary_source: "NSE_INTEGRATED_XBRL" },
              },
              factors: {
                domain: "factors", status: "PARTIAL", active_universe_count: 1153, covered_symbols: 1116,
                status_breakdown: {}, total_rows: 6083, official_rows: 6083, vendor_rows: 0,
                min_date: "2026-12-18", max_date: "2027-01-01", survives_redeploy: true, persistence_mode: "AZURE_DURABLE_DELTA",
                last_durable_sync_at: "2027-01-01T11:58:00Z", source_catalog: { primary_source: "INTERNAL_VECTORIZED_FACTOR_CALCULATOR" },
              },
              reference: {
                domain: "reference", status: "PARTIAL", active_universe_count: 1153, covered_symbols: 620,
                status_breakdown: {}, total_rows: 7460, official_rows: 475, vendor_rows: 6985,
                min_date: "2024-01-01", max_date: "2026-12-24", survives_redeploy: true, persistence_mode: "AZURE_DURABLE_DELTA",
                last_durable_sync_at: "2027-01-01T11:58:00Z", source_catalog: { primary_source: "NSE_CORPORATE_API + NSE_SHAREHOLDING_MASTER" },
              },
            },
            sources: {},
          },
          total_matched: filtered.length,
          offset: 0,
          limit: 10,
          symbols: filtered,
        }),
      });
    });

    await page.route("**/api/v1/stocks/DSSL/tearsheet*", (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          symbol: "DSSL",
          company_name: "Dynacons Systems & Solutions Ltd",
          isin: "INE000000001",
          sector: "IT",
          industry: "IT Services",
          is_nifty50: false,
          is_watchlist: false,
          as_of_date: "2027-01-01",
          latest_ohlcv: { trading_date: "2027-01-01", open: 900, high: 915, low: 895, close: 910, volume: 45000, delivery_pct: 52.0, turnover_cr: 4.1 },
          technicals: { ret_1d: 0.01, ret_1d_pct: 1.0, ret_5d: 0.02, ret_20d: 0.05, sma_20: 890, sma_50: 870, sma_200: 830, dist_sma200_pct: 9.6, price_above_sma200: true, volatility_annualized: 0.35, beta_60d_nifty: 1.0, volume_ratio_20d: 1.1, volume_zscore_50d: 0.2, pct_from_52w_high: -5.0 },
          fundamentals: { roe_pct: null, debt_to_equity: null, ttm_pe: null, opm_pct: null },
          recent_disclosures: [],
          quarterly_status: {
            status: "FAILED",
            symbol_in_universe: true,
            rows_count: 0,
            active_job_id: null,
            last_error: "NSE WAF HTTP 403 after 5 retries",
            survives_redeploy: true,
            message: "Quarterly ingestion failed for DSSL: NSE WAF HTTP 403 after 5 retries.",
          },
          quarterly_statements: [],
          history: [{ time: "2027-01-01", open: 900, high: 915, low: 895, close: 910, volume: 45000, provenance_class: "VENDOR_OBSERVED" }],
        }),
      })
    );

    await page.goto("/stocks/DSSL", { waitUntil: "domcontentloaded" });
    await expect(page.getByText("Quarterly Filings Ingestion Failed")).toBeVisible({ timeout: 8000 });
    await expect(page.getByText(/NSE WAF HTTP 403/i).first()).toBeVisible();
    await expect(page.getByText("AZURE_DURABLE").first()).toBeVisible();

    // Open SystemLogsDrawer via Alt+l -> switch to Container Health & RAM tab
    await page.keyboard.press("Alt+l");
    await page.getByRole("button", { name: /Container Health & RAM/i }).click();
    const inspector = page.getByTestId("domain-coverage-inspector");
    await expect(inspector).toBeVisible({ timeout: 8000 });
    await expect(inspector.getByText("AZURE_DURABLE_DELTA").first()).toBeVisible();
    await expect(page.getByTestId("domain-card-ohlcv")).toBeVisible();
    await expect(page.getByTestId("domain-card-quarterly")).toBeVisible();
    await expect(page.getByTestId("domain-card-factors")).toBeVisible();
    await page.getByTestId("domain-card-reference").waitFor({ state: "visible" });
    await expect(page.getByTestId("coverage-symbol-DSSL")).toBeVisible();

    // Check RETRY_WAIT state on HAL stock page
    await page.route("**/api/v1/stocks/HAL/tearsheet*", (route) =>
      route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({
          symbol: "HAL",
          company_name: "Hindustan Aeronautics Ltd",
          isin: "INE066F01020",
          sector: "Capital Goods",
          industry: "Defense",
          is_nifty50: false,
          is_watchlist: false,
          as_of_date: "2026-12-24",
          latest_ohlcv: { trading_date: "2026-12-24", open: 4000, high: 4050, low: 3980, close: 4020, volume: 100000, delivery_pct: 50.0, turnover_cr: 40.2 },
          technicals: { ret_1d: 0.01, ret_1d_pct: 1.0, ret_5d: 0.02, ret_20d: 0.05, sma_20: 4000, sma_50: 3950, sma_200: 3800, dist_sma200_pct: 5.8, price_above_sma200: true, volatility_annualized: 0.25, beta_60d_nifty: 1.0, volume_ratio_20d: 1.0, volume_zscore_50d: 0.1, pct_from_52w_high: -4.0 },
          fundamentals: { roe_pct: null, debt_to_equity: null, ttm_pe: null, opm_pct: null },
          recent_disclosures: [],
          quarterly_status: {
            status: "QUEUED",
            queue_status: "RETRY_WAIT",
            symbol_in_universe: true,
            rows_count: 0,
            active_job_id: "bf_quarterly_retry1",
            active_job_status: "RETRY_WAIT",
            next_retry_at: "2027-01-01T12:15:00Z",
            last_error: "NSE transient 503",
            survives_redeploy: true,
            message: "Quarterly statement backfill waiting to retry for HAL.",
          },
          quarterly_statements: [],
          history: [{ time: "2026-12-24", open: 4000, high: 4050, low: 3980, close: 4020, volume: 100000, provenance_class: "EXCHANGE_OFFICIAL" }],
        }),
      })
    );
    await page.goto("/stocks/HAL", { waitUntil: "domcontentloaded" });
    await expect(page.getByText("Quarterly Filings Retry Scheduled")).toBeVisible({ timeout: 8000 });
    await expect(page.getByText(/Next Retry: 2027-01-01T12:15:00Z/)).toBeVisible();

    expect(pageErrors).toEqual([]);
  });
});
