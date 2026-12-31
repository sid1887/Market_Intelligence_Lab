"use client";

import React, { useEffect, useRef, useState } from "react";
import { motion } from "framer-motion";
import { trackChartInstance } from "@/lib/chartLifecycle";
import {
  createChart,
  CandlestickSeries,
  HistogramSeries,
  LineSeries,
  AreaSeries,
  ColorType,
  CrosshairMode,
  IChartApi,
  ISeriesApi,
  IPriceLine
} from "lightweight-charts";

export interface CandleData {
  time: string;
  open: number;
  high: number;
  low: number;
  close: number;
  volume: number;
  provenance_class?: string;
  is_synthetic?: boolean | number;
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

export interface PriceLevel {
  id: string;
  price: number;
  label: string;
}

interface StockChartProps {
  symbol: string;
  data: CandleData[];
  sma200?: number | null;
  forecast?: ForecastData | null;
  height?: number;
  compact?: boolean;
}

export default function StockChart({
  symbol,
  data,
  sma200,
  forecast,
  height,
  compact = false,
}: StockChartProps) {
  // Height defaulted to 330px in compact mode, 440px in full page mode
  const chartHeight = height || (compact ? 330 : 440);
  const chartContainerRef = useRef<HTMLDivElement>(null);
  const chartRef = useRef<IChartApi | null>(null);
  const candlestickSeriesRef = useRef<ISeriesApi<"Candlestick"> | null>(null);
  const volumeSeriesRef = useRef<ISeriesApi<"Histogram"> | null>(null);
  const dynamicPriceLinesRef = useRef<IPriceLine[]>([]);

  const [activeRange, setActiveRange] = useState<"3M" | "6M" | "1Y" | "3Y" | "5Y" | "MAX">("1Y");
  const [showForecast, setShowForecast] = useState<boolean>(true);
  const [showAthl, setShowAthl] = useState<boolean>(false);
  const [priceLevels, setPriceLevels] = useState<PriceLevel[]>([]);
  const [isAddLevelOpen, setIsAddLevelOpen] = useState(false);
  const [customPriceInput, setCustomPriceInput] = useState("");
  const [hoverData, setHoverData] = useState<CandleData | null>(null);
  const [hoverProjection, setHoverProjection] = useState<ProjectionStep | null>(null);

  // Load custom price levels from localStorage (L6)
  useEffect(() => {
    try {
      const saved = localStorage.getItem(`mil:chart-levels:${symbol}`);
      if (saved) {
        setPriceLevels(JSON.parse(saved));
      } else {
        setPriceLevels([]);
      }
    } catch {
      setPriceLevels([]);
    }
  }, [symbol]);

  const updatePriceLevels = (newLevels: PriceLevel[]) => {
    setPriceLevels(newLevels);
    try {
      localStorage.setItem(`mil:chart-levels:${symbol}`, JSON.stringify(newLevels));
    } catch {
      // ignore
    }
  };

  useEffect(() => {
    if (!chartContainerRef.current || !data || data.length === 0) return;

    // Clean up existing chart instance
    if (chartRef.current) {
      chartRef.current.remove();
      chartRef.current = null;
    }

    const container = chartContainerRef.current;

    // Initialize Chart
    const chart = createChart(container, {
      width: container.clientWidth,
      height: chartHeight,
      layout: {
        background: { type: ColorType.Solid, color: "#040609" },
        textColor: "#94a3b8",
        fontSize: 11,
        fontFamily: "var(--font-jetbrains-mono), monospace"
      },
      grid: {
        vertLines: { color: "rgba(255, 255, 255, 0.03)", style: 1 },
        horzLines: { color: "rgba(255, 255, 255, 0.03)", style: 1 }
      },
      crosshair: {
        mode: CrosshairMode.Normal,
        vertLine: {
          color: "#475569",
          width: 1,
          style: 3,
          labelBackgroundColor: "#1e293b"
        },
        horzLine: {
          color: "#475569",
          width: 1,
          style: 3,
          labelBackgroundColor: "#1e293b"
        }
      },
      rightPriceScale: {
        autoScale: true,
        mode: 0,
        borderColor: "rgba(255, 255, 255, 0.06)",
        scaleMargins: {
          top: 0.15,
          bottom: 0.20
        }
      },
      timeScale: {
        borderColor: "rgba(255, 255, 255, 0.06)",
        timeVisible: true,
        secondsVisible: false
      }
    });

    chartRef.current = trackChartInstance("StockChart", chart);

    // 1. Candlestick Series
    const candlestickSeries = chart.addSeries(CandlestickSeries, {
      upColor: "#10b981",        // Emerald 500
      downColor: "#ef4444",      // Red 500
      borderUpColor: "#10b981",
      borderDownColor: "#ef4444",
      wickUpColor: "#10b981",
      wickDownColor: "#ef4444"
    });
    candlestickSeriesRef.current = candlestickSeries;

    // 2. Volume Histogram Series
    const volumeSeries = chart.addSeries(HistogramSeries, {
      priceFormat: {
        type: "volume"
      },
      priceScaleId: ""
    });
    volumeSeries.priceScale().applyOptions({
      scaleMargins: {
        top: 0.82,
        bottom: 0
      }
    });
    volumeSeriesRef.current = volumeSeries;

    // Deduplicate and sort historical data chronologically
    const seenTimes = new Set<string>();
    const sortedData: CandleData[] = [];
    for (const item of [...data].sort((a, b) => (a.time > b.time ? 1 : -1))) {
      if (item && item.time && !seenTimes.has(item.time)) {
        seenTimes.add(item.time);
        sortedData.push(item);
      }
    }
    if (sortedData.length === 0) return;

    // Load ALL historical candlesticks into series to enable full 10Y+ zooming, panning & MAX range view
    const candlePayload = sortedData.map(d => ({
      time: d.time,
      open: d.open,
      high: d.high,
      low: d.low,
      close: d.close
    }));

    const volumePayload = sortedData.map(d => ({
      time: d.time,
      value: d.volume,
      color: d.close >= d.open ? "rgba(16, 185, 129, 0.35)" : "rgba(239, 68, 68, 0.35)"
    }));

    candlestickSeries.setData(candlePayload);
    volumeSeries.setData(volumePayload);

    // Initial visible range configuration based on activeRange
    const totalBars = sortedData.length;
    const rightPadding = showForecast && forecast?.projections?.length ? 22 : 4;

    if (activeRange === "MAX") {
      chart.timeScale().fitContent();
    } else if (totalBars > 0) {
      let count = 252;
      if (activeRange === "3M") count = 63;
      else if (activeRange === "6M") count = 126;
      else if (activeRange === "1Y") count = 252;
      else if (activeRange === "3Y") count = 756;
      else if (activeRange === "5Y") count = 1260;

      const fromIndex = Math.max(0, totalBars - count);
      try {
        chart.timeScale().setVisibleLogicalRange({
          from: fromIndex,
          to: totalBars + rightPadding,
        });
      } catch {}
    }

    const isNarrowViewport = container.clientWidth < 640;

    // Optional 200 SMA Reference Price Line on Candlestick Series
    if (sma200 && sma200 > 0) {
      candlestickSeries.createPriceLine({
        price: sma200,
        color: "rgba(234, 179, 8, 0.6)",
        lineWidth: 1,
        lineStyle: 2, // Dashed
        axisLabelVisible: !isNarrowViewport,
        title: isNarrowViewport ? "" : "200 SMA",
      });
    }

    // 3. Econometric Forecast Cones (B7.0 / B10.0 Walk-Forward Shaded Area Projection)
    // NOTE: Titles removed from all series to eliminate colliding canvas badges over price labels
    const lastBar = sortedData[sortedData.length - 1];

    if (showForecast && forecast && forecast.projections && forecast.projections.length > 0 && lastBar) {
      const anchorPoint = { time: lastBar.time, value: lastBar.close };

      // (A) 95% Confidence Cone (0.05 opacity shaded area)
      const cone95Series = chart.addSeries(AreaSeries, {
        topColor: "rgba(6, 182, 212, 0.05)",
        bottomColor: "rgba(6, 182, 212, 0.05)",
        lineColor: "rgba(6, 182, 212, 0.22)",
        lineWidth: 1,
        lastValueVisible: !isNarrowViewport,
        priceLineVisible: false,
      });
      cone95Series.setData([
        anchorPoint,
        ...forecast.projections.map(p => ({ time: p.target_date, value: p.upper_95 }))
      ]);

      // (B) 80% Confidence Cone (0.14 opacity shaded area)
      const cone80Series = chart.addSeries(AreaSeries, {
        topColor: "rgba(6, 182, 212, 0.14)",
        bottomColor: "rgba(6, 182, 212, 0.14)",
        lineColor: "rgba(6, 182, 212, 0.45)",
        lineWidth: 1
      });
      cone80Series.setData([
        anchorPoint,
        ...forecast.projections.map(p => ({ time: p.target_date, value: p.upper_80 }))
      ]);

      // (C) Lower Envelope Boundaries
      const lower80Series = chart.addSeries(LineSeries, {
        color: "rgba(6, 182, 212, 0.45)",
        lineWidth: 1,
        lineStyle: 2 // Dashed
      });
      lower80Series.setData([
        anchorPoint,
        ...forecast.projections.map(p => ({ time: p.target_date, value: p.lower_80 }))
      ]);

      const lower95Series = chart.addSeries(LineSeries, {
        color: "rgba(6, 182, 212, 0.22)",
        lineWidth: 1,
        lineStyle: 2, // Dashed
        lastValueVisible: !isNarrowViewport,
        priceLineVisible: false,
      });
      lower95Series.setData([
        anchorPoint,
        ...forecast.projections.map(p => ({ time: p.target_date, value: p.lower_95 }))
      ]);

      // (D) Central Expected Trajectory (Dashed Cyan Line)
      const expectedSeries = chart.addSeries(LineSeries, {
        color: "#06b6d4",
        lineWidth: 2,
        lineStyle: 2 // Dashed
      });
      expectedSeries.setData([
        anchorPoint,
        ...forecast.projections.map(p => ({ time: p.target_date, value: p.expected }))
      ]);
    }

    // Fast O(1) lookup map for crosshair hover across all historical dates
    const historyMap = new Map<string, CandleData>();
    for (const d of sortedData) {
      historyMap.set(d.time, d);
    }

    // Default hover data: latest historical session
    if (sortedData.length > 0) {
      setHoverData(sortedData[sortedData.length - 1]);
      setHoverProjection(null);
    }

    // Crosshair hover listener
    chart.subscribeCrosshairMove(param => {
      if (
        param.point === undefined ||
        !param.time ||
        param.point.x < 0 ||
        param.point.x > container.clientWidth ||
        param.point.y < 0 ||
        param.point.y > container.clientHeight
      ) {
        if (sortedData.length > 0) {
          setHoverData(sortedData[sortedData.length - 1]);
          setHoverProjection(null);
        }
      } else {
        const histItem = historyMap.get(param.time as string);
        if (histItem) {
          setHoverData(histItem);
          setHoverProjection(null);
        } else if (forecast && forecast.projections) {
          const projItem = forecast.projections.find(p => p.target_date === param.time);
          if (projItem) {
            setHoverProjection(projItem);
          }
        }
      }
    });

    // Container ResizeObserver with requestAnimationFrame debouncing
    let rafId: number | null = null;
    const resizeObserver = new ResizeObserver((entries) => {
      if (!entries || entries.length === 0) return;
      if (rafId !== null) {
        cancelAnimationFrame(rafId);
      }
      rafId = requestAnimationFrame(() => {
        if (chartContainerRef.current && chartRef.current) {
          const newWidth = chartContainerRef.current.clientWidth;
          if (newWidth > 0) {
            chartRef.current.applyOptions({
              width: newWidth,
            });
          }
        }
      });
    });

    resizeObserver.observe(container);

    return () => {
      if (rafId !== null) {
        cancelAnimationFrame(rafId);
      }
      resizeObserver.disconnect();
      if (chartRef.current) {
        chartRef.current.remove();
        chartRef.current = null;
      }
    };
    // activeRange is purposefully decoupled so range changes adjust timeScale without remounting chart
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [data, showForecast, forecast, chartHeight, sma200]);

  // Smoothly adjust visible range without tearing down / remounting chart (H4)
  useEffect(() => {
    if (!chartRef.current || !data || data.length === 0) return;
    const sortedData = [...data].sort((a, b) => (a.time > b.time ? 1 : -1));
    const totalBars = sortedData.length;
    if (totalBars === 0) return;

    if (activeRange === "MAX") {
      chartRef.current.timeScale().fitContent();
    } else {
      let count = 252;
      if (activeRange === "3M") count = 63;
      else if (activeRange === "6M") count = 126;
      else if (activeRange === "1Y") count = 252;
      else if (activeRange === "3Y") count = 756;
      else if (activeRange === "5Y") count = 1260;

      const fromIndex = Math.max(0, totalBars - count);
      const rightPadding = showForecast && forecast?.projections?.length ? 22 : 4;
      try {
        chartRef.current.timeScale().setVisibleLogicalRange({
          from: fromIndex,
          to: totalBars + rightPadding,
        });
      } catch {}
    }
  }, [activeRange, data, showForecast, forecast]);

  // Synchronize ATH/ATL Markers (L7) & Custom Drawn Price Levels (L6)
  useEffect(() => {
    const series = candlestickSeriesRef.current;
    if (!series || !data || data.length === 0) return;

    // Clear previously registered dynamic price lines
    dynamicPriceLinesRef.current.forEach((line) => {
      try {
        series.removePriceLine(line);
      } catch {
        // ignore
      }
    });
    dynamicPriceLinesRef.current = [];

    const isNarrow = chartContainerRef.current ? chartContainerRef.current.clientWidth < 640 : false;

    // 1. ATH / ATL Markers (L7)
    if (showAthl) {
      const sortedData = [...data].sort((a, b) => (a.time > b.time ? 1 : -1));
      let slice = sortedData;
      if (activeRange === "3M") slice = sortedData.slice(-63);
      else if (activeRange === "6M") slice = sortedData.slice(-126);
      else if (activeRange === "1Y") slice = sortedData.slice(-252);
      else if (activeRange === "3Y") slice = sortedData.slice(-756);
      else if (activeRange === "5Y") slice = sortedData.slice(-1260);

      if (slice.length > 0) {
        const ath = Math.max(...slice.map((d) => d.high));
        const atl = Math.min(...slice.map((d) => d.low));

        if (ath > 0) {
          const athLine = series.createPriceLine({
            price: ath,
            color: "rgba(16, 185, 129, 0.8)",
            lineWidth: 1,
            lineStyle: 2,
            axisLabelVisible: !isNarrow,
            title: isNarrow ? "" : `ATH ₹${ath.toFixed(1)}`,
          });
          dynamicPriceLinesRef.current.push(athLine);
        }

        if (atl > 0) {
          const atlLine = series.createPriceLine({
            price: atl,
            color: "rgba(244, 63, 94, 0.8)",
            lineWidth: 1,
            lineStyle: 2,
            axisLabelVisible: !isNarrow,
            title: isNarrow ? "" : `ATL ₹${atl.toFixed(1)}`,
          });
          dynamicPriceLinesRef.current.push(atlLine);
        }
      }
    }

    // 2. Custom Drawn Price Levels (L6)
    priceLevels.forEach((lvl) => {
      if (lvl.price > 0) {
        const line = series.createPriceLine({
          price: lvl.price,
          color: "rgba(168, 85, 247, 0.85)",
          lineWidth: 1,
          lineStyle: 3,
          axisLabelVisible: !isNarrow,
          title: isNarrow ? "" : (lvl.label || `Lvl ₹${lvl.price.toFixed(1)}`),
        });
        dynamicPriceLinesRef.current.push(line);
      }
    });
  }, [showAthl, priceLevels, activeRange, data]);

  const latest = hoverData || (data && data.length > 0 ? data[data.length - 1] : null);
  const isUp = latest ? latest.close >= latest.open : true;
  const changeVal = latest ? latest.close - latest.open : 0;
  const changePct = latest && latest.open > 0 ? (changeVal / latest.open) * 100 : 0;
  const provenanceAnnotatedCount = data ? data.filter((d) => Boolean(d.provenance_class)).length : 0;
  const vendorBarCount = data
    ? data.filter((d) => d.provenance_class && d.provenance_class !== "EXCHANGE_OFFICIAL").length
    : 0;
  const officialBarCount = provenanceAnnotatedCount - vendorBarCount;

  return (
    <motion.div
      initial={{ opacity: 0 }}
      animate={{ opacity: 1 }}
      transition={{ duration: 0.35, ease: "easeOut" }}
      className={`bg-[#050811] border border-white/[0.05] rounded-xl shadow-xl overflow-hidden ${compact ? "p-3" : "p-4"}`}
    >
      {/* Top Header: Telemetry & Controls */}
      <div className="flex flex-wrap items-center justify-between gap-2 mb-2 pb-2 border-b border-white/[0.05]">
        {/* Left: Telemetry Readout */}
        <div>
          {!compact && (
            <div className="flex flex-wrap items-center gap-2 mb-1">
              <h2 className="text-base font-bold text-slate-100 font-mono tracking-tight">{symbol} Price Action</h2>
              <span className="text-[10px] px-2 py-0.5 rounded-full bg-slate-800 border border-slate-700 text-slate-300 font-mono">
                NSE Cash (EQ)
              </span>
              {provenanceAnnotatedCount > 0 && vendorBarCount === provenanceAnnotatedCount && (
                <span
                  title="All displayed bars are VENDOR_OBSERVED provisional history, not EXCHANGE_OFFICIAL"
                  className="text-[10px] px-2 py-0.5 rounded-full bg-amber-950/70 border border-amber-500/40 text-amber-300 font-mono font-semibold"
                >
                  Vendor Observed (Provisional)
                </span>
              )}
              {provenanceAnnotatedCount > 0 && vendorBarCount > 0 && vendorBarCount < provenanceAnnotatedCount && (
                <span
                  title={`${officialBarCount} EXCHANGE_OFFICIAL + ${vendorBarCount} VENDOR_OBSERVED bars`}
                  className="text-[10px] px-2 py-0.5 rounded-full bg-amber-950/50 border border-amber-600/30 text-amber-200 font-mono"
                >
                  {officialBarCount} Official · {vendorBarCount} Vendor
                </span>
              )}
              {provenanceAnnotatedCount > 0 && vendorBarCount === 0 && (
                <span
                  title="All displayed bars are EXCHANGE_OFFICIAL"
                  className="text-[10px] px-2 py-0.5 rounded-full bg-emerald-950/60 border border-emerald-700/40 text-emerald-300 font-mono"
                >
                  Exchange Official
                </span>
              )}
              {data && data.length > 0 && (
                <span className="text-[10px] px-2 py-0.5 rounded-full bg-cyan-950/60 border border-cyan-800/40 text-cyan-300 font-mono">
                  {data.length.toLocaleString()} Bars ({(data.length / 252).toFixed(1)}Y)
                </span>
              )}
            </div>
          )}

          {hoverProjection ? (
            <div className="flex flex-wrap items-center gap-x-3 gap-y-0.5 text-[10px] font-mono bg-cyan-950/40 px-2 py-0.5 rounded border border-cyan-800/60">
              <span className="text-cyan-400 font-semibold">Forecast +{hoverProjection.step}d:</span>
              <span className="text-slate-300">Expected: <strong className="text-cyan-300">₹{hoverProjection.expected.toFixed(2)}</strong></span>
              <span className="text-slate-400">80% CI: <strong className="text-slate-200">₹{hoverProjection.lower_80.toFixed(1)}–₹{hoverProjection.upper_80.toFixed(1)}</strong></span>
            </div>
          ) : latest ? (
            <div className="flex flex-wrap items-center gap-x-3 gap-y-0.5 text-[10px] font-mono">
              <span className="text-slate-400">{latest.time}</span>
              <span className="text-slate-400">O: <strong className="text-slate-200">₹{latest.open.toFixed(2)}</strong></span>
              <span className="text-slate-400">H: <strong className="text-slate-200">₹{latest.high.toFixed(2)}</strong></span>
              <span className="text-slate-400">L: <strong className="text-slate-200">₹{latest.low.toFixed(2)}</strong></span>
              <span className="text-slate-400">C: <strong className={isUp ? "text-emerald-400 font-bold" : "text-red-400 font-bold"}>₹{latest.close.toFixed(2)}</strong></span>
              <span className={isUp ? "text-emerald-400 font-semibold" : "text-red-400 font-semibold"}>
                {changeVal >= 0 ? "+" : ""}{changeVal.toFixed(2)} ({changePct >= 0 ? "+" : ""}{changePct.toFixed(2)}%)
              </span>
              <span className="text-slate-500 hidden sm:inline">Vol: {latest.volume.toLocaleString()}</span>
            </div>
          ) : null}
        </div>

        {/* Right: Controls & Tools */}
        <div className="flex flex-wrap items-center gap-1.5 ml-auto">
          {/* ATH / ATL Markers Toggle (L7) */}
          <button
            onClick={() => setShowAthl(!showAthl)}
            title="Toggle All-Time High / All-Time Low Markers for Visible Horizon"
            className={`flex items-center space-x-1.5 px-2 py-1 rounded-xl text-[10px] font-mono transition-all border ${
              showAthl
                ? "bg-emerald-950/70 border-emerald-500/50 text-emerald-300 font-bold shadow-[0_0_10px_rgba(16,185,129,0.25)]"
                : "bg-white/[0.03] border-white/[0.08] text-slate-400 hover:text-slate-200"
            }`}
          >
            <span
              className={`w-1.5 h-1.5 rounded-full ${
                showAthl ? "bg-emerald-400 shadow-[0_0_6px_#34d399]" : "bg-slate-600"
              }`}
            />
            <span>ATH/ATL</span>
          </button>

          {/* Price Level Drawing Tool (L6) */}
          <div className="relative">
            <button
              onClick={() => {
                setIsAddLevelOpen(!isAddLevelOpen);
                if (!customPriceInput && latest) {
                  setCustomPriceInput(latest.close.toFixed(2));
                }
              }}
              title="Add Horizontal Support/Resistance Level"
              className={`flex items-center space-x-1 px-2 py-1 rounded-xl text-[10px] font-mono transition-all border ${
                priceLevels.length > 0 || isAddLevelOpen
                  ? "bg-purple-950/70 border-purple-500/50 text-purple-300 font-semibold shadow-[0_0_10px_rgba(168,85,247,0.25)]"
                  : "bg-white/[0.03] border-white/[0.08] text-slate-400 hover:text-slate-200"
              }`}
            >
              <span className="text-purple-400 font-bold">+</span>
              <span>Level</span>
              {priceLevels.length > 0 && (
                <span className="ml-0.5 px-1 bg-purple-500/20 text-purple-300 rounded text-[9px]">
                  {priceLevels.length}
                </span>
              )}
            </button>

            {isAddLevelOpen && (
              <div className="absolute right-0 top-full mt-1.5 z-30 w-56 p-2.5 bg-[#090d16] border border-purple-500/30 rounded-xl shadow-2xl backdrop-blur-xl text-[10px] font-mono animate-in fade-in zoom-in-95">
                <div className="flex items-center justify-between pb-1.5 mb-1.5 border-b border-white/[0.08]">
                  <span className="text-slate-200 font-bold">Add Price Level</span>
                  <button
                    onClick={() => setIsAddLevelOpen(false)}
                    className="text-slate-500 hover:text-slate-300"
                  >
                    ✕
                  </button>
                </div>
                <div className="flex items-center gap-1.5 mb-2">
                  <span className="text-slate-400">₹</span>
                  <input
                    type="number"
                    step="0.05"
                    value={customPriceInput}
                    onChange={(e) => setCustomPriceInput(e.target.value)}
                    placeholder={latest ? latest.close.toFixed(2) : "0.00"}
                    className="flex-1 bg-white/[0.05] border border-white/[0.1] rounded px-2 py-1 text-slate-100 focus:outline-none focus:border-purple-500 text-xs font-mono"
                  />
                  <button
                    onClick={() => {
                      const p = parseFloat(customPriceInput);
                      if (!isNaN(p) && p > 0) {
                        const newLevels = [
                          ...priceLevels,
                          { id: `lvl-${Date.now()}`, price: p, label: `S/R ₹${p.toFixed(1)}` },
                        ];
                        updatePriceLevels(newLevels);
                        setCustomPriceInput("");
                        setIsAddLevelOpen(false);
                      }
                    }}
                    className="px-2 py-1 bg-purple-600 hover:bg-purple-500 text-white font-bold rounded"
                  >
                    Add
                  </button>
                </div>
                {priceLevels.length > 0 && (
                  <div className="pt-1.5 border-t border-white/[0.06] flex items-center justify-between">
                    <span className="text-slate-500 text-[9px]">{priceLevels.length} active</span>
                    <button
                      onClick={() => updatePriceLevels([])}
                      className="text-rose-400 hover:text-rose-300 text-[9px] underline"
                    >
                      Clear all
                    </button>
                  </div>
                )}
              </div>
            )}
          </div>

          {/* 20D Forecast Cone Toggle */}
          <button
            onClick={() => setShowForecast(!showForecast)}
            title="Toggle Walk-Forward GARCH(1,1) & OU Mean-Reversion Fan Cone"
            className={`flex items-center space-x-1.5 px-2.5 py-1 rounded-xl text-[10px] font-mono transition-all border ${
              showForecast
                ? "bg-cyan-950/80 border-cyan-500/50 text-cyan-300 font-bold shadow-[0_0_12px_rgba(6,182,212,0.3)]"
                : "bg-white/[0.03] border-white/[0.08] text-slate-400 hover:text-slate-200"
            }`}
          >
            <span className={`w-1.5 h-1.5 rounded-full ${showForecast ? "bg-cyan-400 animate-pulse shadow-[0_0_8px_#22d3ee]" : "bg-slate-600"}`} />
            <span>20D Forecast Cone</span>
          </button>

          {/* Time Horizon Selector (Obsidian Glass Pills) */}
          <div className="flex items-center space-x-1 bg-black/50 p-1 rounded-xl border border-white/[0.08] text-[10px] font-mono">
            {(["3M", "6M", "1Y", "3Y", "5Y", "MAX"] as const).map(range => (
              <button
                key={range}
                onClick={() => setActiveRange(range)}
                className={`px-2 py-0.5 rounded-lg transition-all ${
                  activeRange === range
                    ? "bg-cyan-950/70 border border-cyan-500/50 text-cyan-300 font-bold shadow-[0_0_10px_rgba(6,182,212,0.3)]"
                    : "text-slate-400 hover:text-slate-200 hover:bg-white/[0.03]"
                }`}
              >
                {range}
              </button>
            ))}
          </div>
        </div>
      </div>

      {/* Active Custom Price Level Chips */}
      {priceLevels.length > 0 && (
        <div className="flex flex-wrap items-center gap-1.5 pb-2 mb-2 border-b border-white/[0.04] text-[9px] font-mono">
          <span className="text-purple-400 font-semibold">Active Levels:</span>
          {priceLevels.map((lvl) => (
            <span
              key={lvl.id}
              className="inline-flex items-center gap-1 px-1.5 py-0.5 rounded bg-purple-950/60 border border-purple-500/30 text-purple-300"
            >
              ₹{lvl.price.toFixed(2)}
              <button
                onClick={() => updatePriceLevels(priceLevels.filter((l) => l.id !== lvl.id))}
                className="hover:text-rose-400 ml-0.5"
                title="Remove level"
              >
                ✕
              </button>
            </span>
          ))}
        </div>
      )}

      {/* Chart Canvas Mount Point */}
      <div
        ref={chartContainerRef}
        role="region"
        aria-label={`${symbol} Candlestick and Volume Chart`}
        style={{ height: chartHeight }}
        className="w-full relative min-h-[320px]"
      />

      {/* Clean Bottom Legend Strip */}
      <div className="flex flex-wrap items-center justify-between gap-y-1 text-[9px] text-slate-500 font-mono mt-2 pt-1.5 border-t border-white/[0.04]">
        <div className="flex flex-wrap items-center gap-x-3.5 gap-y-0.5">
          <span className="flex items-center space-x-1">
            <span className="w-2 h-2 rounded-sm bg-emerald-500" />
            <span>Bull</span>
          </span>
          <span className="flex items-center space-x-1">
            <span className="w-2 h-2 rounded-sm bg-red-500" />
            <span>Bear</span>
          </span>
          {showForecast && (
            <>
              <span className="flex items-center space-x-1.5 text-cyan-400">
                <span className="w-3 h-0.5 bg-cyan-400" />
                <span>Expected Path</span>
              </span>
              <span className="flex items-center space-x-1.5 text-cyan-300">
                <span className="w-3 h-1.5 bg-cyan-400/20 border border-cyan-400/40 rounded-xs" />
                <span>80% Cone</span>
              </span>
              <span className="flex items-center space-x-1.5 text-cyan-400/60">
                <span className="w-3 h-1.5 bg-cyan-400/10 border border-cyan-400/20 rounded-xs" />
                <span>95% Tail</span>
              </span>
            </>
          )}
          {sma200 && (
            <span className="text-slate-400">
              200SMA: <strong className="text-amber-400">₹{sma200.toFixed(2)}</strong>
            </span>
          )}
          {showAthl && (
            <>
              <span className="flex items-center space-x-1 text-emerald-400">
                <span className="w-2.5 h-0.5 bg-emerald-400" />
                <span>ATH</span>
              </span>
              <span className="flex items-center space-x-1 text-rose-400">
                <span className="w-2.5 h-0.5 bg-rose-400" />
                <span>ATL</span>
              </span>
            </>
          )}
          {priceLevels.length > 0 && (
            <span className="flex items-center space-x-1 text-purple-400">
              <span className="w-2.5 h-0.5 bg-purple-400" />
              <span>S/R ({priceLevels.length})</span>
            </span>
          )}
        </div>
        <div className="text-slate-600 hidden sm:block">
          TradingView Lightweight-Charts
        </div>
      </div>
    </motion.div>
  );
}
