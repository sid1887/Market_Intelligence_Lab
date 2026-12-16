export type ChartKind =
  | "StockChart"
  | "BacktestEquity"
  | "BacktestDrawdown"
  | "BacktestCompare";

export interface ChartLifecycleBucket {
  created: number;
  removed: number;
  active: number;
}

export interface ChartLifecycleState {
  total: ChartLifecycleBucket;
  byKind: Record<ChartKind, ChartLifecycleBucket>;
}

declare global {
  interface Window {
    __MIL_ENABLE_CHART_LIFECYCLE__?: boolean;
    __milChartLifecycle?: ChartLifecycleState;
  }
}

function getBucket(): ChartLifecycleState {
  if (!window.__milChartLifecycle) {
    window.__milChartLifecycle = {
      total: { created: 0, removed: 0, active: 0 },
      byKind: {
        StockChart: { created: 0, removed: 0, active: 0 },
        BacktestEquity: { created: 0, removed: 0, active: 0 },
        BacktestDrawdown: { created: 0, removed: 0, active: 0 },
        BacktestCompare: { created: 0, removed: 0, active: 0 },
      },
    };
  }
  return window.__milChartLifecycle;
}

/**
 * Wraps a lightweight-charts instance's `.remove()` method ONLY when test-mode
 * `window.__MIL_ENABLE_CHART_LIFECYCLE__ === true` is explicitly set.
 * In normal production use, returns `chart` untouched without allocating globals.
 */
export function trackChartInstance<T extends { remove: () => void }>(kind: ChartKind, chart: T): T {
  if (typeof window === "undefined" || !window.__MIL_ENABLE_CHART_LIFECYCLE__) {
    return chart;
  }
  const state = getBucket();
  state.total.created += 1;
  state.total.active += 1;
  state.byKind[kind].created += 1;
  state.byKind[kind].active += 1;

  const origRemove = chart.remove.bind(chart);
  let removed = false;
  chart.remove = () => {
    try {
      return origRemove();
    } finally {
      if (!removed) {
        removed = true;
        state.total.removed += 1;
        state.total.active = Math.max(0, state.total.active - 1);
        state.byKind[kind].removed += 1;
        state.byKind[kind].active = Math.max(0, state.byKind[kind].active - 1);
      }
    }
  };
  return chart;
}
