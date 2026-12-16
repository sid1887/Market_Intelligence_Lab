"use client";

import React, { useEffect, useState, useMemo } from "react";
import Link from "next/link";
import { motion } from "framer-motion";
import {
  X,
  ExternalLink,
  ShieldCheck,
  TrendingUp,
  TrendingDown,
  AlertTriangle,
  Loader2,
  Sparkles
} from "lucide-react";
import { RadialConvictionGauge } from "./RadialConvictionGauge";
import { useFocusTrap } from "@/hooks/useFocusTrap";

import {
  apiFetch,
  fetchStockHistory,
  fetchStockIngestionStatus,
  HistoryIngestionPending,
} from "@/lib/api";

interface Candle {
  time: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
  provenance_class?: string;
  is_synthetic?: boolean;
}

interface DiagnosticItem {
  id: string;
  name: string;
  status: "PASS" | "CAUTION" | "FAIL";
  detail: string;
}

interface MemoData {
  symbol: string;
  company_name: string;
  verdict: string;
  institutional_conviction_score: number;
  health_checklist: DiagnosticItem[];
  bull_case: string[];
  bear_case: string[];
  key_metrics?: {
    current_price?: number;
    ttm_pe?: number | null;
    roe_pct?: number | null;
    debt_to_equity?: number | null;
    opm_pct?: number | null;
  };
}

interface QuickInspectDrawerProps {
  symbol: string | null;
  onClose: () => void;
}

export default function QuickInspectDrawer({ symbol, onClose }: QuickInspectDrawerProps) {
  const [memo, setMemo] = useState<MemoData | null>(null);
  const [candles, setCandles] = useState<Candle[]>([]);
  const [historyIngesting, setHistoryIngesting] = useState<HistoryIngestionPending | null>(null);
  const [historyError, setHistoryError] = useState<string | null>(null);
  const [retryNonce, setRetryNonce] = useState<number>(0);
  const [loading, setLoading] = useState<boolean>(true);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    if (!symbol) return;

    let isMounted = true;
    const controller = new AbortController();
    let pollTimer: ReturnType<typeof setTimeout> | null = null;
    const pollStartedAt = Date.now();
    const MAX_POLL_ELAPSED_MS = 60_000;
    const INITIAL_POLL_DELAY_MS = 1_000;
    const MAX_POLL_DELAY_MS = 4_000;

    setLoading(true);
    setError(null);
    setMemo(null);
    setCandles([]);
    setHistoryIngesting(null);
    setHistoryError(null);

    const scheduleStatusPoll = (sym: string, delayMs: number, hasMemo: boolean) => {
      const elapsedMs = Date.now() - pollStartedAt;
      if (!isMounted || controller.signal.aborted || elapsedMs >= MAX_POLL_ELAPSED_MS) {
        if (isMounted && elapsedMs >= MAX_POLL_ELAPSED_MS) {
          setHistoryIngesting(null);
          setHistoryError("Ingestion is taking longer than expected (60s limit reached). Please retry.");
        }
        return;
      }

      pollTimer = setTimeout(async () => {
        if (!isMounted || controller.signal.aborted) return;
        try {
          const st = await fetchStockIngestionStatus(sym, controller.signal);
          if (!isMounted || controller.signal.aborted) return;

          if (st.status === "NO_VERIFIED_HISTORY" || (st.status === "READY" && st.verified_history_ready === false)) {
            setHistoryIngesting(null);
            setHistoryError(st.detail || "Verified history unavailable for this symbol.");
            return;
          }

          if (st.status === "READY") {
            const refreshed = await fetchStockHistory<Candle>(sym, 30, {
              forceRefresh: true,
              signal: controller.signal,
            });
            if (!isMounted || controller.signal.aborted) return;

            if (refreshed.kind === "candles") {
              setCandles(refreshed.candles.filter((c) => !c.is_synthetic));
              setHistoryIngesting(null);
              if (!hasMemo) {
                try {
                  const memoFresh = await apiFetch<MemoData>(`/stocks/${sym}/memo`, {
                    forceRefresh: true,
                    signal: controller.signal,
                  });
                  if (isMounted && memoFresh) setMemo(memoFresh);
                } catch {
                  // Non-fatal if memo is still unavailable
                }
              }
              return;
            }
            // Ingestion finished, but /history still returned 202 (no verified candles available)
            setHistoryIngesting(null);
            setHistoryError("Verified history unavailable: ingestion completed without eligible exchange candles.");
            return;
          }

          if (st.status === "FAILED") {
            setHistoryIngesting(null);
            setHistoryError(st.detail || "Price history ingestion failed.");
            return;
          }

          if (st.status === "NOT_FOUND") {
            setHistoryIngesting(null);
            setHistoryError(st.detail || "Symbol not found on NSE cash segment.");
            return;
          }

          setHistoryIngesting((prev) => ({
            status: "INGESTING",
            symbol: sym,
            message: st.detail || prev?.message || "Ingesting exchange price history...",
            progress_pct: st.progress_pct ?? prev?.progress_pct,
            step: st.step ?? prev?.step,
          }));

          const nextDelay = Math.min(MAX_POLL_DELAY_MS, Math.round(delayMs * 1.5));
          scheduleStatusPoll(sym, nextDelay, hasMemo);
        } catch (pollErr: unknown) {
          if (pollErr instanceof Error && pollErr.name === "AbortError") return;
          if (!isMounted) return;
          setHistoryIngesting(null);
          setHistoryError(pollErr instanceof Error ? pollErr.message : "Failed to poll ingestion status");
        }
      }, delayMs);
    };

    const fetchData = async () => {
      try {
        // Fetch Memo and 30-day History in parallel with resilient partial failure tolerance (H10)
        const [memoResult, histResult] = await Promise.allSettled([
          apiFetch<MemoData>(`/stocks/${symbol}/memo`, { signal: controller.signal }),
          fetchStockHistory<Candle>(symbol, 30, { signal: controller.signal }),
        ]);

        if (!isMounted || controller.signal.aborted) return;

        let hasData = false;
        let hasMemo = false;
        if (memoResult.status === "fulfilled" && memoResult.value) {
          setMemo(memoResult.value);
          hasData = true;
          hasMemo = true;
        }

        if (histResult.status === "fulfilled" && histResult.value) {
          if (histResult.value.kind === "candles") {
            setCandles(histResult.value.candles.filter((c) => !c.is_synthetic));
            setHistoryIngesting(null);
            hasData = true;
          } else if (histResult.value.kind === "ingesting") {
            setCandles([]);
            setHistoryIngesting(histResult.value.info);
            hasData = true;
            scheduleStatusPoll(symbol, INITIAL_POLL_DELAY_MS, hasMemo);
          }
        }

        if (!hasData) {
          const memoErr = memoResult.status === "rejected" ? memoResult.reason : null;
          const histErr = histResult.status === "rejected" ? histResult.reason : null;
          setError(
            (memoErr instanceof Error ? memoErr.message : null) ||
            (histErr instanceof Error ? histErr.message : null) ||
            "Failed to load stock telemetry"
          );
        }
      } catch (err: unknown) {
        if (err instanceof Error && err.name === "AbortError") return;
        if (isMounted) {
          setError(err instanceof Error ? err.message : "Failed to load stock data");
        }
      } finally {
        if (isMounted) {
          setLoading(false);
        }
      }
    };

    fetchData();

    // Close on Escape key
    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key === "Escape") onClose();
    };
    window.addEventListener("keydown", handleKeyDown);
    return () => {
      isMounted = false;
      controller.abort();
      if (pollTimer) clearTimeout(pollTimer);
      window.removeEventListener("keydown", handleKeyDown);
    };
  }, [symbol, onClose, retryNonce]);

  // SVG Mini Candlestick geometry
  const chartGeometry = useMemo(() => {
    if (candles.length === 0) return null;
    const width = 420;
    const height = 140;
    const padding = { top: 12, bottom: 18, left: 10, right: 48 };

    const minPrice = Math.min(...candles.map(c => c.low));
    const maxPrice = Math.max(...candles.map(c => c.high));
    const priceRange = maxPrice - minPrice || 1;

    const chartW = width - padding.left - padding.right;
    const chartH = height - padding.top - padding.bottom;

    const candleWidth = Math.max(3, Math.min(8, (chartW / candles.length) * 0.65));

    const points = candles.map((c, i) => {
      const x = padding.left + (i / (candles.length - 1 || 1)) * chartW;
      const yOpen = padding.top + (1 - (c.open - minPrice) / priceRange) * chartH;
      const yClose = padding.top + (1 - (c.close - minPrice) / priceRange) * chartH;
      const yHigh = padding.top + (1 - (c.high - minPrice) / priceRange) * chartH;
      const yLow = padding.top + (1 - (c.low - minPrice) / priceRange) * chartH;
      const isUp = c.close >= c.open;

      return {
        x,
        yHigh,
        yLow,
        yTop: Math.min(yOpen, yClose),
        bodyHeight: Math.max(1.5, Math.abs(yClose - yOpen)),
        isUp,
        close: c.close
      };
    });

    return {
      width,
      height,
      padding,
      points,
      minPrice,
      maxPrice,
      candleWidth
    };
  }, [candles]);

  const drawerRef = useFocusTrap<HTMLElement>(!!symbol, onClose);

  if (!symbol) return null;

  return (
    <>
      {/* Backdrop */}
      <motion.div
        initial={{ opacity: 0 }}
        animate={{ opacity: 1 }}
        exit={{ opacity: 0 }}
        onClick={onClose}
        className="fixed inset-0 bg-black/70 z-40 transition-opacity"
      />

      {/* Slide-over Drawer */}
      <motion.aside
        ref={drawerRef}
        role="dialog"
        aria-modal="true"
        aria-label={`Quick Inspect: ${symbol}`}
        tabIndex={-1}
        initial={{ x: "100%" }}
        animate={{ x: 0 }}
        exit={{ x: "100%" }}
        drag="x"
        dragConstraints={{ left: 0, right: 0 }}
        dragElastic={{ left: 0, right: 0.5 }}
        onDragEnd={(_, info) => {
          if (info.offset.x > 100 || info.velocity.x > 300) {
            onClose();
          }
        }}
        transition={{ type: "spring", stiffness: 300, damping: 30 }}
        className="fixed top-0 right-0 h-full w-[480px] max-w-full bg-[#06090f] border-l border-white/[0.1] z-50 shadow-[-20px_0_60px_rgba(0,0,0,0.85)] flex flex-col font-sans overflow-hidden"
      >
        {/* Drawer Header */}
        <div className="flex items-center justify-between p-5 border-b border-white/[0.08] bg-[#080c14]/90">
          <div className="flex items-center space-x-3">
            <span className="w-2.5 h-2.5 rounded-full bg-cyan-400 shadow-[0_0_8px_rgba(6,182,212,0.8)] animate-pulse" />
            <div>
              <div className="flex items-center space-x-2">
                <h2 className="text-lg font-black text-white font-mono tracking-tight">{symbol}</h2>
                <span className="text-[10px] px-2 py-0.5 rounded-full font-mono font-semibold bg-white/[0.05] border border-white/[0.08] text-slate-300">
                  Quick Inspect
                </span>
              </div>
              <p className="text-xs text-slate-400 font-mono truncate max-w-[260px] mt-0.5">
                {memo?.company_name || "Deterministic Research Snapshot"}
              </p>
            </div>
          </div>

          <button
            onClick={onClose}
            className="p-1.5 rounded-lg text-slate-400 hover:text-white hover:bg-white/[0.06] transition-colors"
            title="Close Drawer (Esc)"
          >
            <X className="w-5 h-5" />
          </button>
        </div>

        {/* Drawer Content Scrollable Area */}
        <div className="flex-1 overflow-y-auto p-5 space-y-5">
          {loading ? (
            <div className="h-96 flex flex-col items-center justify-center space-y-3 text-slate-400">
              <Loader2 className="w-8 h-8 animate-spin text-cyan-400" />
              <span className="text-xs font-mono">Synthesizing live factor memo...</span>
            </div>
          ) : error ? (
            <div className="p-4 bg-rose-950/40 border border-rose-500/40 rounded-xl text-rose-300 text-xs font-mono shadow-[0_4px_20px_rgba(244,63,94,0.15)]">
              <AlertTriangle className="w-4 h-4 mb-1 text-rose-400" />
              <span>{error}</span>
            </div>
          ) : (memo || historyIngesting || historyError || candles.length > 0) ? (
            <>
              {/* Verdict Card & Radial Gauge */}
              {memo && (
              <div className="bg-[#080c14]/80 border border-white/[0.08] rounded-2xl p-5 flex items-center justify-between shadow-[0_8px_32px_rgba(0,0,0,0.5)]">
                <div className="space-y-1.5">
                  <div className="flex items-center space-x-1.5 text-xs font-mono text-cyan-400 font-semibold">
                    <Sparkles className="w-3.5 h-3.5" />
                    <span>Deterministic Verdict</span>
                  </div>
                  <div className="text-base font-black font-mono text-white tracking-tight">
                    {memo.verdict.replace(/_/g, " ")}
                  </div>
                  <div className="text-[11px] font-mono text-slate-400 tabular-nums">
                    Price: <strong className="text-white">₹{memo.key_metrics?.current_price?.toFixed(2) ?? "—"}</strong>
                    {memo.key_metrics?.roe_pct && (
                      <span className="ml-2">ROE: <strong className="text-emerald-400">{memo.key_metrics.roe_pct.toFixed(1)}%</strong></span>
                    )}
                  </div>
                </div>

                <div className="shrink-0">
                  <RadialConvictionGauge score={memo.institutional_conviction_score || 0} />
                </div>
              </div>
              )}

              {/* Mini Candlestick Chart (30 Days) */}
              <div className="bg-[#080c14]/80 border border-white/[0.08] rounded-2xl p-4 space-y-2.5 shadow-[0_8px_32px_rgba(0,0,0,0.5)]">
                <div className="flex items-center justify-between text-xs font-mono text-slate-400">
                  <span className="font-semibold text-slate-200">30-Session Price Action</span>
                  <span className="tabular-nums">
                    High: ₹{chartGeometry ? chartGeometry.maxPrice.toFixed(2) : "—"} | Low: ₹{chartGeometry ? chartGeometry.minPrice.toFixed(2) : "—"}
                  </span>
                </div>

                {historyIngesting ? (
                  <div className="h-28 flex flex-col items-center justify-center space-y-1.5 text-xs text-cyan-300 font-mono text-center px-3">
                    <Loader2 className="w-5 h-5 animate-spin text-cyan-400" />
                    <span>{historyIngesting.message || "Ingesting exchange price history..."}</span>
                    {(historyIngesting.progress_pct !== undefined || historyIngesting.step) && (
                      <span className="text-[10px] text-slate-400 tabular-nums">
                        {historyIngesting.step ?? "INGESTING"} · {historyIngesting.progress_pct ?? 0}%
                      </span>
                    )}
                  </div>
                ) : historyError ? (
                  <div className="h-28 flex flex-col items-center justify-center space-y-2 text-xs text-rose-300 font-mono text-center px-3">
                    <span>{historyError}</span>
                    <button
                      type="button"
                      onClick={() => setRetryNonce((n) => n + 1)}
                      className="px-2.5 py-1 rounded border border-rose-500/40 bg-rose-500/10 hover:bg-rose-500/20 text-[11px] text-rose-200 transition-colors"
                    >
                      Retry History
                    </button>
                  </div>
                ) : chartGeometry ? (
                  <div className="w-full overflow-hidden flex justify-center pt-1">
                    <svg
                      width={chartGeometry.width}
                      height={chartGeometry.height}
                      className="overflow-visible"
                    >
                      {/* Grid lines */}
                      <line x1={0} y1={chartGeometry.padding.top} x2={chartGeometry.width - chartGeometry.padding.right} y2={chartGeometry.padding.top} stroke="rgba(255,255,255,0.05)" strokeDasharray="3 3" />
                      <line x1={0} y1={chartGeometry.height - chartGeometry.padding.bottom} x2={chartGeometry.width - chartGeometry.padding.right} y2={chartGeometry.height - chartGeometry.padding.bottom} stroke="rgba(255,255,255,0.05)" strokeDasharray="3 3" />

                      {/* Candlesticks */}
                      {chartGeometry.points.map((pt, i) => (
                        <g key={i}>
                          {/* Wick */}
                          <line
                            x1={pt.x}
                            y1={pt.yHigh}
                            x2={pt.x}
                            y2={pt.yLow}
                            stroke={pt.isUp ? "#10b981" : "#f43f5e"}
                            strokeWidth="1"
                          />
                          {/* Body */}
                          <rect
                            x={pt.x - chartGeometry.candleWidth / 2}
                            y={pt.yTop}
                            width={chartGeometry.candleWidth}
                            height={pt.bodyHeight}
                            fill={pt.isUp ? "#10b981" : "#f43f5e"}
                            rx="1"
                          />
                        </g>
                      ))}

                      {/* Latest price indicator */}
                      {chartGeometry.points.length > 0 && (
                        <text
                          x={chartGeometry.width - chartGeometry.padding.right + 4}
                          y={chartGeometry.points[chartGeometry.points.length - 1].yTop + 4}
                          fill="#06b6d4"
                          fontSize="10"
                          fontFamily="monospace"
                          fontWeight="bold"
                        >
                          ₹{chartGeometry.points[chartGeometry.points.length - 1].close.toFixed(0)}
                        </text>
                      )}
                    </svg>
                  </div>
                ) : (
                  <div className="h-28 flex items-center justify-center text-xs text-slate-500 font-mono">
                    No recent candlestick bars available.
                  </div>
                )}
              </div>

              {memo && (
                <>
              {/* 4-point Red Flag Health Checklist */}
              <div className="space-y-2.5">
                <div className="flex items-center justify-between text-xs font-mono">
                  <span className="font-bold text-slate-200 flex items-center space-x-2">
                    <ShieldCheck className="w-4 h-4 text-emerald-400" />
                    <span>Prudence Diagnostics (Health Checklist)</span>
                  </span>
                </div>

                <div className="grid grid-cols-2 gap-2.5">
                  {memo.health_checklist?.map((item) => {
                    const isPass = item.status === "PASS";
                    const isCaution = item.status === "CAUTION";
                    return (
                      <div
                        key={item.id}
                        className={`p-3 rounded-xl border font-mono text-[11px] ${
                          isPass
                            ? "bg-emerald-500/10 border-emerald-500/25 text-slate-300"
                            : isCaution
                            ? "bg-amber-500/10 border-amber-500/25 text-slate-300"
                            : "bg-rose-500/10 border-rose-500/25 text-slate-300"
                        }`}
                      >
                        <div className="flex items-center justify-between mb-1.5">
                          <span className="font-bold text-white truncate max-w-[120px]">{item.name}</span>
                          <span
                            className={`text-[9px] font-bold px-2 py-0.5 rounded-full border ${
                              isPass
                                ? "bg-emerald-500/20 text-emerald-300 border-emerald-500/40"
                                : isCaution
                                ? "bg-amber-500/20 text-amber-300 border-amber-500/40"
                                : "bg-rose-500/20 text-rose-300 border-rose-500/40"
                            }`}
                          >
                            {item.status}
                          </span>
                        </div>
                        <p className="text-[10px] text-slate-400 line-clamp-2 leading-relaxed">{item.detail}</p>
                      </div>
                    );
                  })}
                </div>
              </div>

              {/* Bull Case & Bear Risks */}
              <div className="space-y-3 font-mono text-[11px]">
                {/* Bull Case */}
                <div className="bg-[#06140f]/60 border-l-4 border-l-emerald-500 border border-white/[0.06] rounded-xl p-3.5 space-y-2 shadow-[0_4px_16px_rgba(16,185,129,0.06)]">
                  <div className="flex items-center space-x-2 text-emerald-400 font-bold text-xs">
                    <TrendingUp className="w-3.5 h-3.5" />
                    <span>Bull Growth Catalysts</span>
                  </div>
                  <ul className="space-y-1.5 text-slate-300">
                    {memo.bull_case?.slice(0, 2).map((b, idx) => (
                      <li key={idx} className="flex items-start space-x-2 leading-relaxed">
                        <span className="text-emerald-400 font-bold">›</span>
                        <span>{b}</span>
                      </li>
                    ))}
                  </ul>
                </div>

                {/* Bear Risks */}
                <div className="bg-[#16080c]/60 border-l-4 border-l-rose-500 border border-white/[0.06] rounded-xl p-3.5 space-y-2 shadow-[0_4px_16px_rgba(244,63,94,0.06)]">
                  <div className="flex items-center space-x-2 text-rose-400 font-bold text-xs">
                    <TrendingDown className="w-3.5 h-3.5" />
                    <span>Bear Headwinds &amp; Tail Risks</span>
                  </div>
                  <ul className="space-y-1.5 text-slate-300">
                    {memo.bear_case?.slice(0, 2).map((b, idx) => (
                      <li key={idx} className="flex items-start space-x-2 leading-relaxed">
                        <span className="text-rose-400 font-bold">›</span>
                        <span>{b}</span>
                      </li>
                    ))}
                  </ul>
                </div>
              </div>
                </>
              )}
            </>
          ) : null}
        </div>

        {/* Drawer Footer with Full Tearsheet Link */}
        <div className="p-4 border-t border-white/[0.08] bg-[#080c14]/90">
          <Link
            href={`/stocks/${symbol}`}
            className="w-full flex items-center justify-center space-x-2 py-3 px-4 rounded-xl bg-gradient-to-r from-cyan-600 to-blue-600 hover:from-cyan-500 hover:to-blue-500 text-white font-mono font-bold text-xs uppercase tracking-wider shadow-[0_0_20px_rgba(6,182,212,0.3)] transition-all"
          >
            <span>Open Full Tearsheet</span>
            <ExternalLink className="w-4 h-4" />
          </Link>
        </div>
      </motion.aside>
    </>
  );
}
