"use client";

import React, { useState, useEffect, useCallback, useMemo } from "react";
import Link from "next/link";
import dynamic from "next/dynamic";
import {
  apiFetch,
  peekCachedData,
  runMultiStockComparison,
  MultiStockCompareResponse,
  ScreenerCandidate,
  ScreenerResponse,
  StockComparisonMetric,
} from "@/lib/api";
import {
  Plus,
  X,
  Play,
  Loader2,
  ShieldAlert,
  Percent,
  Activity,
  Layers,
  Sparkles,
  BarChart2,
  Sliders,
  Trophy,
  GitCompare,
  Download,
  ArrowUpDown,
  TrendingDown,
} from "lucide-react";

// Dynamic import with SSR disabled for lightweight-charts
const BacktestCompareChart = dynamic(() => import("./BacktestCompareChart"), {
  ssr: false,
  loading: () => (
    <div className="h-[380px] w-full flex items-center justify-center bg-slate-900/60 rounded-xl border border-slate-800 text-xs font-mono text-slate-500">
      <Loader2 className="w-5 h-5 animate-spin text-cyan-400 mr-2" />
      Initializing Comparison Engine Canvas...
    </div>
  ),
});

const POPULAR_SUGGESTIONS = [
  "TCS",
  "INFY",
  "HCLTECH",
  "RELIANCE",
  "HDFCBANK",
  "ICICIBANK",
  "LT",
  "SBIN",
  "TATAMOTORS",
  "BHARTIARTL",
];

const getTodayDate = () => new Date().toISOString().split("T")[0];
const getYearsAgoDate = (years: number) => {
  const d = new Date();
  d.setFullYear(d.getFullYear() - years);
  return d.toISOString().split("T")[0];
};

const TIMEFRAME_PRESETS = [
  { label: "COVID Crash 2020", start: "2020-01-01", end: "2020-06-30", isRegime: true },
  { label: "2022 Rate Cycle", start: "2022-01-01", end: "2022-12-31", isRegime: true },
  { label: "2024 Election Volatility", start: "2024-05-01", end: "2024-06-30", isRegime: true },
  { label: "1Y", start: getYearsAgoDate(1), end: getTodayDate() },
  { label: "3Y", start: getYearsAgoDate(3), end: getTodayDate() },
  { label: "5Y", start: getYearsAgoDate(5), end: getTodayDate() },
  { label: "MAX", start: "2015-01-01", end: getTodayDate() },
];

const SECTOR_BASKETS: ReadonlyArray<{ label: string; symbols: string[] }> = [
  { label: "IT Majors", symbols: ["TCS", "INFY", "HCLTECH", "WIPRO"] },
  { label: "Private Banks", symbols: ["HDFCBANK", "ICICIBANK", "AXISBANK", "KOTAKBANK"] },
  { label: "Energy & PSU", symbols: ["RELIANCE", "SBIN", "NTPC", "ONGC"] },
  { label: "Pharma", symbols: ["SUNPHARMA", "DRREDDY", "CIPLA", "DIVISLAB"] },
  { label: "Auto & Infra", symbols: ["MARUTI", "M&M", "LT", "TATAMOTORS"] },
];

type CompareSortKey =
  | "total_return_pct"
  | "cagr_pct"
  | "annualized_volatility_pct"
  | "sharpe_ratio"
  | "sortino_ratio"
  | "calmar_ratio"
  | "max_drawdown_pct"
  | "beta_to_bench"
  | "alpha_annual_pct"
  | "roe_pct";

export default function CompareTerminal() {
  const [symbols, setSymbols] = useState<string[]>(["TCS", "INFY", "HCLTECH"]);
  const [newSymbolInput, setNewSymbolInput] = useState<string>("");
  const [universeList, setUniverseList] = useState<ScreenerCandidate[]>([]);
  const [showSuggestions, setShowSuggestions] = useState<boolean>(false);
  const [startDate, setStartDate] = useState<string>(() => getYearsAgoDate(5));
  const [endDate, setEndDate] = useState<string>(() => getTodayDate());
  const [activePreset, setActivePreset] = useState<string>("5Y");
  const [chartMode, setChartMode] = useState<"normalized" | "drawdown">("normalized");
  const [showBasket, setShowBasket] = useState<boolean>(true);
  const [sortBy, setSortBy] = useState<CompareSortKey>("total_return_pct");
  const [sortAsc, setSortAsc] = useState<boolean>(false);

  const [loading, setLoading] = useState<boolean>(false);
  const [result, setResult] = useState<MultiStockCompareResponse | null>(null);
  const [error, setError] = useState<string | null>(null);

  const executeComparison = useCallback(
    async (syms: string[], start: string, end: string) => {
      if (syms.length === 0) return;
      setLoading(true);
      setError(null);
      try {
        const data = await runMultiStockComparison({
          symbols: syms,
          start_date: start,
          end_date: end,
          benchmark_symbol: "BENCHMARK",
        });
        setResult(data);
      } catch (err: unknown) {
        const msg = err instanceof Error ? err.message : String(err);
        setError(msg);
      } finally {
        setLoading(false);
      }
    },
    []
  );

  // Auto-run on mount with defaults + load universe autocomplete list
  useEffect(() => {
    executeComparison(symbols, startDate, endDate);
    const cached = peekCachedData<ScreenerResponse>("/screener?limit=1500");
    if (cached?.results?.length) {
      setUniverseList(cached.results);
    } else {
      apiFetch<ScreenerResponse>("/screener?limit=1500", true)
        .then((res) => {
          if (res?.results?.length) setUniverseList(res.results);
        })
        .catch(() => {});
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const autocompleteMatches = useMemo(() => {
    const q = newSymbolInput.trim().toUpperCase();
    if (!q || universeList.length === 0) return [];
    return universeList
      .filter(
        (c) =>
          !symbols.includes(c.symbol) &&
          (c.symbol.includes(q) || (c.company_name || "").toUpperCase().includes(q))
      )
      .slice(0, 6);
  }, [newSymbolInput, universeList, symbols]);

  const handleApplyBasketPreset = (basketSymbols: string[]) => {
    setSymbols(basketSymbols);
    executeComparison(basketSymbols, startDate, endDate);
  };

  const handleExportCsv = () => {
    if (!result?.comparison_metrics) return;
    const headers = [
      "Symbol",
      "Company",
      "Sector",
      "Total Return %",
      "CAGR %",
      "Vol Ann %",
      "Sharpe",
      "Sortino",
      "Calmar",
      "Max DD %",
      "Beta",
      "Alpha Ann %",
      "Win Rate %",
      "VaR 95% Daily",
      "ROE %",
      "D/E",
    ];
    const rows = Object.values(result.comparison_metrics).map((m) => [
      m.symbol,
      `"${(m.company_name || m.symbol).replace(/"/g, '""')}"`,
      `"${(m.sector || "").replace(/"/g, '""')}"`,
      m.total_return_pct.toFixed(2),
      m.cagr_pct.toFixed(2),
      m.annualized_volatility_pct.toFixed(2),
      m.sharpe_ratio.toFixed(2),
      (m.sortino_ratio ?? 0).toFixed(2),
      (m.calmar_ratio ?? 0).toFixed(2),
      m.max_drawdown_pct.toFixed(2),
      m.beta_to_bench.toFixed(2),
      (m.alpha_annual_pct ?? 0).toFixed(2),
      (m.win_rate_pct ?? 0).toFixed(1),
      (m.var_95_daily_pct ?? 0).toFixed(2),
      m.roe_pct != null ? m.roe_pct.toFixed(2) : "",
      m.debt_to_equity != null ? m.debt_to_equity.toFixed(2) : "",
    ]);
    const csv = [headers.join(","), ...rows.map((r) => r.join(","))].join("\n");
    const blob = new Blob([csv], { type: "text/csv;charset=utf-8;" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `MIL_Cross_Sectional_${result.start_date}_${result.end_date}.csv`;
    a.click();
    URL.revokeObjectURL(url);
  };

  const handleAddSymbol = (sym: string) => {
    const cleaned = sym.trim().toUpperCase();
    if (!cleaned) return;
    if (symbols.includes(cleaned)) return;
    if (symbols.length >= 8) {
      alert("Maximum 8 symbols allowed in comparison.");
      return;
    }
    const updated = [...symbols, cleaned];
    setSymbols(updated);
    setNewSymbolInput("");
    executeComparison(updated, startDate, endDate);
  };

  const handleRemoveSymbol = (sym: string) => {
    if (symbols.length <= 1) {
      alert("At least 1 symbol required.");
      return;
    }
    const updated = symbols.filter((s) => s !== sym);
    setSymbols(updated);
    executeComparison(updated, startDate, endDate);
  };

  const handleSelectPreset = (preset: (typeof TIMEFRAME_PRESETS)[0]) => {
    setActivePreset(preset.label);
    setStartDate(preset.start);
    setEndDate(preset.end);
    executeComparison(symbols, preset.start, preset.end);
  };

  const handleCustomRun = () => {
    setActivePreset("Custom");
    executeComparison(symbols, startDate, endDate);
  };

  // Helper for correlation cell background color
  const getCorrelationColor = (val: number): string => {
    if (val >= 0.8) return "bg-emerald-500/20 text-emerald-300 font-bold border-emerald-500/30";
    if (val >= 0.5) return "bg-teal-500/15 text-teal-300 border-teal-500/20";
    if (val >= 0.2) return "bg-cyan-500/10 text-cyan-300 border-cyan-500/20";
    if (val >= 0) return "bg-slate-800/40 text-slate-300 border-slate-700/30";
    if (val >= -0.2) return "bg-amber-500/10 text-amber-300 border-amber-500/20";
    return "bg-rose-500/20 text-rose-300 font-bold border-rose-500/30";
  };

  return (
    <div className="flex flex-col space-y-6">
      {/* Control Banner */}
      <div className="p-6 rounded-2xl bg-[#080c14] border border-white/[0.08] shadow-[0_12px_40px_rgba(0,0,0,0.6)] flex flex-col space-y-4">
        {/* Top row: Symbol Chips + Input */}
        <div className="flex flex-wrap items-center justify-between gap-4">
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-xs uppercase font-mono tracking-wider text-slate-400 flex items-center gap-1.5 mr-1">
              <Layers className="w-3.5 h-3.5 text-cyan-400" />
              Active Assets:
            </span>
            {symbols.map((sym) => (
              <span
                key={sym}
                className="inline-flex items-center gap-2 px-3 py-1.5 rounded-xl bg-white/[0.04] border border-cyan-500/30 text-cyan-300 font-mono text-xs font-semibold shadow-[0_0_10px_rgba(6,182,212,0.15)]"
              >
                {sym}
                <button
                  onClick={() => handleRemoveSymbol(sym)}
                  className="hover:text-rose-400 text-slate-400 transition-colors p-0.5 rounded"
                  title={`Remove ${sym}`}
                >
                  <X className="w-3.5 h-3.5" />
                </button>
              </span>
            ))}

            {/* Quick add input with universe autocomplete */}
            <div className="relative flex items-center space-x-1.5">
              <input
                type="text"
                placeholder="+ ADD SYMBOL"
                value={newSymbolInput}
                onFocus={() => setShowSuggestions(true)}
                onBlur={() => setTimeout(() => setShowSuggestions(false), 180)}
                onChange={(e) => {
                  setNewSymbolInput(e.target.value.toUpperCase());
                  setShowSuggestions(true);
                }}
                onKeyDown={(e) => {
                  if (e.key === "Enter") {
                    const pick = autocompleteMatches[0]?.symbol || newSymbolInput;
                    handleAddSymbol(pick);
                    setShowSuggestions(false);
                  }
                }}
                className="w-36 px-3 py-1.5 text-xs font-mono bg-[#050810] border border-white/[0.1] rounded-xl text-slate-200 placeholder-slate-500 focus:outline-none focus:border-cyan-400 focus:shadow-[0_0_12px_rgba(6,182,212,0.2)]"
              />
              <button
                onClick={() => {
                  handleAddSymbol(newSymbolInput);
                  setShowSuggestions(false);
                }}
                disabled={!newSymbolInput.trim()}
                className="p-1.5 rounded-xl bg-white/[0.05] hover:bg-white/[0.1] text-slate-300 disabled:opacity-40 transition-colors border border-white/[0.08]"
                title="Add symbol"
              >
                <Plus className="w-3.5 h-3.5" />
              </button>
              {showSuggestions && autocompleteMatches.length > 0 && (
                <div className="absolute left-0 top-full mt-1.5 w-64 bg-[#0a0e17] border border-white/[0.12] rounded-xl shadow-2xl p-1.5 z-50 space-y-0.5">
                  {autocompleteMatches.map((m) => (
                    <button
                      key={m.symbol}
                      type="button"
                      onMouseDown={(e) => {
                        e.preventDefault();
                        handleAddSymbol(m.symbol);
                        setShowSuggestions(false);
                      }}
                      className="w-full text-left px-2.5 py-1.5 rounded-lg hover:bg-white/[0.06] flex items-center justify-between text-[11px] font-mono"
                    >
                      <span className="font-bold text-cyan-300">{m.symbol}</span>
                      <span className="text-slate-400 truncate max-w-[140px] text-[10px]">
                        {m.company_name}
                      </span>
                    </button>
                  ))}
                </div>
              )}
            </div>
          </div>

          {/* Sector Baskets + Popular suggestion chips */}
          <div className="flex items-center gap-2 flex-wrap">
            <span className="text-[11px] font-mono text-slate-400">Baskets:</span>
            {SECTOR_BASKETS.map((b) => (
              <button
                key={b.label}
                onClick={() => handleApplyBasketPreset(b.symbols)}
                className="px-2.5 py-1 text-[11px] font-mono rounded-lg bg-cyan-950/40 hover:bg-cyan-500/15 text-cyan-300 border border-cyan-500/25 hover:border-cyan-400/50 transition-all"
              >
                {b.label}
              </button>
            ))}
            <span className="text-[11px] font-mono text-slate-500 ml-1">|</span>
            {POPULAR_SUGGESTIONS.filter((s) => !symbols.includes(s))
              .slice(0, 4)
              .map((s) => (
                <button
                  key={s}
                  onClick={() => handleAddSymbol(s)}
                  className="px-2 py-1 text-[11px] font-mono rounded-lg bg-white/[0.03] hover:bg-cyan-500/10 text-slate-400 hover:text-cyan-300 border border-white/[0.06] hover:border-cyan-500/30 transition-all"
                >
                  +{s}
                </button>
              ))}
          </div>
        </div>

        {/* Bottom row: Timeframe presets & Date Pickers */}
        <div className="flex flex-wrap items-center justify-between gap-4 pt-4 border-t border-white/[0.06]">
          <div className="flex items-center gap-2.5">
            <span className="text-xs uppercase font-mono tracking-wider text-slate-400 flex items-center gap-1.5 mr-1">
              <Sliders className="w-3.5 h-3.5 text-cyan-400" />
              Horizon:
            </span>
            <div className="flex items-center gap-1.5 flex-wrap">
              {TIMEFRAME_PRESETS.map((p) => {
                const isActive = activePreset === p.label;
                return (
                  <button
                    key={p.label}
                    onClick={() => handleSelectPreset(p)}
                    className={`px-2.5 py-1 text-xs font-mono rounded-lg transition-all border ${
                      isActive
                        ? p.isRegime
                          ? "bg-amber-500/20 text-amber-300 font-semibold border-amber-500/40 shadow-[0_0_10px_rgba(245,158,11,0.2)]"
                          : "bg-cyan-500/20 text-cyan-300 font-semibold border-cyan-500/40 shadow-[0_0_10px_rgba(6,182,212,0.2)]"
                        : p.isRegime
                        ? "bg-amber-950/20 text-amber-400/80 hover:text-amber-300 border-amber-500/20 hover:border-amber-500/40"
                        : "bg-[#050810] text-slate-400 hover:text-slate-200 border-white/[0.08]"
                    }`}
                  >
                    {p.label}
                  </button>
                );
              })}
            </div>
          </div>

          <div className="flex items-center gap-3">
            <div className="flex items-center space-x-2 text-xs font-mono">
              <span className="text-slate-400">From:</span>
              <input
                type="date"
                value={startDate}
                onChange={(e) => setStartDate(e.target.value)}
                className="bg-[#050810] border border-white/[0.1] rounded-xl px-2.5 py-1.5 text-slate-200 focus:outline-none focus:border-cyan-400 tabular-nums"
              />
              <span className="text-slate-400">To:</span>
              <input
                type="date"
                value={endDate}
                onChange={(e) => setEndDate(e.target.value)}
                className="bg-[#050810] border border-white/[0.1] rounded-xl px-2.5 py-1.5 text-slate-200 focus:outline-none focus:border-cyan-400 tabular-nums"
              />
            </div>
            <button
              onClick={handleCustomRun}
              disabled={loading}
              className="px-4 py-2 rounded-xl bg-gradient-to-r from-cyan-500 to-blue-600 hover:from-cyan-400 hover:to-blue-500 text-slate-950 font-bold font-mono text-xs flex items-center gap-1.5 shadow-[0_0_15px_rgba(6,182,212,0.3)] transition-all disabled:opacity-50"
            >
              {loading ? (
                <>
                  <Loader2 className="w-3.5 h-3.5 animate-spin" />
                  Calculating...
                </>
              ) : (
                <>
                  <Play className="w-3.5 h-3.5 fill-current" />
                  Compare
                </>
              )}
            </button>
          </div>
        </div>
      </div>

      {/* Error Banner */}
      {error && (
        <div className="p-4 rounded-xl bg-rose-500/10 border border-rose-500/30 text-rose-300 text-xs font-mono flex items-center justify-between shadow-[0_4px_20px_rgba(244,63,94,0.15)]">
          <div className="flex items-center gap-2">
            <ShieldAlert className="w-4 h-4 text-rose-400 flex-shrink-0" />
            <span>{error}</span>
          </div>
          <button
            onClick={() => executeComparison(symbols, startDate, endDate)}
            className="px-3 py-1 rounded-lg bg-rose-500/20 hover:bg-rose-500/30 text-rose-200 text-xs font-mono"
          >
            Retry
          </button>
        </div>
      )}

      {/* Executive Cross-Sectional Insights Strip */}
      {result && result.comparison_metrics && (() => {
        const assetRows = result.symbols
          .map((s) => result.comparison_metrics[s])
          .filter((m): m is StockComparisonMetric => Boolean(m && (m.sessions_count ?? 1) >= 5));
        const returnLeader = assetRows.length
          ? [...assetRows].sort((a, b) => b.total_return_pct - a.total_return_pct)[0]
          : null;
        const sharpeLeader = assetRows.length
          ? [...assetRows].sort((a, b) => b.sharpe_ratio - a.sharpe_ratio)[0]
          : null;
        const div = result.diversification_summary;
        return (
          <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-3">
            <div className="p-3.5 rounded-2xl bg-[#080c14] border border-white/[0.08] flex flex-col justify-between">
              <div className="flex items-center justify-between text-[10px] font-mono text-slate-400 uppercase tracking-wider">
                <span>Return Leader</span>
                <Trophy className="w-3.5 h-3.5 text-emerald-400" />
              </div>
              <div className="mt-1.5 flex items-baseline justify-between">
                <span className="text-sm font-bold font-mono text-white">
                  {returnLeader?.symbol ?? "—"}
                </span>
                <span className="text-sm font-bold font-mono text-emerald-400 tabular-nums">
                  {returnLeader
                    ? `${returnLeader.total_return_pct >= 0 ? "+" : ""}${returnLeader.total_return_pct.toFixed(1)}%`
                    : "—"}
                </span>
              </div>
              <div className="text-[10px] font-mono text-slate-500 mt-0.5 tabular-nums">
                CAGR: {returnLeader ? `${returnLeader.cagr_pct.toFixed(1)}%` : "—"}
              </div>
            </div>

            <div className="p-3.5 rounded-2xl bg-[#080c14] border border-white/[0.08] flex flex-col justify-between">
              <div className="flex items-center justify-between text-[10px] font-mono text-slate-400 uppercase tracking-wider">
                <span>Risk-Adjusted Best</span>
                <Sparkles className="w-3.5 h-3.5 text-cyan-400" />
              </div>
              <div className="mt-1.5 flex items-baseline justify-between">
                <span className="text-sm font-bold font-mono text-white">
                  {sharpeLeader?.symbol ?? "—"}
                </span>
                <span className="text-sm font-bold font-mono text-cyan-400 tabular-nums">
                  {sharpeLeader ? `SR ${sharpeLeader.sharpe_ratio.toFixed(2)}` : "—"}
                </span>
              </div>
              <div className="text-[10px] font-mono text-slate-500 mt-0.5 tabular-nums">
                Sortino: {sharpeLeader?.sortino_ratio != null ? sharpeLeader.sortino_ratio.toFixed(2) : "—"}
              </div>
            </div>

            <div className="p-3.5 rounded-2xl bg-[#080c14] border border-white/[0.08] flex flex-col justify-between">
              <div className="flex items-center justify-between text-[10px] font-mono text-slate-400 uppercase tracking-wider">
                <span>Best Diversifier Pair</span>
                <GitCompare className="w-3.5 h-3.5 text-amber-400" />
              </div>
              <div className="mt-1.5 flex items-baseline justify-between">
                <span className="text-xs font-bold font-mono text-white">
                  {div?.best_diversifier_pair ? div.best_diversifier_pair.pair.join(" / ") : "—"}
                </span>
                <span className="text-sm font-bold font-mono text-amber-300 tabular-nums">
                  {div?.best_diversifier_pair ? `ρ ${div.best_diversifier_pair.correlation.toFixed(2)}` : "—"}
                </span>
              </div>
              <div className="text-[10px] font-mono text-slate-500 mt-0.5 tabular-nums">
                Avg Pairwise ρ: {div?.avg_pairwise_correlation != null ? div.avg_pairwise_correlation.toFixed(2) : "—"}
              </div>
            </div>

            <div className="p-3.5 rounded-2xl bg-[#080c14] border border-white/[0.08] flex flex-col justify-between">
              <div className="flex items-center justify-between text-[10px] font-mono text-slate-400 uppercase tracking-wider">
                <span>EW Basket Diversification</span>
                <Activity className="w-3.5 h-3.5 text-purple-400" />
              </div>
              <div className="mt-1.5 flex items-baseline justify-between">
                <span className="text-sm font-bold font-mono text-white tabular-nums">
                  {div ? `${div.diversification_ratio.toFixed(2)}x` : "—"}
                </span>
                <span className="text-xs font-semibold font-mono text-emerald-400 tabular-nums">
                  {div ? `MDD ${div.basket_mdd_pct.toFixed(1)}%` : "—"}
                </span>
              </div>
              <div className="text-[10px] font-mono text-slate-500 mt-0.5 tabular-nums">
                vs Avg Asset MDD: {div ? `${div.avg_asset_mdd_pct.toFixed(1)}%` : "—"}
              </div>
            </div>
          </div>
        );
      })()}

      {/* Main Multi-Line Normalized / Drawdown Chart */}
      {result && result.normalized_series && result.normalized_series.length > 0 && (
        <div className="space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-3 px-1">
            <div className="flex items-center gap-2.5">
              {chartMode === "drawdown" ? (
                <TrendingDown className="w-4 h-4 text-rose-400" />
              ) : (
                <BarChart2 className="w-4 h-4 text-cyan-400" />
              )}
              <h3 className="text-sm font-semibold font-mono text-white">
                {chartMode === "drawdown" ? "Underwater Drawdown (%)" : "Base-100 Total-Return Continuum"}
              </h3>
              <span className="text-[11px] font-mono text-slate-400 tabular-nums">
                ({result.start_date} → {result.end_date} | {result.normalized_series.length} sessions)
              </span>
            </div>
            <div className="flex items-center gap-2 text-[11px] font-mono">
              {result.symbols.length >= 2 && (
                <button
                  onClick={() => setShowBasket((v) => !v)}
                  className={`px-2.5 py-1 rounded-lg border transition-colors ${
                    showBasket
                      ? "bg-white/[0.08] border-white/[0.2] text-white"
                      : "bg-slate-900 border-white/[0.06] text-slate-400"
                  }`}
                >
                  {showBasket ? "✓ EW Basket" : "+ EW Basket"}
                </button>
              )}
              <div className="flex items-center bg-[#050810] border border-white/[0.08] rounded-lg p-0.5">
                <button
                  onClick={() => setChartMode("normalized")}
                  className={`px-2.5 py-1 rounded-md transition-colors ${
                    chartMode === "normalized" ? "bg-cyan-500/20 text-cyan-300 font-semibold" : "text-slate-400 hover:text-slate-200"
                  }`}
                >
                  Base 100
                </button>
                <button
                  onClick={() => setChartMode("drawdown")}
                  className={`px-2.5 py-1 rounded-md transition-colors ${
                    chartMode === "drawdown" ? "bg-rose-500/20 text-rose-300 font-semibold" : "text-slate-400 hover:text-slate-200"
                  }`}
                >
                  Drawdown %
                </button>
              </div>
            </div>
          </div>

          <div className="rounded-2xl border border-white/[0.08] bg-[#080c14] p-5 shadow-[0_12px_40px_rgba(0,0,0,0.6)]">
            <BacktestCompareChart
              normalizedSeries={
                chartMode === "drawdown" && result.drawdown_series?.length
                  ? result.drawdown_series
                  : result.normalized_series
              }
              symbols={result.symbols}
              benchmarkSymbol={result.benchmark_symbol}
              mode={chartMode}
              showBasket={showBasket}
            />
          </div>
        </div>
      )}

      {/* Comparative Performance Table & Metric Cards */}
      {result && result.comparison_metrics && (
        <div className="space-y-4">
          <div className="flex items-center justify-between px-1">
            <div className="flex items-center gap-2.5">
              <Sparkles className="w-4 h-4 text-amber-400" />
              <h3 className="text-sm font-semibold font-mono text-white">
                Cross-Sectional Risk &amp; Return Matrix
              </h3>
            </div>
            <button
              onClick={handleExportCsv}
              className="flex items-center gap-1.5 px-2.5 py-1 rounded-lg bg-slate-900 hover:bg-slate-800 border border-white/[0.08] text-slate-300 text-[11px] font-mono transition-colors"
            >
              <Download className="w-3.5 h-3.5 text-cyan-400" />
              <span>Export CSV</span>
            </button>
          </div>

          <div className="overflow-x-auto rounded-2xl border border-white/[0.08] bg-[#080c14] shadow-[0_12px_40px_rgba(0,0,0,0.6)]">
            <table className="w-full text-left text-xs font-mono border-collapse">
              <thead>
                <tr className="border-b border-white/[0.08] bg-[#050810]/80 text-slate-400 text-[11px] uppercase tracking-wider">
                  <th className="py-3.5 px-4 font-semibold">Asset / Sector</th>
                  {(
                    [
                      { key: "total_return_pct", label: "Total Ret" },
                      { key: "cagr_pct", label: "CAGR" },
                      { key: "annualized_volatility_pct", label: "Vol (Ann)" },
                      { key: "sharpe_ratio", label: "Sharpe" },
                      { key: "sortino_ratio", label: "Sortino" },
                      { key: "calmar_ratio", label: "Calmar" },
                      { key: "max_drawdown_pct", label: "Max DD" },
                      { key: "beta_to_bench", label: "Beta" },
                      { key: "alpha_annual_pct", label: "Alpha" },
                      { key: "roe_pct", label: "ROE %" },
                    ] as Array<{ key: CompareSortKey; label: string }>
                  ).map((col) => (
                    <th key={col.key} className="py-3.5 px-3 text-right font-semibold">
                      <button
                        type="button"
                        onClick={() => {
                          if (sortBy === col.key) setSortAsc((a) => !a);
                          else {
                            setSortBy(col.key);
                            setSortAsc(false);
                          }
                        }}
                        className="inline-flex items-center gap-1 hover:text-cyan-300 transition-colors"
                      >
                        <span>{col.label}</span>
                        <ArrowUpDown className={`w-2.5 h-2.5 ${sortBy === col.key ? "text-cyan-400" : "opacity-40"}`} />
                      </button>
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody className="divide-y divide-white/[0.04]">
                {[...Object.values(result.comparison_metrics)]
                  .sort((a, b) => {
                    if (a.is_benchmark && !b.is_benchmark) return -1;
                    if (!a.is_benchmark && b.is_benchmark) return 1;
                    if (a.is_basket && !b.is_basket) return -1;
                    if (!a.is_basket && b.is_basket) return 1;
                    const va = a[sortBy] ?? -999999;
                    const vb = b[sortBy] ?? -999999;
                    return sortAsc ? Number(va) - Number(vb) : Number(vb) - Number(va);
                  })
                  .map((m: StockComparisonMetric) => {
                    const isBench = Boolean(m.is_benchmark || m.symbol === "NIFTY 50");
                    const isBasket = Boolean(m.is_basket || m.symbol === "EW BASKET");
                    return (
                      <tr
                        key={m.key || m.symbol}
                        className={`hover:bg-white/[0.03] transition-colors ${
                          isBench ? "bg-white/[0.02] font-semibold text-slate-300" : isBasket ? "bg-cyan-950/20 font-semibold" : ""
                        }`}
                      >
                        <td className="py-3.5 px-4 flex items-center gap-2">
                          <span
                            className={`w-2 h-2 rounded-full shrink-0 ${
                              isBench
                                ? "bg-slate-400"
                                : isBasket
                                ? "bg-white"
                                : "bg-cyan-400 shadow-[0_0_8px_rgba(6,182,212,0.8)]"
                            }`}
                          />
                          <div className="flex flex-col">
                            <div className="flex items-center gap-1.5">
                              {isBench || isBasket ? (
                                <span className={isBench ? "text-slate-300" : "text-white font-bold"}>
                                  {m.symbol}
                                </span>
                              ) : (
                                <Link
                                  href={`/stocks/${encodeURIComponent(m.symbol)}`}
                                  className="text-white font-bold hover:text-cyan-300 transition-colors"
                                >
                                  {m.symbol}
                                </Link>
                              )}
                              {isBench && (
                                <span className="text-[9px] px-1.5 py-0.5 rounded bg-white/[0.05] border border-white/[0.1] text-slate-400">
                                  BENCHMARK
                                </span>
                              )}
                              {isBasket && (
                                <span className="text-[9px] px-1.5 py-0.5 rounded bg-cyan-500/15 border border-cyan-500/30 text-cyan-300">
                                  EQUAL-WT
                                </span>
                              )}
                            </div>
                            {m.sector && (
                              <span className="text-[10px] text-slate-500 truncate max-w-[140px]">
                                {m.sector}
                              </span>
                            )}
                          </div>
                        </td>
                        <td
                          className={`py-3.5 px-3 text-right font-semibold tabular-nums ${
                            m.total_return_pct >= 0 ? "text-emerald-400" : "text-rose-400"
                          }`}
                        >
                          {m.total_return_pct >= 0 ? "+" : ""}
                          {m.total_return_pct.toFixed(2)}%
                        </td>
                        <td
                          className={`py-3.5 px-3 text-right font-semibold tabular-nums ${
                            m.cagr_pct >= 0 ? "text-emerald-400" : "text-rose-400"
                          }`}
                        >
                          {m.cagr_pct >= 0 ? "+" : ""}
                          {m.cagr_pct.toFixed(2)}%
                        </td>
                        <td className="py-3.5 px-3 text-right text-slate-300 tabular-nums">
                          {m.annualized_volatility_pct.toFixed(2)}%
                        </td>
                        <td
                          className={`py-3.5 px-3 text-right font-semibold tabular-nums ${
                            m.sharpe_ratio >= 1.0
                              ? "text-emerald-400"
                              : m.sharpe_ratio >= 0.5
                              ? "text-cyan-400"
                              : m.sharpe_ratio >= 0
                              ? "text-slate-300"
                              : "text-rose-400"
                          }`}
                        >
                          {m.sharpe_ratio.toFixed(2)}
                        </td>
                        <td className="py-3.5 px-3 text-right text-slate-300 tabular-nums">
                          {m.sortino_ratio != null ? m.sortino_ratio.toFixed(2) : "—"}
                        </td>
                        <td className="py-3.5 px-3 text-right text-slate-300 tabular-nums">
                          {m.calmar_ratio != null ? m.calmar_ratio.toFixed(2) : "—"}
                        </td>
                        <td className="py-3.5 px-3 text-right text-rose-400 font-semibold tabular-nums">
                          -{m.max_drawdown_pct.toFixed(2)}%
                        </td>
                        <td className="py-3.5 px-3 text-right text-slate-300 font-mono tabular-nums">
                          {m.beta_to_bench.toFixed(2)}
                        </td>
                        <td
                          className={`py-3.5 px-3 text-right font-semibold tabular-nums ${
                            (m.alpha_annual_pct ?? 0) >= 0 ? "text-emerald-400" : "text-rose-400"
                          }`}
                        >
                          {m.alpha_annual_pct != null
                            ? `${m.alpha_annual_pct >= 0 ? "+" : ""}${m.alpha_annual_pct.toFixed(2)}%`
                            : "—"}
                        </td>
                        <td className="py-3.5 px-3 text-right text-slate-300 tabular-nums">
                          {m.roe_pct != null ? `${m.roe_pct.toFixed(1)}%` : "—"}
                        </td>
                      </tr>
                    );
                  })}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {/* Pairwise Pearson Correlation Matrix & Radar Factor Attributes */}
      {result && (
        <div className="grid grid-cols-1 lg:grid-cols-2 gap-6">
          {/* 1. Correlation Matrix Heatmap */}
          {result.correlation_matrix && (
            <div className="p-6 rounded-2xl bg-[#080c14] border border-white/[0.08] shadow-[0_12px_40px_rgba(0,0,0,0.6)] flex flex-col space-y-4">
              <div className="flex items-center justify-between pb-3 border-b border-white/[0.08]">
                <div className="flex items-center gap-2.5">
                  <Activity className="w-4 h-4 text-cyan-400" />
                  <h4 className="text-sm font-semibold font-mono text-white">
                    Pairwise Correlation Matrix
                  </h4>
                </div>
                <span className="text-[10px] font-mono text-slate-400">Daily Log-Returns</span>
              </div>

              <div className="overflow-x-auto">
                <table className="w-full text-center text-xs font-mono border-collapse">
                  <thead>
                    <tr className="border-b border-white/[0.06] text-slate-400">
                      <th className="p-2.5 text-left font-semibold">Asset</th>
                      {Object.keys(result.correlation_matrix).map((col) => (
                        <th key={col} className="p-2.5 font-semibold">
                          {col}
                        </th>
                      ))}
                    </tr>
                  </thead>
                  <tbody className="divide-y divide-white/[0.04]">
                    {Object.entries(result.correlation_matrix).map(([rowKey, rowVals]) => (
                      <tr key={rowKey}>
                        <td className="p-2.5 text-left font-bold text-white bg-white/[0.02]">
                          {rowKey}
                        </td>
                        {Object.keys(result.correlation_matrix).map((colKey) => {
                          const val = rowVals[colKey] ?? 0;
                          return (
                            <td key={colKey} className="p-1">
                              <div
                                className={`py-1.5 px-2 rounded-lg border text-xs font-mono transition-all tabular-nums ${getCorrelationColor(
                                  val
                                )}`}
                              >
                                {val.toFixed(2)}
                              </div>
                            </td>
                          );
                        })}
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}

          {/* 2. Factor Radar Breakdown */}
          {result.radar_scores && (
            <div className="p-6 rounded-2xl bg-[#080c14] border border-white/[0.08] shadow-[0_12px_40px_rgba(0,0,0,0.6)] flex flex-col space-y-4">
              <div className="flex items-center justify-between pb-3 border-b border-white/[0.08]">
                <div className="flex items-center gap-2.5">
                  <Percent className="w-4 h-4 text-emerald-400" />
                  <h4 className="text-sm font-semibold font-mono text-white">
                    Quant Factor Quintile Profiles
                  </h4>
                </div>
                <span className="text-[10px] font-mono text-slate-400">Normalized [0–100]</span>
              </div>

              <div className="space-y-4 pt-1">
                {result.symbols.map((sym) => {
                  const scores = result.radar_scores[sym] || {
                    quality: null,
                    momentum: null,
                    trend: null,
                    volatility: null,
                  };
                  return (
                    <div
                      key={sym}
                      className="p-3.5 rounded-xl bg-[#050810]/70 border border-white/[0.06] flex flex-col space-y-2.5"
                    >
                      <div className="flex items-center justify-between text-xs font-mono">
                        <Link
                          href={`/stocks/${encodeURIComponent(sym)}`}
                          className="font-bold text-white hover:text-cyan-300 transition-colors"
                        >
                          {sym}
                        </Link>
                        <div className="flex items-center space-x-3 text-[11px] text-slate-400 tabular-nums">
                          <span>
                            Q: <span className="text-cyan-400 font-semibold">{scores.quality != null ? scores.quality.toFixed(0) : "—"}</span>
                          </span>
                          <span>
                            M: <span className="text-emerald-400 font-semibold">{scores.momentum != null ? scores.momentum.toFixed(0) : "—"}</span>
                          </span>
                          <span>
                            T: <span className="text-amber-400 font-semibold">{scores.trend != null ? scores.trend.toFixed(0) : "—"}</span>
                          </span>
                          <span>
                            V: <span className="text-purple-400 font-semibold">{scores.volatility != null ? scores.volatility.toFixed(0) : "—"}</span>
                          </span>
                        </div>
                      </div>

                      {/* Mini stacked/segmented bar */}
                      <div className="grid grid-cols-4 gap-2 text-[10px] font-mono">
                        <div className="flex flex-col">
                          <span className="text-slate-400 text-[9px] mb-1">Quality</span>
                          <div className="w-full bg-slate-900 rounded-full h-1.5 overflow-hidden border border-white/[0.04]">
                            <div
                              className="bg-cyan-400 h-full rounded-full shadow-[0_0_8px_rgba(6,182,212,0.6)]"
                              style={{ width: `${scores.quality != null ? Math.min(100, Math.max(0, scores.quality)) : 0}%` }}
                            />
                          </div>
                        </div>
                        <div className="flex flex-col">
                          <span className="text-slate-400 text-[9px] mb-1">Momentum</span>
                          <div className="w-full bg-slate-900 rounded-full h-1.5 overflow-hidden border border-white/[0.04]">
                            <div
                              className="bg-emerald-400 h-full rounded-full shadow-[0_0_8px_rgba(16,185,129,0.6)]"
                              style={{ width: `${scores.momentum != null ? Math.min(100, Math.max(0, scores.momentum)) : 0}%` }}
                            />
                          </div>
                        </div>
                        <div className="flex flex-col">
                          <span className="text-slate-400 text-[9px] mb-1">Trend</span>
                          <div className="w-full bg-slate-900 rounded-full h-1.5 overflow-hidden border border-white/[0.04]">
                            <div
                              className="bg-amber-400 h-full rounded-full shadow-[0_0_8px_rgba(245,158,11,0.6)]"
                              style={{ width: `${scores.trend != null ? Math.min(100, Math.max(0, scores.trend)) : 0}%` }}
                            />
                          </div>
                        </div>
                        <div className="flex flex-col">
                          <span className="text-slate-400 text-[9px] mb-1">Low-Vol</span>
                          <div className="w-full bg-slate-900 rounded-full h-1.5 overflow-hidden border border-white/[0.04]">
                            <div
                              className="bg-purple-400 h-full rounded-full shadow-[0_0_8px_rgba(168,85,247,0.6)]"
                              style={{ width: `${scores.volatility != null ? Math.min(100, Math.max(0, scores.volatility)) : 0}%` }}
                            />
                          </div>
                        </div>
                      </div>
                    </div>
                  );
                })}
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
