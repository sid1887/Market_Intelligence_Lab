import { test, expect } from "@playwright/test";

/**
 * B-07 / B-11 / B-12 / B-13 repeatable browser profiling instrumentation.
 * Measurements reflect LOCAL_DESKTOP_CHROMIUM with mocked API responses,
 * NOT target-device 120Hz mobile hardware or live production CDN CWV.
 */
test.describe("Local Desktop Chromium Performance, FPS, Heap & CWV Profile", () => {
  test("measures CWV (LCP/FCP/CLS), scroll FPS, CDP JS heap, chart lifecycle, and /portfolio waterfall", async ({ page }) => {
    const apiRequests: string[] = [];

    await page.addInitScript(() => {
      (window as unknown as Record<string, unknown>).__MIL_ENABLE_CHART_LIFECYCLE__ = true;
      (window as unknown as Record<string, unknown>).__milPerf = {
        lcpMs: null as number | null,
        fcpMs: null as number | null,
        cls: 0,
        longTasks: 0,
      };
      try {
        new PerformanceObserver((list) => {
          const entries = list.getEntries();
          if (entries.length > 0) {
            const last = entries[entries.length - 1];
            ((window as unknown as Record<string, unknown>).__milPerf as { lcpMs: number | null }).lcpMs = Math.round(last.startTime);
          }
        }).observe({ type: "largest-contentful-paint", buffered: true });
        new PerformanceObserver((list) => {
          for (const e of list.getEntries()) {
            if (e.name === "first-contentful-paint") {
              ((window as unknown as Record<string, unknown>).__milPerf as { fcpMs: number | null }).fcpMs = Math.round(e.startTime);
            }
          }
        }).observe({ type: "paint", buffered: true });
        new PerformanceObserver((list) => {
          for (const e of list.getEntries() as Array<PerformanceEntry & { value?: number; hadRecentInput?: boolean }>) {
            if (!e.hadRecentInput && typeof e.value === "number") {
              ((window as unknown as Record<string, unknown>).__milPerf as { cls: number }).cls += e.value;
            }
          }
        }).observe({ type: "layout-shift", buffered: true });
        new PerformanceObserver((list) => {
          ((window as unknown as Record<string, unknown>).__milPerf as { longTasks: number }).longTasks += list.getEntries().length;
        }).observe({ type: "longtask", buffered: true });
      } catch {
        // Observer type unsupported in older drivers
      }
    });

    await page.route("**/api/auth/session", async (route) => {
      await route.fulfill({
        status: 200,
        contentType: "application/json",
        body: JSON.stringify({ authenticated: true, configured: true }),
      });
    });

    await page.route("**/api/v1/**", async (route) => {
      const url = route.request().url();
      apiRequests.push(url);
      if (url.includes("/screener/presets") || url.includes("/alerts/outbox")) {
        await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ presets: [], alerts: [] }) });
      } else if (url.includes("/screener")) {
        const rows = Array.from({ length: 40 }, (_, i) => ({
          symbol: i === 0 ? "RELIANCE" : `SYM${i}`,
          company_name: `Company ${i}`,
          sector: "IT",
          close: 1000 + i * 10,
          ret_1d: 0.01,
          ret_20d: 0.04,
          conviction_score: 70 - (i % 20),
        }));
        await route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({
            as_of_date: "2026-12-24",
            total: rows.length,
            coverage: { eligible_count: rows.length, active_universe_count: rows.length, coverage_pct: 100 },
            results: rows,
          }),
        });
      } else if (url.includes("/stocks/RELIANCE/bundle") || url.includes("/stocks/RELIANCE/history")) {
        const bars = Array.from({ length: 30 }, (_, i) => ({
          trading_date: `2026-11-${String((i % 28) + 1).padStart(2, "0")}`,
          open: 1200 + i,
          high: 1210 + i,
          low: 1195 + i,
          close: 1205 + i,
          volume: 100000,
        }));
        await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ symbol: "RELIANCE", history: bars, bars }) });
      } else if (url.includes("/system/data-readiness")) {
        await route.fulfill({
          status: 200,
          contentType: "application/json",
          body: JSON.stringify({
            readiness_status: "READY",
            official_eligible_ohlcv_rows: 1000,
            official_symbols: 50,
            vendor_adjusted_rows: 0,
            missing_factor_count: 0,
            tri_rows: 541,
            latest_tri_date: "2026-12-24",
          }),
        });
      } else if (url.includes("/regime/status")) {
        await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({ regime: "HIGH_VOL_CHOP", confidence: 0.85 }) });
      } else {
        await route.fulfill({ status: 200, contentType: "application/json", body: JSON.stringify({}) });
      }
    });

    const cdp = await page.context().newCDPSession(page);
    await cdp.send("Performance.enable");

    // 1. B-13 + B-11: Home load CWV + scroll FPS
    await page.goto("/", { waitUntil: "load" });
    await page.waitForTimeout(300);

    const scrollFps = await page.evaluate(
      () =>
        new Promise<{ frames: number; fps: number; maxFrameDeltaMs: number }>((resolve) => {
          const deltas: number[] = [];
          let last = performance.now();
          let count = 0;
          const step = (now: number) => {
            deltas.push(now - last);
            last = now;
            count += 1;
            window.scrollBy(0, 40);
            if (count >= 18) {
              const totalMs = deltas.slice(1).reduce((a, b) => a + b, 0);
              const avgMs = totalMs / Math.max(1, deltas.length - 1);
              resolve({
                frames: count,
                fps: Math.round((1000 / Math.max(1, avgMs)) * 10) / 10,
                maxFrameDeltaMs: Math.round(Math.max(...deltas.slice(1)) * 10) / 10,
              });
              return;
            }
            requestAnimationFrame(step);
          };
          requestAnimationFrame(step);
        })
    );

    const homeCwv = await page.evaluate(() => {
      const perf = (window as unknown as Record<string, unknown>).__milPerf as {
        lcpMs: number | null;
        fcpMs: number | null;
        cls: number;
        longTasks: number;
      };
      const nav = performance.getEntriesByType("navigation")[0] as PerformanceNavigationTiming | undefined;
      return {
        ...perf,
        cls: Math.round(perf.cls * 10000) / 10000,
        ttfbMs: nav ? Math.round(nav.responseStart - nav.requestStart) : null,
        domContentLoadedMs: nav ? Math.round(nav.domContentLoadedEventEnd - nav.startTime) : null,
      };
    });

    // 2. B-12: CDP JS heap & chart lifecycle across routes
    const heapBefore = await cdp.send("Performance.getMetrics");
    const jsHeapBeforeMb =
      Math.round(((heapBefore.metrics.find((m) => m.name === "JSHeapUsedSize")?.value ?? 0) / (1024 * 1024)) * 100) / 100;

    await page.goto("/stocks/RELIANCE", { waitUntil: "domcontentloaded" });
    await page.waitForTimeout(300);
    await page.goto("/", { waitUntil: "domcontentloaded" });
    await page.waitForTimeout(250);

    const heapAfter = await cdp.send("Performance.getMetrics");
    const jsHeapAfterMb =
      Math.round(((heapAfter.metrics.find((m) => m.name === "JSHeapUsedSize")?.value ?? 0) / (1024 * 1024)) * 100) / 100;
    const chartLifecycle = await page.evaluate(
      () => (window as unknown as Record<string, unknown>).__milChartLifecycle ?? null
    );

    // 3. B-07: Portfolio waterfall request count
    const portfolioStartIdx = apiRequests.length;
    await page.goto("/portfolio", { waitUntil: "domcontentloaded" });
    await page.waitForTimeout(300);
    const portfolioRequests = apiRequests.length - portfolioStartIdx;

    const profileReport = {
      environment: "LOCAL_DESKTOP_CHROMIUM",
      targetDeviceVerified: false,
      cwv: homeCwv,
      scrollFps,
      heap: { beforeMb: jsHeapBeforeMb, afterMb: jsHeapAfterMb },
      chartLifecycle,
      portfolioRequests,
    };
    console.log("[PERF-PROFILE]", JSON.stringify(profileReport));

    expect(homeCwv.domContentLoadedMs).not.toBeNull();
    expect(homeCwv.cls).toBeLessThan(0.25);
    expect(scrollFps.frames).toBe(18);
    expect(scrollFps.fps).toBeGreaterThan(5);
    expect(jsHeapAfterMb).toBeGreaterThan(0);
    expect(portfolioRequests).toBeLessThan(30);
  });
});
