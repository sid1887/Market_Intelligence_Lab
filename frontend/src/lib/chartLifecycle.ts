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
    __milChartLifecycle?: ChartLifecycleState;
  }
}

function getBucket(): ChartLifecycleState | null {
  if (typeof window === "undefined") return null;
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

export function recordChartCreated(kind: ChartKind): void {
  const state = getBucket();
  if (!state) return;
  state.total.created += 1;
  state.total.active += 1;
  state.byKind[kind].created += 1;
  state.byKind[kind].active += 1;
}

export function recordChartRemoved(kind: ChartKind): void {
  const state = getBucket();
  if (!state) return;
  state.total.removed += 1;
  state.total.active = Math.max(0, state.total.active - 1);
  state.byKind[kind].removed += 1;
  state.byKind[kind].active = Math.max(0, state.byKind[kind].active - 1);
}
