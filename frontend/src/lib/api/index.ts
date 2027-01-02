/**
 * Market Intelligence Lab — Unified Zero-Latency API Client & Prefetch Cache
 * Workstream 5.3 — Monotonic request lifecycle, typed models, and robust error unwrapping
 */

export function getApiBase(): string {
  // Always route browser requests through the same-origin Next.js BFF (/api/v1)
  if (typeof window !== "undefined") {
    return "/api/v1";
  }
  const raw = process.env.BACKEND_API_URL || process.env.RENDER_BACKEND_URL || "http://127.0.0.1:8000/api/v1";
  return raw.endsWith("/api/v1") ? raw : `${raw.replace(/\/$/, "")}/api/v1`;
}

export function getDirectBackendApiBase(): string {
  // Eliminated direct browser-to-backend bypass; always route through same-origin BFF
  return getApiBase();
}

export const API_BASE = getApiBase();

export function getPortfolioProxyBase(): string {
  // If running in browser, proxy mutating calls through Next.js route handler to keep MIL_API_KEY server-side
  if (typeof window !== "undefined") {
    return "/api/portfolio";
  }
  return `${API_BASE}/portfolio`;
}

export const DEFAULT_HEADERS: Record<string, string> = {
  "Accept": "application/json",
  "Content-Type": "application/json",
  "ngrok-skip-browser-warning": "true",
};

export function getUiAuthHeaders(): Record<string, string> {
  // Secrets are never exposed to browser bundles or localStorage; BFF authenticates via HttpOnly session cookie.
  return { ...DEFAULT_HEADERS };
}

export async function fetchWithColdStartRetry(
  url: string,
  init: RequestInit = {},
  maxRetries: number = 3
): Promise<Response> {
  let retries = 0;
  const mergedHeaders = {
    ...getUiAuthHeaders(),
    ...((init.headers as Record<string, string>) || {}),
  };
  while (true) {
    const res = await fetch(url, {
      ...init,
      credentials: init.credentials ?? "same-origin",
      headers: mergedHeaders,
    });
    if ((res.status === 502 || res.status === 503 || res.status === 504) && retries < maxRetries) {
      retries++;
      console.warn(`[MIL Cloud Client] Backend cold-start waking (${res.status}). Retrying ${retries}/${maxRetries} in 3.5s...`);
      if (typeof window !== "undefined") {
        window.dispatchEvent(
          new CustomEvent("cloud-engine-waking", { detail: { retry: retries, status: res.status } })
        );
      }
      await new Promise((resolve) => setTimeout(resolve, 3500));
      continue;
    }
    if (retries > 0 && res.ok && typeof window !== "undefined") {
      window.dispatchEvent(new CustomEvent("cloud-engine-ready"));
    }
    return res;
  }
}

export interface ApiErrorPayload {
  code: string;
  message: string;
  details?: Record<string, unknown>;
  retryable: boolean;
}

export class ApiError extends Error {
  public readonly code: string;
  public readonly status: number;
  public readonly details?: Record<string, unknown>;

  constructor(status: number, payload: ApiErrorPayload) {
    super(payload.message || `API Error: ${status}`);
    this.name = "ApiError";
    this.status = status;
    this.code = payload.code || "UNKNOWN_ERROR";
    this.details = payload.details;
  }
}

export class RequestLifecycleManager {
  private activeControllers: Map<string, AbortController> = new Map();
  private requestGenerations: Map<string, number> = new Map();

  /**
   * Cancels any pending request for a given key and returns an active signal
   * along with a monotonic generation ID to prevent out-of-order race conditions.
   */
  public prepareRequest(key: string): { signal: AbortSignal; generation: number } {
    const existing = this.activeControllers.get(key);
    if (existing) {
      existing.abort();
    }

    const controller = new AbortController();
    this.activeControllers.set(key, controller);

    const nextGen = (this.requestGenerations.get(key) || 0) + 1;
    this.requestGenerations.set(key, nextGen);

    return { signal: controller.signal, generation: nextGen };
  }

  public isLatest(key: string, generation: number): boolean {
    return this.requestGenerations.get(key) === generation;
  }

  public cleanup(key: string) {
    const existing = this.activeControllers.get(key);
    if (existing) {
      existing.abort();
      this.activeControllers.delete(key);
    }
  }
}

export const requestLifecycle = new RequestLifecycleManager();

// Memory cache store for instant navigation (SWR: Stale-While-Revalidate, LRU-bounded)
const memoryCache = new Map<string, { data: unknown; timestamp: number }>();
const L1_MAX_ITEMS = 64;
const CACHE_TTL_MS = 60_000; // 60 seconds fresh window (0ms perceived latency)
const STALE_TTL_MS = 900_000; // 15 minutes stale window for background revalidation

function setMemoryCache(url: string, data: unknown, timestamp: number) {
  if (memoryCache.has(url)) {
    memoryCache.delete(url);
  }
  memoryCache.set(url, { data, timestamp });
  while (memoryCache.size > L1_MAX_ITEMS) {
    const oldest = memoryCache.keys().next().value;
    if (oldest) {
      memoryCache.delete(oldest);
    } else {
      break;
    }
  }
}

// Persistent L2 sessionStorage cache configuration
const L2_CACHE_PREFIX = "mil:swr-cache:v1:";
const L2_MAX_ITEMS = 15;

function saveToL2Cache(url: string, data: unknown, timestamp: number) {
  if (typeof window === "undefined") return;
  try {
    const key = `${L2_CACHE_PREFIX}${url}`;
    sessionStorage.setItem(key, JSON.stringify({ data, timestamp }));

    // Keep <= 15 items in L2 cache
    const keys: string[] = [];
    for (let i = 0; i < sessionStorage.length; i++) {
      const k = sessionStorage.key(i);
      if (k && k.startsWith(L2_CACHE_PREFIX)) {
        keys.push(k);
      }
    }
    if (keys.length > L2_MAX_ITEMS) {
      keys.slice(0, keys.length - L2_MAX_ITEMS).forEach((oldKey) => {
        sessionStorage.removeItem(oldKey);
      });
    }
  } catch {}
}

function getFromL2Cache<T>(url: string): { data: T; timestamp: number } | null {
  if (typeof window === "undefined") return null;
  try {
    const key = `${L2_CACHE_PREFIX}${url}`;
    const raw = sessionStorage.getItem(key);
    if (raw) {
      const parsed = JSON.parse(raw);
      if (parsed && parsed.data !== undefined) {
        return parsed;
      }
    }
  } catch {}
  return null;
}

/**
 * Synchronous cache lookup helper:
 * Checks L1 in-memory SWR cache, then L2 sessionStorage cache.
 * Returns immediately without network overhead, enabling frame-1 instant hydration.
 */
export function peekCachedData<T>(endpoint: string): T | null {
  if (typeof window === "undefined") return null;
  const rawEndpoint = endpoint.startsWith("/") ? endpoint : `/${endpoint}`;
  const normalizedEndpoint = rawEndpoint.startsWith("/api/v1/")
    ? rawEndpoint.slice(7)
    : rawEndpoint === "/api/v1"
      ? "/"
      : rawEndpoint;
  const url = `${getApiBase()}${normalizedEndpoint}`;
  const mem = memoryCache.get(url);
  if (mem) return mem.data as T;
  const l2 = getFromL2Cache<T>(url);
  if (l2) {
    setMemoryCache(url, l2.data, l2.timestamp);
    return l2.data;
  }
  return null;
}

export function primeScreenerCache(payload: ScreenerResponse, endpoint: string = "/screener?limit=1500"): void {
  if (typeof window === "undefined") return;
  const rawEndpoint = endpoint.startsWith("/") ? endpoint : `/${endpoint}`;
  const normalizedEndpoint = rawEndpoint.startsWith("/api/v1/")
    ? rawEndpoint.slice(7)
    : rawEndpoint === "/api/v1"
      ? "/"
      : rawEndpoint;
  const url = `${getApiBase()}${normalizedEndpoint}`;
  const now = Date.now();
  setMemoryCache(url, payload, now);
  saveToL2Cache(url, payload, now);
}

// In-flight request deduplication (prevents redundant fetches on fast arrow scrubbing / concurrent mounts)
const inFlightRequests = new Map<string, Promise<unknown>>();

export interface ApiFetchOptions extends RequestInit {
  useCache?: boolean;
  forceRefresh?: boolean;
}

export function clearMemoryCache(prefix?: string) {
  if (!prefix) {
    memoryCache.clear();
    if (typeof window !== "undefined") {
      try {
        const keysToRemove: string[] = [];
        for (let i = 0; i < sessionStorage.length; i++) {
          const k = sessionStorage.key(i);
          if (k && k.startsWith(L2_CACHE_PREFIX)) keysToRemove.push(k);
        }
        keysToRemove.forEach(k => sessionStorage.removeItem(k));
      } catch {}
    }
    return;
  }
  memoryCache.forEach((_, key) => {
    if (key.includes(prefix)) {
      memoryCache.delete(key);
    }
  });
  if (typeof window !== "undefined") {
    try {
      const keysToRemove: string[] = [];
      for (let i = 0; i < sessionStorage.length; i++) {
        const k = sessionStorage.key(i);
        if (k && k.startsWith(L2_CACHE_PREFIX) && k.includes(prefix)) keysToRemove.push(k);
      }
      keysToRemove.forEach(k => sessionStorage.removeItem(k));
    } catch {}
  }
}

/**
 * Background revalidation helper for Stale-While-Revalidate caching pattern
 */
async function backgroundRevalidate(url: string, options: ApiFetchOptions) {
  if (inFlightRequests.has(url)) return;
  try {
    const headers: Record<string, string> = {
      ...DEFAULT_HEADERS,
      ...((options.headers as Record<string, string>) || {}),
    };
    const req = fetch(url, {
      ...options,
      headers,
    }).then(async (res) => {
      if (res.ok && res.status !== 202) {
        const data = await res.json();
        const ts = Date.now();
        setMemoryCache(url, data, ts);
        saveToL2Cache(url, data, ts);
        if (typeof window !== "undefined") {
          window.dispatchEvent(new CustomEvent("mil:swr-revalidated", { detail: { url, data } }));
        }
      }
    }).catch(() => {});

    inFlightRequests.set(url, req);
    await req;
  } finally {
    inFlightRequests.delete(url);
  }
}

/**
 * Standardized typed fetch wrapper with Stale-While-Revalidate (SWR),
 * in-flight deduplication, and structured ApiError mapping.
 */
export async function apiFetch<T>(
  endpoint: string,
  optionsOrUseCache: ApiFetchOptions | boolean = true
): Promise<T> {
  const options: ApiFetchOptions =
    typeof optionsOrUseCache === "boolean"
      ? { useCache: optionsOrUseCache }
      : optionsOrUseCache;

  const isGet = options.method === undefined || options.method === "GET";
  const useCache = (options.useCache !== false) && isGet && !options.body && !options.forceRefresh;
  const rawEndpoint = endpoint.startsWith("/") ? endpoint : `/${endpoint}`;
  const normalizedEndpoint = rawEndpoint.startsWith("/api/v1/")
    ? rawEndpoint.slice(7)
    : rawEndpoint === "/api/v1"
      ? "/"
      : rawEndpoint;
  const url = `${getApiBase()}${normalizedEndpoint}`;
  const now = Date.now();
  const cached = memoryCache.get(url);

  // 1. Stale-While-Revalidate (SWR) Instant Return:
  // Check L1 memory cache, then fallback to L2 persistent storage
  let entry = cached;
  if (!entry && useCache) {
    const l2 = getFromL2Cache<{ data: unknown; timestamp: number }>(url);
    if (l2) {
      entry = l2;
      setMemoryCache(url, l2.data, l2.timestamp);
    }
  }

  if (useCache && entry) {
    const age = now - entry.timestamp;
    if (age < CACHE_TTL_MS) {
      return entry.data as T;
    }
    if (age < STALE_TTL_MS) {
      // Revalidate asynchronously in background without delaying user navigation
      void backgroundRevalidate(url, options);
      return entry.data as T;
    }
  }

  // 2. Reuse in-flight request ONLY for safe idempotent GET calls keyed by method+URL
  const method = (options.method || "GET").toUpperCase();
  const inFlightKey = `${method}:${url}`;
  const callerSignal = options.signal;

  const raceCallerAbort = <R>(promise: Promise<R>): Promise<R> => {
    if (!callerSignal) return promise;
    if (callerSignal.aborted) {
      return Promise.reject(new DOMException("Aborted", "AbortError"));
    }
    return new Promise<R>((resolve, reject) => {
      const onAbort = () => reject(new DOMException("Aborted", "AbortError"));
      callerSignal.addEventListener("abort", onAbort, { once: true });
      promise.then(
        (v) => {
          callerSignal.removeEventListener("abort", onAbort);
          resolve(v);
        },
        (e) => {
          callerSignal.removeEventListener("abort", onAbort);
          reject(e);
        }
      );
    });
  };

  if (isGet && !options.body && inFlightRequests.has(inFlightKey)) {
    return raceCallerAbort(inFlightRequests.get(inFlightKey) as Promise<T>);
  }

  const headers: Record<string, string> = {
    ...DEFAULT_HEADERS,
    ...getUiAuthHeaders(),
    ...((options.headers as Record<string, string>) || {}),
  };

  // Decouple shared network fetch from caller's individual AbortSignal on shared GETs
  const fetchInit: RequestInit = isGet && !options.body
    ? { ...options, signal: undefined, headers }
    : { ...options, headers };

  const fetchPromise = (async () => {
    while (true) {
      try {
        const res = await fetchWithColdStartRetry(url, fetchInit);

        if (!res.ok) {
          let errorPayload: ApiErrorPayload;
          try {
            const json = await res.json();
            errorPayload = json.error || {
              code: `HTTP_${res.status}`,
              message: json.detail || json.message || res.statusText,
              retryable: res.status >= 500,
            };
          } catch {
            errorPayload = {
              code: `HTTP_${res.status}`,
              message: res.statusText || `HTTP error ${res.status}`,
              retryable: res.status >= 500,
            };
          }
          throw new ApiError(res.status, errorPayload);
        }

        const data = (await res.json()) as T;
        if (useCache && res.status !== 202) {
          const ts = Date.now();
          setMemoryCache(url, data, ts);
          saveToL2Cache(url, data, ts);
        }
        return data;
      } catch (err: unknown) {
        if (err instanceof Error && err.name === "AbortError") {
          throw err; // Re-throw aborts for caller-level handling
        }
        if (err instanceof ApiError) {
          throw err;
        }
        const message = err instanceof Error ? err.message : "Network transport failure";
        throw new ApiError(0, {
          code: "NETWORK_FAILURE",
          message,
          retryable: true,
        });
      } finally {
        if (isGet && !options.body) {
          inFlightRequests.delete(inFlightKey);
        }
      }
    }
  })();

  if (isGet && !options.body) {
    inFlightRequests.set(inFlightKey, fetchPromise);
    return raceCallerAbort(fetchPromise);
  }
  return fetchPromise;
}

/**
 * Prefetch lightweight stock data on row hover or arrow navigation.
 * CQRS & UI Honesty: Does NOT prefetch expensive /memo or /forecast endpoints on hover.
 */
// eslint-disable-next-line @typescript-eslint/no-unused-vars
export function prefetchStockBundle(_symbol?: string) {
  // Intentional no-op to eliminate multi-stock history request storms
}

// ─── Shared Type Definitions ──────────────────────────────────────────────────

export interface ScreenerCandidate {
  rank: number;
  symbol: string;
  trading_date?: string | null;
  age_days?: number;
  company_name: string;
  sector: string;
  sebi_cap_tier?: "LARGE" | "MID" | "SMALL" | string | null;
  adv_20d_cr?: number | null;
  close: number | null;
  sma_200: number | null;
  debt_to_equity: number | null;
  roe_pct: number | null;
  opm_pct: number | null;
  ret_20d: number | null;
  excess_ret_20d: number | null;
  composite_score: number | null;
  blended_score?: number | null;
  target_allocation_pct?: number | null;
  horizon_drivers?: string[];
  is_rebalance_target?: boolean | number;
  score_20d?: number | null;
  score_60d?: number | null;
  delivery_pct?: number | null;
  turnover_cr?: number | null;
  distance_52w_high?: number | null;
  distance_52w_low?: number | null;
  pct_from_52w_high?: number | null;
  data_completeness_score?: number | null;
  score_status?: string | null;
  price_above_sma200: boolean | number;
  is_watchlist: boolean | number;
}

export interface TradeDelta {
  symbol: string;
  current_weight: number;
  target_weight: number;
  target_allocation_pct?: number;
  current_allocation_pct?: number;
  delta: number;
  delta_pct?: number;
  action: "BUY" | "SELL" | "HOLD";
  blended_score?: number | null;
}

export interface RebalanceProposalResponse {
  proposal_id: string | null;
  session_date: string | null;
  model_composite_id: string | null;
  status: string;
  turnover_pct: number;
  projected_cost_bps: number;
  holdings_before: Record<string, number>;
  holdings_after: Record<string, number>;
  trade_deltas: TradeDelta[];
  active_horizons: number[];
  effective_weights: Record<string, number>;
  created_at?: string;
  message?: string;
}

export async function fetchLatestRebalanceProposal(signal?: AbortSignal): Promise<RebalanceProposalResponse> {
  return apiFetch<RebalanceProposalResponse>("/rebalance/latest", { signal });
}

export interface ScreenerResponse {
  as_of_date: string;
  screen_mode?: "common_session" | "latest_available" | string;
  total_candidates: number;
  active_universe_count?: number;
  same_session_verified_count?: number;
  latest_available_count?: number;
  verified_coverage_count?: number;
  is_stale?: boolean;
  coverage_note?: string | null;
  returned_count: number;
  cache_source?: string;
  cache_age_seconds?: number | null;
  results: ScreenerCandidate[];
}

export interface WatchlistItem {
  symbol: string;
  company_name: string;
  sector: string;
  sebi_cap_tier?: "LARGE" | "MID" | "SMALL" | string | null;
  adv_20d_cr?: number | null;
  close: number | null;
  ret_1d_pct: number | null;
  sma_200: number | null;
  dist_sma200_pct: number | null;
  price_above_sma200: boolean | number;
  roe_pct: number | null;
  debt_to_equity: number | null;
  opm_pct: number | null;
  ttm_pe: number | null;
  volatility_annualized: number | null;
  sparkline?: number[] | null;
}

export interface WatchlistResponse {
  count: number;
  watchlist: WatchlistItem[];
}

export interface SystemAccuracy {
  forecast_model: {
    total_evaluated: number;
    containment_80_pct: number | null;
    containment_95_pct: number | null;
    rmse_pct: number | null;
    mape_pct: number | null;
    target_benchmark_80: number;
    target_benchmark_95: number;
    status: string;
  };
  catalyst_model: {
    total_evaluated: number;
    directional_accuracy_pct: number | null;
    avg_5d_return_pct: number | null;
    status: string;
  };
  evaluated_at?: string;
}

export interface CandleData {
  time: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
}

export interface ProjectionStep {
  step: number;
  target_date: string;
  expected: number;
  upper_80: number;
  lower_80: number;
  upper_95: number;
  lower_95: number;
}

export interface ForecastData {
  symbol: string;
  as_of_date: string;
  current_close: number;
  annualized_volatility: number;
  volatility_regime: "LOW" | "NORMAL" | "ELEVATED";
  forecast_horizon_days: number;
  garch_parameters?: {
    omega: number;
    alpha: number;
    beta: number;
    persistence: number;
  };
  mean_reversion_anchor?: number;
  projections: ProjectionStep[];
}

export type VerdictType =
  | "STRONG_BUY_COMPOUNDER"
  | "TACTICAL_SWING_LONG"
  | "HOLD_FAIRLY_VALUED"
  | "AVOID_CAPITAL_PRESERVATION";

export interface DiagnosticItem {
  id: string;
  name: string;
  status: "PASS" | "CAUTION" | "FAIL";
  detail: string;
}

export interface InvestmentMemo {
  symbol: string;
  company_name: string;
  as_of_date: string;
  verdict: VerdictType;
  target_horizon: string;
  institutional_conviction_score: number;
  business_profile: {
    sector: string;
    industry: string;
    macro_sector: string;
    operating_segments: string;
    core_revenue_drivers: string;
    geographic_concentration: string;
  };
  bull_case: string[];
  bear_case: string[];
  health_checklist: DiagnosticItem[];
  key_metrics: {
    current_price: number;
    sma_20: number | null;
    sma_50: number | null;
    sma_200: number | null;
    ttm_pe: number | null;
    roe_pct: number | null;
    debt_to_equity: number | null;
    opm_pct: number | null;
    beta_60d_nifty: number | null;
    volatility_annualized: number | null;
  };
  forecast_cone_summary?: {
    expected_20d_price: number;
    upper_80: number;
    lower_80: number;
    upper_95: number;
    lower_95: number;
    upside_pct: number;
  };
  recent_news_count?: number;
  generated_at: string;
}

export interface NewsImpact {
  direction: "BULLISH" | "BEARISH" | "NEUTRAL" | string;
  horizon: "SHORT_TERM" | "MEDIUM_TERM" | string;
  affected_drivers: string[];
  rationale: string;
  confidence_score?: number;
}

export interface NewsArticle {
  id: string;
  title: string;
  source: string;
  published_at: string;
  article_url: string;
  summary: string[];
  impact: NewsImpact;
}

export interface NewsResponse {
  symbol: string;
  article_count: number;
  articles: NewsArticle[];
}

export interface MacroIndicator {
  symbol: string;
  label: string;
  value: number | null;
  unit: string;
  change_pct: number | null;
  source: string;
  observed_at?: string | null;
  freshness_status?: string;
}

export interface MacroResponse {
  status: string;
  timestamp?: string;
  retrieval_timestamp?: string;
  as_of_session?: string;
  indicators: MacroIndicator[];
}

export async function fetchMacroTelemetry(): Promise<MacroResponse> {
  return apiFetch<MacroResponse>("/macro");
}

export interface SupervisorStatus {
  status: string;
  supervisor_state: string;
  active_model_id?: string | null;
  model_name?: string | null;
  latest_settled_session: string;
  total_active_equities: number;
  universe_health_pct: number;
  last_ingestion_timestamp: string;
  daemon_started_at: string | null;
  macro_indicators?: MacroIndicator[];
}

export async function fetchSupervisorStatus(): Promise<SupervisorStatus> {
  return apiFetch<SupervisorStatus>("/supervisor/status");
}

export async function fetchStockTearsheet<T = unknown>(
  symbol: string,
  options: ApiFetchOptions = {}
): Promise<T> {
  return apiFetch<T>(`/stocks/${symbol.toUpperCase()}/tearsheet`, options);
}

export async function fetchStockForecast(
  symbol: string,
  options: ApiFetchOptions = {}
): Promise<ForecastData> {
  return apiFetch<ForecastData>(`/stocks/${symbol.toUpperCase()}/forecast?horizon_days=20`, options);
}

export async function fetchDisclosures<T = unknown>(
  symbol: string,
  options: ApiFetchOptions = {}
): Promise<T[]> {
  try {
    return await apiFetch<T[]>(`/stocks/${symbol.toUpperCase()}/disclosures`, options);
  } catch {
    try {
      const bundle = await fetchStockTearsheet<{ recent_disclosures?: T[] }>(symbol, options);
      return bundle?.recent_disclosures || [];
    } catch {
      return [];
    }
  }
}

export interface StockBundleResponse {
  symbol: string;
  tearsheet: {
    symbol?: string;
    company_name?: string;
    sector?: string;
    latest_ohlcv?: {
      close?: number;
      trading_date?: string;
      [key: string]: unknown;
    };
    factors?: Record<string, unknown>;
    history?: CandleData[];
    history_bar_count?: number;
    history_backfill_pending?: boolean;
    history_sources?: {
      first_date?: string | null;
      last_date?: string | null;
      total_bars?: number;
      sqlite_official_bars?: number;
      sqlite_vendor_bars?: number;
      milz_verified_bars?: number;
      archive_available?: boolean;
    };
    [key: string]: unknown;
  };
  forecast?: ForecastData | null;
  memo?: InvestmentMemo | null;
  news?: NewsArticle[] | NewsResponse | null;
}

export async function fetchStockBundle(
  symbol: string,
  options: ApiFetchOptions = {}
): Promise<StockBundleResponse> {
  const sym = symbol.toUpperCase().trim();
  return apiFetch<StockBundleResponse>(`/stocks/${sym}/bundle`, options);
}

export interface HistoryIngestionPending {
  status: "INGESTING";
  symbol: string;
  message?: string;
  progress_pct?: number;
  step?: string;
}

export type StockHistoryResult<TCandle = unknown> =
  | { kind: "candles"; candles: TCandle[] }
  | { kind: "ingesting"; info: HistoryIngestionPending };

export interface StockIngestionStatus {
  symbol: string;
  status: "READY" | "INGESTING" | "FAILED" | "NO_VERIFIED_HISTORY" | "NOT_STARTED" | "NOT_FOUND" | string;
  progress_pct?: number;
  step?: string;
  detail?: string;
  verified_history_ready?: boolean;
  verified_ohlcv_count?: number;
  raw_ohlcv_count?: number;
  quarantined_only?: boolean;
  ingestion_completed?: boolean;
}

export async function fetchStockHistory<TCandle = unknown>(
  symbol: string,
  limit = 30,
  options: ApiFetchOptions = {}
): Promise<StockHistoryResult<TCandle>> {
  const sym = symbol.toUpperCase().trim();
  const raw = await apiFetch<TCandle[] | HistoryIngestionPending>(
    `/stocks/${sym}/history?limit=${limit}`,
    options
  );
  if (Array.isArray(raw)) {
    return { kind: "candles", candles: raw };
  }
  if (raw && typeof raw === "object" && raw.status === "INGESTING") {
    return { kind: "ingesting", info: raw };
  }
  return { kind: "candles", candles: [] };
}

export async function fetchStockIngestionStatus(
  symbol: string,
  signal?: AbortSignal
): Promise<StockIngestionStatus> {
  const sym = symbol.toUpperCase().trim();
  return apiFetch<StockIngestionStatus>(`/stocks/${sym}/status`, {
    useCache: false,
    forceRefresh: true,
    signal,
  });
}

export async function fetchScreener(
  limit = 1500,
  options: ApiFetchOptions = {}
): Promise<ScreenerResponse> {
  return apiFetch<ScreenerResponse>(`/screener?limit=${limit}`, options);
}

export interface IngestResponse {
  status: string;
  job_id?: string;
  settled_date?: string;
  symbols_updated?: number;
  records_ingested?: number;
  factors_computed?: number;
  duration_seconds?: number;
  message: string;
  mode?: string;
}

export type IngestLifecycleStatus =
  | "idle"
  | "running"
  | "dispatched"
  | "completed"
  | "partial"
  | "failed"
  | "incomplete"
  | "error";

export const TERMINAL_INGEST_STATUSES: ReadonlySet<IngestLifecycleStatus> = new Set<IngestLifecycleStatus>([
  "dispatched",
  "completed",
  "partial",
  "failed",
  "incomplete",
  "error",
]);

export interface IngestStatusResponse {
  status: IngestLifecycleStatus;
  stage?: string;
  progress: number;
  total: number;
  requested_count?: number;
  attempted_count?: number;
  fetched_count?: number;
  persisted_count?: number;
  unavailable_count?: number;
  failed_count?: number;
  bars_inserted?: number;
  rss_halted?: boolean;
  data_ready?: boolean;
  vendor_sync_ready?: boolean;
  exchange_official_ready?: boolean;
  readiness_scope?: string;
  ml_promoted?: boolean;
  workflow?: string;
  workflow_purpose?: string;
  workflow_status?: string;
  dispatch_accepted?: boolean;
  current_batch?: number;
  total_batches?: number;
  last_symbol?: string | null;
  started_at?: string | null;
  batch_started_at?: string | null;
  batch_finished_at?: string | null;
  last_progress_at?: string | null;
  elapsed_sec?: number;
  message: string;
}

export interface JobSubmissionRequest {
  job_type: "UNIVERSE_EOD" | "MODEL_TOURNAMENT" | "FACTOR_RECOMPUTE" | string;
  payload?: Record<string, unknown>;
  priority?: number;
  idempotency_key?: string;
}

export interface JobSubmissionResponse {
  job_id: string;
  status: "QUEUED" | "RUNNING" | "SUCCEEDED" | "FAILED" | "CANCELLED";
  idempotency_key: string;
  poll_url: string;
  stream_url: string;
  message: string;
}

export interface JobRun {
  job_id: string;
  job_type: string;
  status: "QUEUED" | "RUNNING" | "SUCCEEDED" | "FAILED" | "CANCELLED";
  priority: number;
  idempotency_key: string;
  worker_id: string | null;
  progress_pct: number;
  current_stage: string | null;
  stage_message: string | null;
  items_total: number;
  items_processed: number;
  items_failed: number;
  attempt_count: number;
  max_retries: number;
  error_detail: string | null;
  result_payload: Record<string, unknown> | null;
  created_at: string;
  started_at: string | null;
  completed_at: string | null;
  lease_expires_at: string | null;
}

export interface JobEventPayload {
  job_id: string;
  status: string;
  progress_pct: number;
  stage?: string;
  message?: string;
  processed?: number;
  total?: number;
  result?: Record<string, unknown>;
  error?: string;
  timestamp?: string;
  [key: string]: unknown;
}

export async function submitJob(req: JobSubmissionRequest): Promise<JobSubmissionResponse> {
  const url = `${API_BASE}/jobs`;
  const res = await fetchWithColdStartRetry(url, {
    method: "POST",
    body: JSON.stringify(req),
    cache: "no-store",
  });
  if (!res.ok) {
    throw new Error(`Failed to submit job: HTTP ${res.status}`);
  }
  return (await res.json()) as JobSubmissionResponse;
}

export async function getJob(jobId: string): Promise<JobRun> {
  const url = `${API_BASE}/jobs/${encodeURIComponent(jobId)}`;
  const res = await fetch(url, {
    method: "GET",
    headers: DEFAULT_HEADERS,
    cache: "no-store",
  });
  if (!res.ok) {
    throw new Error(`Failed to fetch job ${jobId}: HTTP ${res.status}`);
  }
  return (await res.json()) as JobRun;
}

export function getEventStreamUrl(jobId?: string): string {
  const query = jobId ? `?job_id=${encodeURIComponent(jobId)}` : "";
  return `${API_BASE}/events/stream${query}`;
}

export async function triggerSystemIngest(): Promise<IngestResponse> {
  const url = `${API_BASE}/system/ingest`;
  const res = await fetchWithColdStartRetry(url, {
    method: "POST",
    cache: "no-store",
  });
  if (!res.ok && res.status !== 202) {
    throw new Error(`Ingest failed: HTTP ${res.status}`);
  }
  const data = (await res.json()) as IngestResponse;
  clearMemoryCache();
  return data;
}

export async function fetchIngestStatus(): Promise<IngestStatusResponse> {
  return apiFetch<IngestStatusResponse>("/ingest/status", {
    useCache: false,
    forceRefresh: true,
    cache: "no-store",
  });
}

// ─── Paper Trading Portfolio Types & Client API ───────────────────────────────

export interface PortfolioSummary {
  account_id: string;
  initial_capital?: number;
  net_capital_deployed?: number;
  account_type?: "SYSTEMATIC" | "MANUAL";
  engine_version?: string;
  fee_tier?: "RETAIL_MICRO" | "INSTITUTIONAL";
  cash_balance: number;
  invested_value: number;
  equity_value?: number;
  total_nav: number;
  unrealized_pnl: number;
  unrealized_pnl_pct: number;
  total_pnl: number;
  total_pnl_pct: number;
  total_friction_paid: number;
  positions_count: number;
  position_count?: number;
  updated_at: string;
}

export interface PortfolioPosition {
  position_id: string;
  symbol: string;
  quantity: number;
  average_entry_price: number;
  current_price: number;
  market_value: number;
  cost_basis: number;
  unrealized_pnl: number;
  unrealized_pnl_pct: number;
  weight_pct: number;
  updated_at: string;
}

export interface PortfolioOrder {
  order_id: string;
  account_id: string;
  proposal_id: string;
  symbol: string;
  action: "BUY" | "SELL";
  quantity: number;
  fill_price: number;
  friction_paid: number;
  thesis_note?: string;
  realized_pnl?: number;
  analysis_json?: string;
  executed_at: string;
}

export interface PortfolioExecuteResponse {
  proposal_id: string;
  account_id: string;
  status: string;
  orders_count: number;
  orders: Array<{
    order_id: string;
    symbol: string;
    action: "BUY" | "SELL";
    quantity: number;
    requested_quantity?: number;
    fill_price: number;
    gross_value: number;
    friction_paid: number;
    net_proceeds?: number;
    net_debit?: number;
    was_capped?: boolean;
  }>;
  total_friction_paid: number;
  cash_balance: number;
  invested_value: number;
  total_nav: number;
  executed_at: string;
}

export interface FrontPageAnalysisCard {
  momentum_verdict: string;
  trend_regime: string;
  rsi_14: number;
  volatility_ann_pct: number;
  signal_summary: string;
  tactical_rank?: number;
}

export interface ManualOrderPreview {
  account_id: string;
  symbol: string;
  action: "BUY" | "SELL";
  current_price: number;
  requested_inr?: number;
  requested_quantity?: number;
  calculated_quantity: number;
  gross_value: number;
  estimated_friction: number;
  net_cash_required: number;
  account_cash_balance: number;
  is_solvency_approved: boolean;
  reject_reason?: string | null;
  fee_tier: string;
  frontpage_card: FrontPageAnalysisCard;
}

export interface ManualTradeResponse {
  success: boolean;
  order_id: string;
  account_id: string;
  symbol: string;
  action: "BUY" | "SELL";
  quantity: number;
  fill_price: number;
  gross_value: number;
  friction_paid: number;
  net_cash_impact: number;
  realized_pnl: number;
  remaining_cash: number;
  total_nav: number;
  thesis_note: string;
  analysis_card: FrontPageAnalysisCard;
  executed_at: string;
}

export async function fetchPortfolioSummary(
  accountId = "paper_alpha_2",
  options: ApiFetchOptions = {}
): Promise<PortfolioSummary> {
  return apiFetch<PortfolioSummary>(`/portfolio/summary?account_id=${encodeURIComponent(accountId)}`, options);
}

export async function fetchPortfolioPositions(
  accountId = "paper_alpha_2",
  options: ApiFetchOptions = {}
): Promise<PortfolioPosition[]> {
  return apiFetch<PortfolioPosition[]>(`/portfolio/positions?account_id=${encodeURIComponent(accountId)}`, options);
}

export async function fetchPortfolioOrders(
  accountId = "paper_alpha_2",
  limit = 100,
  options: ApiFetchOptions = {}
): Promise<PortfolioOrder[]> {
  return apiFetch<PortfolioOrder[]>(`/portfolio/orders?account_id=${encodeURIComponent(accountId)}&limit=${limit}`, options);
}

export async function executePortfolioProposal(
  proposalId?: string,
  accountId = "paper_alpha_2"
): Promise<PortfolioExecuteResponse> {
  const url = `${getPortfolioProxyBase()}/execute`;
  const res = await fetch(url, {
    method: "POST",
    headers: DEFAULT_HEADERS,
    body: JSON.stringify({ proposal_id: proposalId || null, account_id: accountId }),
    cache: "no-store",
  });
  if (!res.ok) {
    const errorText = await res.text();
    throw new Error(`Execution failed (${res.status}): ${errorText}`);
  }
  clearMemoryCache();
  return (await res.json()) as PortfolioExecuteResponse;
}

export async function previewManualOrder(params: {
  accountId?: string;
  symbol: string;
  action: "BUY" | "SELL";
  amountInr?: number;
  quantity?: number;
}): Promise<ManualOrderPreview> {
  const query = new URLSearchParams({
    account_id: params.accountId || "paper_manual_1",
    symbol: params.symbol.toUpperCase(),
    action: params.action,
  });
  if (params.amountInr !== undefined && params.amountInr !== null) {
    query.set("amount_inr", params.amountInr.toString());
  }
  if (params.quantity !== undefined && params.quantity !== null) {
    query.set("quantity", params.quantity.toString());
  }
  return apiFetch<ManualOrderPreview>(`/portfolio/manual/preview?${query.toString()}`, false);
}

export async function executeManualTrade(params: {
  accountId?: string;
  symbol: string;
  action: "BUY" | "SELL";
  amountInr?: number;
  quantity?: number;
  thesisNote?: string;
}): Promise<ManualTradeResponse> {
  const url = `${getPortfolioProxyBase()}/manual/execute`;
  const res = await fetchWithColdStartRetry(url, {
    method: "POST",
    body: JSON.stringify({
      account_id: params.accountId || "paper_manual_1",
      symbol: params.symbol.toUpperCase(),
      action: params.action,
      amount_inr: params.amountInr || null,
      quantity: params.quantity || null,
      thesis_note: params.thesisNote || "",
    }),
    cache: "no-store",
  });
  if (!res.ok) {
    const errorText = await res.text();
    throw new Error(`Manual execution failed (${res.status}): ${errorText}`);
  }
  clearMemoryCache("/portfolio");
  return (await res.json()) as ManualTradeResponse;
}

export async function resetAccountCapital(params: {
  accountId: string;
  initialCapital: number;
  feeTier?: "RETAIL_MICRO" | "INSTITUTIONAL";
}): Promise<PortfolioSummary> {
  const url = `${getPortfolioProxyBase()}/capital/reset`;
  const res = await fetchWithColdStartRetry(url, {
    method: "POST",
    body: JSON.stringify({
      account_id: params.accountId,
      initial_capital: params.initialCapital,
      fee_tier: params.feeTier || "RETAIL_MICRO",
    }),
    cache: "no-store",
  });
  if (!res.ok) {
    const errorText = await res.text();
    throw new Error(`Reset capital failed (${res.status}): ${errorText}`);
  }
  clearMemoryCache("/portfolio");
  return (await res.json()) as PortfolioSummary;
}

export async function adjustAccountCash(params: {
  accountId: string;
  deltaCash: number;
}): Promise<PortfolioSummary> {
  const url = `${getPortfolioProxyBase()}/capital/adjust`;
  const res = await fetch(url, {
    method: "POST",
    headers: DEFAULT_HEADERS,
    body: JSON.stringify({
      account_id: params.accountId,
      delta_cash: params.deltaCash,
    }),
    cache: "no-store",
  });
  if (!res.ok) {
    const errorText = await res.text();
    throw new Error(`Adjust cash failed (${res.status}): ${errorText}`);
  }
  clearMemoryCache();
  return (await res.json()) as PortfolioSummary;
}

export async function executeRebalanceFlow(params: {
  accountId: string;
  sessionDate?: string;
  proposalId?: string;
}): Promise<PortfolioExecuteResponse> {
  const url = `${getPortfolioProxyBase()}/rebalance/execute`;
  const res = await fetch(url, {
    method: "POST",
    headers: DEFAULT_HEADERS,
    body: JSON.stringify({
      account_id: params.accountId,
      session_date: params.sessionDate || null,
      proposal_id: params.proposalId || null,
    }),
    cache: "no-store",
  });
  if (!res.ok) {
    const errorText = await res.text();
    throw new Error(`Rebalance execution failed (${res.status}): ${errorText}`);
  }
  clearMemoryCache();
  return (await res.json()) as PortfolioExecuteResponse;
}

// ─── Universe Expansion & ML Telemetry Client API ─────────────────────────────

export interface UniverseStatus {
  total_universe_symbols: number;
  active_ohlcv_symbols: number;
  completed_symbols: number;
  pending_symbols: number;
  in_progress_symbols: number;
  failed_symbols: number;
  completion_pct: number;
  total_bars_ingested: number;
  earliest_historical_date: string;
  latest_historical_date: string;
  target_depth_years: number;
}

export async function fetchUniverseStatus(options: ApiFetchOptions = {}): Promise<UniverseStatus> {
  return apiFetch<UniverseStatus>("/system/universe/status", options);
}

export async function triggerUniverseExpansion(params?: {
  batchSize?: number;
  targetStartDate?: string;
  runSeedOnly?: boolean;
}): Promise<Record<string, unknown>> {
  const url = `${API_BASE}/system/universe/expand`;
  const res = await fetch(url, {
    method: "POST",
    headers: DEFAULT_HEADERS,
    body: JSON.stringify({
      batch_size: params?.batchSize ?? 15,
      target_start_date: params?.targetStartDate ?? "2011-01-01",
      run_seed_only: params?.runSeedOnly ?? false,
    }),
    cache: "no-store",
  });
  if (!res.ok) {
    throw new Error(`Universe expansion failed: ${await res.text()}`);
  }
  return await res.json();
}

export interface MLTelemetry {
  total_runs_evaluated: number;
  active_champions: Record<string, {
    model_family: string;
    rank_ic: number;
    hit_rate_pct: number;
    feature_weights: Record<string, number>;
  }>;
  training_runs: Array<{
    run_id: string;
    trained_at: string;
    model_family: string;
    horizon_days: number;
    train_start_date: string;
    train_end_date: string;
    total_samples: number;
    unique_symbols: number;
    oos_ic_mean: number;
    oos_rank_ic_mean: number;
    oos_ic_ir: number;
    oos_hit_rate_pct: number;
    top_decile_spread_bps: number;
    feature_weights: Record<string, number>;
    is_champion: boolean;
  }>;
}

export async function fetchMLTelemetry(limit = 25, options: ApiFetchOptions = {}): Promise<MLTelemetry> {
  return apiFetch<MLTelemetry>(`/ml/telemetry?limit=${limit}`, options);
}

export async function triggerMLTraining(horizons = [5, 20, 60]): Promise<Record<string, unknown>> {
  const url = `${API_BASE}/ml/train`;
  const res = await fetch(url, {
    method: "POST",
    headers: DEFAULT_HEADERS,
    body: JSON.stringify({ horizons }),
    cache: "no-store",
  });
  if (!res.ok) {
    throw new Error(`ML training failed: ${await res.text()}`);
  }
  return await res.json();
}

// ─── Systematic Portfolio Backtest Types & Client API ──────────────────────────

export interface BacktestSummaryMetrics {
  initial_capital: number;
  final_nav: number;
  total_return_pct: number;
  benchmark_return_pct: number;
  alpha_pct: number;
  cagr_pct: number;
  benchmark_cagr_pct?: number;
  alpha_cagr_pct?: number;
  annualized_volatility_pct: number;
  sharpe_ratio: number;
  sortino_ratio: number;
  max_drawdown_pct: number;
  calmar_ratio: number;
  win_rate_pct: number;
  total_rebalances: number;
  total_trades: number;
  total_friction_paid: number;
  friction_drag_bps: number;
  start_date: string;
  end_date: string;
  trading_sessions: number;
  strategy_mode: string;
  top_n: number;
  rebalance_every_n_days: number;
  rebalance_cadence?: number;
}

export interface BacktestEquityCurvePoint {
  date: string;
  trading_date?: string;
  nav: number;
  strategy_nav?: number;
  portfolio_value?: number;
  benchmark_nav: number;
  benchmark_value?: number;
  cash: number;
  cash_balance?: number;
  drawdown_pct: number;
  benchmark_drawdown_pct: number;
}

export interface BacktestRebalanceLogEntry {
  date: string;
  nav?: number;
  nav_before: number;
  nav_after: number;
  turnover_pct: number;
  orders_count: number;
  friction_paid: number;
  top_holdings: string[];
  holdings_count: number;
}

export interface PortfolioBacktestResponse {
  summary_metrics: BacktestSummaryMetrics;
  equity_curve: BacktestEquityCurvePoint[];
  rebalance_log: BacktestRebalanceLogEntry[];
}

export interface BacktestPresetsResponse {
  strategy_modes: Array<{ id: string; name: string; description: string }>;
  top_n_options: number[];
  frequency_options: Array<{ label: string; value: number }>;
  default_config: {
    initial_capital: number;
    top_n: number;
    rebalance_every_n_days: number;
    rebalance_cadence?: number;
    strategy_mode: string;
    start_date: string;
    end_date: string;
  };
  date_bounds: { start_date: string; end_date: string };
}

export interface BacktestRequestPayload {
  start_date?: string;
  end_date?: string;
  initial_capital?: number;
  top_n?: number;
  rebalance_every_n_days?: number;
  rebalance_cadence?: number;
  strategy_mode?: string;
}

export async function fetchBacktestPresets(): Promise<BacktestPresetsResponse> {
  return apiFetch<BacktestPresetsResponse>("/backtest/presets");
}

export async function runPortfolioBacktest(
  payload: BacktestRequestPayload
): Promise<PortfolioBacktestResponse> {
  const url = `${API_BASE}/backtest/run`;
  const res = await fetch(url, {
    method: "POST",
    headers: DEFAULT_HEADERS,
    body: JSON.stringify(payload),
    cache: "no-store",
  });
  if (!res.ok) {
    const errorText = await res.text();
    throw new Error(`Backtest simulation failed (${res.status}): ${errorText}`);
  }
  return (await res.json()) as PortfolioBacktestResponse;
}

export interface MultiStockCompareRequestPayload {
  symbols: string[];
  start_date?: string;
  end_date?: string;
  benchmark_symbol?: string;
}

export interface StockComparisonMetric {
  key?: string;
  symbol: string;
  company_name?: string;
  sector?: string;
  is_benchmark?: boolean;
  is_basket?: boolean;
  total_return_pct: number;
  cagr_pct: number;
  annualized_volatility_pct: number;
  sharpe_ratio: number;
  sortino_ratio?: number;
  calmar_ratio?: number;
  max_drawdown_pct: number;
  beta_to_bench: number;
  alpha_annual_pct?: number;
  information_ratio?: number;
  win_rate_pct?: number;
  var_95_daily_pct?: number;
  sessions_count?: number;
  active_start_date?: string | null;
  active_end_date?: string | null;
  roe_pct?: number | null;
  debt_to_equity?: number | null;
  opm_pct?: number | null;
  rsi_14?: number | null;
  price_above_sma200?: boolean | null;
}

export interface CompareDiversificationSummary {
  avg_pairwise_correlation: number | null;
  best_diversifier_pair: { pair: [string, string]; correlation: number } | null;
  highest_correlation_pair: { pair: [string, string]; correlation: number } | null;
  avg_asset_volatility_pct: number;
  basket_volatility_pct: number;
  avg_asset_mdd_pct: number;
  basket_mdd_pct: number;
  diversification_ratio: number;
}

export interface MultiStockCompareResponse {
  start_date: string;
  end_date: string;
  benchmark_symbol: string;
  symbols: string[];
  normalized_series: Array<Record<string, string | number | null>>;
  drawdown_series?: Array<Record<string, string | number | null>>;
  comparison_metrics: Record<string, StockComparisonMetric>;
  correlation_matrix: Record<string, Record<string, number>>;
  diversification_summary?: CompareDiversificationSummary;
  radar_scores: Record<
    string,
    { quality: number | null; momentum: number | null; trend: number | null; volatility: number | null }
  >;
}

export async function runMultiStockComparison(
  payload: MultiStockCompareRequestPayload
): Promise<MultiStockCompareResponse> {
  const url = `${API_BASE}/backtest/compare`;
  const res = await fetch(url, {
    method: "POST",
    headers: DEFAULT_HEADERS,
    body: JSON.stringify(payload),
    cache: "no-store",
  });
  if (!res.ok) {
    const errorText = await res.text();
    throw new Error(`Comparison failed (${res.status}): ${errorText}`);
  }
  return (await res.json()) as MultiStockCompareResponse;
}

export interface CausalCatalyst {
  id: number;
  symbol: string;
  company_name: string;
  sector: string;
  move_pct: number;
  rvol: number;
  classification: "Idiosyncratic Single-Stock Alpha" | "Sector-Wide Basket Momentum" | string;
  causal_headline: string;
  causal_bullets: string[];
  triggered_at: string;
  pillar1?: {
    latest_price: number;
    move_pct: number;
    volume: number;
    avg_vol_20d: number;
    rvol: number;
    dist_52w_high_pct: number;
    dist_52w_low_pct: number;
    dist_sma200_pct: number;
    round_level_desc: string;
  };
  pillar2?: {
    sector: string;
    sector_mean_ret: number;
    advances: number;
    declines: number;
    nifty_ret: number;
    classification: string;
    alpha_narrative: string;
  };
  pillar3?: {
    events_count: number;
    events: string[];
    summary: string;
  };
  pillar4?: {
    headlines_count: number;
    headlines: string[];
    top_story: string;
  };
}

export async function fetchLiveCatalysts(limit: number = 20): Promise<CausalCatalyst[]> {
  const data = await apiFetch<{ count: number; catalysts: CausalCatalyst[] }>(
    `/catalysts/live?limit=${limit}`,
    { useCache: false }
  );
  return data.catalysts || [];
}

export async function fetchSymbolCatalyst(
  symbol: string,
  options: { signal?: AbortSignal; fallback?: boolean } = {}
): Promise<{ catalysts: CausalCatalyst[]; latest: CausalCatalyst | null }> {
  try {
    const fallbackParam = options.fallback !== false ? "true" : "false";
    const data = await apiFetch<{
      status: string;
      symbol: string;
      catalysts: CausalCatalyst[];
      latest: CausalCatalyst | null;
    }>(`/catalysts/symbol/${encodeURIComponent(symbol)}?fallback=${fallbackParam}`, {
      signal: options.signal,
      useCache: true,
    });
    return {
      catalysts: data.catalysts || [],
      latest: data.latest || (data.catalysts && data.catalysts.length > 0 ? data.catalysts[0] : null),
    };
  } catch (err) {
    console.warn(`[API] Failed to fetch catalyst for ${symbol}:`, err);
    return { catalysts: [], latest: null };
  }
}

export async function toggleWatchlist(
  symbol: string,
  add: boolean,
  metadata?: { target_price?: number; stop_loss?: number; notes?: string }
): Promise<{ success: boolean; is_watchlist: boolean }> {
  try {
    const sym = symbol.trim().toUpperCase();
    if (add) {
      await apiFetch<{ status: string; is_watchlist: boolean }>("/watchlist", {
        method: "POST",
        body: JSON.stringify({
          symbol: sym,
          target_price: metadata?.target_price,
          stop_loss: metadata?.stop_loss,
          notes: metadata?.notes,
        }),
      });
      clearMemoryCache("/watchlist");
      clearMemoryCache("/screener");
      if (typeof window !== "undefined") {
        window.dispatchEvent(
          new CustomEvent("mil:watchlist-change", { detail: { symbol: sym, is_watchlist: true } })
        );
      }
      return { success: true, is_watchlist: true };
    } else {
      try {
        await apiFetch<{ status: string; is_watchlist: boolean }>(`/watchlist/${encodeURIComponent(sym)}`, {
          method: "DELETE",
        });
      } catch {
        await apiFetch<{ status: string; is_watchlist: boolean }>("/watchlist", {
          method: "POST",
          body: JSON.stringify({ symbol: sym, action: "remove" }),
        });
      }
      clearMemoryCache("/watchlist");
      clearMemoryCache("/screener");
      if (typeof window !== "undefined") {
        window.dispatchEvent(
          new CustomEvent("mil:watchlist-change", { detail: { symbol: sym, is_watchlist: false } })
        );
      }
      return { success: true, is_watchlist: false };
    }
  } catch (err) {
    console.error(`Failed to toggle watchlist for ${symbol}:`, err);
    return { success: false, is_watchlist: !add };
  }
}

// =========================================================================
// ZERO-PII ENCRYPTED ANGEL ONE TRADEBOOK API HELPERS
// =========================================================================

export interface TradebookClosedTrade {
  symbol: string;
  isin: string;
  scrip_name: string;
  qty: number;
  buy_date: string;
  sell_date: string;
  hold_days: number;
  avg_buy_price: number;
  buy_value: number;
  avg_sell_price: number;
  sell_value: number;
  gross_pnl: number;
  trade_charges: number;
  dp_charge: number;
  net_pnl: number;
  net_return_pct: number;
  outcome: "WIN" | "LOSS";
}

export interface TradebookOpenHolding {
  symbol: string;
  isin: string;
  scrip_name: string;
  qty: number;
  avg_buy_price: number;
  buy_value: number;
  closing_rate: number;
  current_value: number;
  unrealized_pnl: number;
  unrealized_pnl_pct: number;
}

export interface TradebookScripAttribution {
  symbol: string;
  company_name: string;
  trades: number;
  wins: number;
  losses: number;
  win_rate_pct: number;
  gross_pnl: number;
  trade_charges: number;
  dp_charges: number;
  net_pnl: number;
}

export interface TradebookEquityPoint {
  date: string;
  symbol: string;
  trade_net_pnl: number;
  cum_gross_pnl: number;
  cum_net_pnl: number;
  cum_friction: number;
  drawdown_inr: number;
}

export interface TradebookMonthlyPnl {
  month: string;
  trades: number;
  wins: number;
  win_rate_pct: number;
  gross_pnl: number;
  friction: number;
  net_pnl: number;
}

export interface TradebookCapitalEntry {
  transaction_type: string;
  tx_date: string;
  voucher: string;
  debit: number;
  credit: number;
  running_balance: number;
}

export interface TradebookSummary {
  total_capital: number;
  realized_gross_pnl: number;
  total_trade_taxes: number;
  total_dp_charges: number;
  total_friction: number;
  dp_share_of_friction_pct?: number;
  true_net_pnl: number;
  net_roi_pct: number;
  total_trades: number;
  win_count: number;
  loss_count: number;
  win_rate_pct: number;
  profit_factor: number;
  avg_hold_days: number;
  fee_drag_pct: number;
  expectancy_inr?: number;
  avg_win_inr?: number;
  avg_loss_inr?: number;
  payoff_ratio?: number;
  max_drawdown_inr?: number;
  best_trade?: { symbol: string; net_pnl: number; net_return_pct: number; sell_date: string } | null;
  worst_trade?: { symbol: string; net_pnl: number; net_return_pct: number; sell_date: string } | null;
  open_count: number;
  open_invested: number;
  open_current: number;
  open_unrealized_pnl: number;
  open_unrealized_pct: number;
  closed_trades: TradebookClosedTrade[];
  open_holdings: TradebookOpenHolding[];
  scrip_attribution: TradebookScripAttribution[];
  equity_curve?: TradebookEquityPoint[];
  monthly_pnl?: TradebookMonthlyPnl[];
  capital_ledger?: TradebookCapitalEntry[];
  merge_stats?: {
    files_processed: number;
    executions_merged: number;
    closed_roundtrips_merged: number;
    open_holdings_merged: number;
    dp_charges_merged: number;
    capital_entries_merged: number;
  };
}

export async function fetchTradebookSummary(): Promise<TradebookSummary> {
  const url = `${getPortfolioProxyBase()}/tradebook/summary`;
  const res = await fetch(url, { cache: "no-store" });
  if (!res.ok) {
    const errorText = await res.text();
    throw new Error(`Failed to fetch tradebook summary (${res.status}): ${errorText}`);
  }
  return (await res.json()) as TradebookSummary;
}

export async function uploadTradebookFiles(files: File[]): Promise<TradebookSummary> {
  const url = `${getPortfolioProxyBase()}/tradebook/upload`;
  const formData = new FormData();
  for (const file of files) {
    formData.append("files", file);
  }
  const res = await fetch(url, {
    method: "POST",
    body: formData,
    cache: "no-store",
  });
  if (!res.ok) {
    const errorText = await res.text();
    throw new Error(`Upload failed (${res.status}): ${errorText}`);
  }
  clearMemoryCache();
  return (await res.json()) as TradebookSummary;
}

export function getTradebookExportUrl(format: "xlsx" | "csv" = "xlsx"): string {
  const base = `${getPortfolioProxyBase()}/tradebook/export`;
  return format === "csv" ? `${base}?format=csv` : base;
}

export interface TraderDNAProfile {
  total_capital: number;
  realized_net_pnl: number;
  realized_gross_pnl: number;
  total_trade_taxes: number;
  total_dp_charges: number;
  total_friction: number;
  fee_drag_pct: number;
  total_trades: number;
  win_count: number;
  winning_trades: number;
  loss_count: number;
  losing_trades: number;
  win_rate_pct: number;
  avg_ticket_size: number;
  avg_breakeven_pct: number;
  median_hold_days: number;
  early_exit_rate_pct: number;
  max_drawdown: number;
  half_size_guard: boolean;
  size_multiplier: number;
  avg_hold_days_winners: number;
  avg_hold_days_losers: number;
  holding_window_bias: string;
  win_rate_under_3d: number;
  win_rate_5_to_15d: number;
  consecutive_losses: number;
  consecutive_loss_streak: number;
  last_loss_amount: number;
  last_loss_date?: string | null;
  cooldown_active: boolean;
  defensive_cooldown_active: boolean;
  cooldown_reasons: string[];
  max_ticket_allowed: number;
  coaching_badge: string;
  open_positions: Array<{
    symbol: string;
    isin?: string;
    scrip_name?: string;
    qty: number;
    quantity: number;
    avg_buy_price: number;
    buy_value: number;
    live_ltp: number;
    unrealized_pnl: number;
    unrealized_pct: number;
    breakeven_price: number;
    points_to_breakeven: number;
  }>;
  total_unrealized_pnl: number;
}

export interface TournamentCandidate {
  candidate_id: string;
  candidate_name: string;
  cpcv_mean_sharpe: number;
  baseline_net_sharpe: number;
  excess_sharpe_vs_baseline: number;
  deflated_sharpe_ratio: number;
  sharpe_star_hurdle: number;
  abstention_rate: number;
  traded_signals_count: number;
  abstained_signals_count: number;
  promotion_status: string;
  mean_return: number;
  std_return: number;
  skewness: number;
  excess_kurtosis: number;
  p05_return: number;
  p50_return: number;
  p95_return: number;
}

export interface TournamentSummary {
  run_id?: string;
  created_at?: string;
  age_days?: number | null;
  is_stale?: boolean;
  freshness_status?: "FRESH" | "STALE" | "UNKNOWN";
  horizon_days?: number;
  n_splits?: number;
  n_test_splits?: number;
  cpcv_combinations?: number;
  min_meta_prob?: number;
  reference_ticket?: number;
  status?: string;
  active_champion: string;
  promotion_verdict: string;
  baseline: {
    name: string;
    mean_net_sharpe: number;
    split_sharpes?: number[];
    total_signals?: number;
    mean_return?: number;
    std_return?: number;
    skewness?: number;
    excess_kurtosis?: number;
    p05_return?: number;
    p50_return?: number;
    p95_return?: number;
  };
  candidates: TournamentCandidate[];
  champion: TournamentCandidate;
  holdout_net_sharpe?: number;
}

export async function fetchTraderDNAProfile(): Promise<TraderDNAProfile> {
  const url = `${getPortfolioProxyBase()}/trader-dna`;
  const res = await fetch(url, { cache: "no-store" });
  if (!res.ok) {
    const errorText = await res.text();
    throw new Error(`Failed to fetch Trader DNA (${res.status}): ${errorText}`);
  }
  return (await res.json()) as TraderDNAProfile;
}

export async function fetchTournamentSummary(): Promise<TournamentSummary> {
  const url = `${API_BASE}/models/tournament`;
  const res = await fetch(url, { cache: "no-store" });
  if (!res.ok) {
    const errorText = await res.text();
    throw new Error(`Failed to fetch Tournament Summary (${res.status}): ${errorText}`);
  }
  return (await res.json()) as TournamentSummary;
}

export type DomainStatusState =
  | "CURRENT"
  | "STALE"
  | "PARTIAL"
  | "UNAVAILABLE"
  | "PENDING"
  | "FAILED"
  | "NOT_IN_UNIVERSE"
  | string;

export interface DomainSourceCatalogEntry {
  primary_source: string;
  secondary_source?: string;
  fallback_source?: string | null;
  provenance_class: string;
  historical_depth: string;
  rate_limit: string;
  licensing_terms: string;
  free_source_viable: boolean;
  notes?: string;
}

export interface DomainCardSummary {
  domain: string;
  status: DomainStatusState;
  active_universe_count: number;
  covered_symbols: number;
  status_breakdown: Record<string, number>;
  total_rows: number;
  official_rows: number;
  vendor_rows: number;
  min_date: string | null;
  max_date: string | null;
  survives_redeploy: boolean;
  persistence_mode: string;
  last_durable_sync_at: string | null;
  source_catalog: DomainSourceCatalogEntry;
}

export interface SymbolDomainEntry {
  domain: string;
  status: DomainStatusState;
  source: string;
  provenance_class: string;
  rows_count: number;
  official_rows: number;
  vendor_rows: number;
  min_date: string | null;
  max_date: string | null;
  last_attempt_at: string | null;
  last_success_at: string | null;
  next_retry_at: string | null;
  last_error: string | null;
  queue_status: string | null;
  survives_redeploy: boolean;
}

export interface SymbolDomainCoverage {
  symbol: string;
  in_universe: boolean;
  isin: string | null;
  company_name: string | null;
  sector: string | null;
  domains: Record<string, SymbolDomainEntry>;
}

export interface DomainQueueFailure {
  symbol: string;
  domain: string;
  queue_status: string;
  attempt_count: number;
  next_retry_at: string | null;
  last_error: string | null;
  updated_at: string | null;
}

export interface DomainCoverageSummary {
  active_universe_count: number;
  common_verified_session_date: string | null;
  common_verified_session_symbols: number;
  latest_ohlcv_date: string | null;
  ohlcv_depth_distribution: Record<string, number>;
  ohlcv_freshness_distribution: Record<string, number>;
  domains: Record<string, DomainCardSummary>;
  durability: {
    durable_state_status: string;
    durable_backends_active: string[];
    azure_blob_configured: boolean;
    survives_redeploy: boolean;
    dirty_domains: string[];
    last_domain_flush_at: string | null;
  };
  queue: {
    counts: Record<string, number>;
    recent_failures: DomainQueueFailure[];
  };
  sources: Record<string, DomainSourceCatalogEntry>;
}

export interface DomainCoverageResponse {
  summary: DomainCoverageSummary;
  total_matched: number;
  offset: number;
  limit: number;
  symbols: SymbolDomainCoverage[];
}

export async function fetchSystemDataCoverage(params?: {
  symbol?: string;
  domain?: string;
  statusFilter?: string;
  limit?: number;
  offset?: number;
}): Promise<DomainCoverageResponse> {
  const qs = new URLSearchParams();
  if (params?.symbol) qs.set("symbol", params.symbol.trim().toUpperCase());
  if (params?.domain) qs.set("domain", params.domain);
  if (params?.statusFilter) qs.set("status_filter", params.statusFilter);
  if (typeof params?.limit === "number") qs.set("limit", String(params.limit));
  if (typeof params?.offset === "number") qs.set("offset", String(params.offset));
  const query = qs.toString();
  const url = `${API_BASE}/system/data-coverage${query ? `?${query}` : ""}`;
  const res = await fetch(url, { cache: "no-store" });
  if (!res.ok) {
    const errorText = await res.text();
    throw new Error(`Failed to fetch Domain Coverage (${res.status}): ${errorText}`);
  }
  return (await res.json()) as DomainCoverageResponse;
}


