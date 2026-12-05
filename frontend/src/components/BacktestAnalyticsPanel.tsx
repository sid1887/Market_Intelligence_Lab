"use client";

import React, { useEffect, useState } from "react";
import { TrendingUp, Calendar } from "lucide-react";
import { apiFetch } from "@/lib/api";

interface BacktestAnalyticsData {
  rolling_series: Array<{ trading_date: string; rolling_sharpe: number; rolling_alpha_ann_pct: number }>;
  monthly_heatmap: Record<string, Record<string, number>>;
  monte_carlo_cone: {
    start_nav?: number;
    horizon_days: number;
    percentiles: Array<{ day: number; p05: number; p25: number; p50: number; p75: number; p95: number }>;
  };
}

const MONTHS = ["01", "02", "03", "04", "05", "06", "07", "08", "09", "10", "11", "12"];
const MONTH_LABELS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];

export default function BacktestAnalyticsPanel({
  equityCurve,
}: {
  equityCurve: Array<Record<string, unknown>>;
}) {
  const [data, setData] = useState<BacktestAnalyticsData | null>(null);

  useEffect(() => {
    if (!equityCurve || equityCurve.length < 20) return;
    let active = true;
    apiFetch<BacktestAnalyticsData>("/api/v1/backtest/analytics", {
      method: "POST",
      body: JSON.stringify({ equity_curve: equityCurve }),
    })
      .then((res) => {
        if (active) setData(res);
      })
      .catch(() => {});
    return () => {
      active = false;
    };
  }, [equityCurve]);

  if (!data) return null;

  const latestRoll = data.rolling_series[data.rolling_series.length - 1];
  const mcLast = data.monte_carlo_cone.percentiles[data.monte_carlo_cone.percentiles.length - 1];
  const years = Object.keys(data.monthly_heatmap).sort();

  return (
    <div className="space-y-4 mt-6">
      <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
        <div className="rounded-2xl border border-slate-800 bg-[#0b111e]/90 p-5 space-y-2">
          <div className="flex items-center gap-2 text-sm font-semibold text-slate-100">
            <TrendingUp className="w-4 h-4 text-cyan-400" />
            <span>Rolling 60D Sharpe & Annualized Alpha</span>
          </div>
          {latestRoll ? (
            <div className="grid grid-cols-2 gap-3 pt-1 font-mono">
              <div className="p-3 rounded-xl bg-slate-900 border border-slate-800">
                <div className="text-[11px] text-slate-400">Latest 60D Sharpe</div>
                <div className="text-lg font-bold text-cyan-300">{latestRoll.rolling_sharpe.toFixed(2)}</div>
              </div>
              <div className="p-3 rounded-xl bg-slate-900 border border-slate-800">
                <div className="text-[11px] text-slate-400">Latest 60D Alpha (Ann)</div>
                <div
                  className={`text-lg font-bold ${
                    latestRoll.rolling_alpha_ann_pct >= 0 ? "text-emerald-400" : "text-rose-400"
                  }`}
                >
                  {latestRoll.rolling_alpha_ann_pct >= 0 ? "+" : ""}
                  {latestRoll.rolling_alpha_ann_pct.toFixed(2)}%
                </div>
              </div>
            </div>
          ) : (
            <p className="text-xs text-slate-400">Need 62+ sessions for 60D rolling metrics.</p>
          )}
        </div>

        <div className="rounded-2xl border border-slate-800 bg-[#0b111e]/90 p-5 space-y-2">
          <div className="text-sm font-semibold text-slate-100">
            {data.monte_carlo_cone.horizon_days}D Bootstrap Monte Carlo Cone (1,000 Paths)
          </div>
          {mcLast ? (
            <div className="grid grid-cols-3 gap-2 pt-1 font-mono text-center">
              <div className="p-2.5 rounded-xl bg-rose-950/30 border border-rose-500/20">
                <div className="text-[10px] text-rose-300">P05 Downside</div>
                <div className="text-sm font-bold text-rose-400">₹{mcLast.p05.toLocaleString("en-IN")}</div>
              </div>
              <div className="p-2.5 rounded-xl bg-cyan-950/30 border border-cyan-500/20">
                <div className="text-[10px] text-cyan-300">P50 Median</div>
                <div className="text-sm font-bold text-cyan-300">₹{mcLast.p50.toLocaleString("en-IN")}</div>
              </div>
              <div className="p-2.5 rounded-xl bg-emerald-950/30 border border-emerald-500/20">
                <div className="text-[10px] text-emerald-300">P95 Upside</div>
                <div className="text-sm font-bold text-emerald-400">₹{mcLast.p95.toLocaleString("en-IN")}</div>
              </div>
            </div>
          ) : null}
        </div>
      </div>

      {years.length > 0 && (
        <div className="rounded-2xl border border-slate-800 bg-[#0b111e]/90 p-5 overflow-x-auto">
          <div className="flex items-center gap-2 text-sm font-semibold text-slate-100 mb-3">
            <Calendar className="w-4 h-4 text-emerald-400" />
            <span>Monthly Returns Heatmap (%)</span>
          </div>
          <table className="w-full text-[11px] font-mono border-collapse">
            <thead>
              <tr className="text-slate-400">
                <th className="text-left py-1 pr-2">Year</th>
                {MONTH_LABELS.map((m) => (
                  <th key={m} className="text-center px-1 py-1">
                    {m}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {years.map((yr) => (
                <tr key={yr} className="border-t border-slate-800/70">
                  <td className="py-1.5 pr-2 font-bold text-slate-200">{yr}</td>
                  {MONTHS.map((mo) => {
                    const val = data.monthly_heatmap[yr]?.[mo];
                    const cls =
                      val === undefined
                        ? "text-slate-600"
                        : val > 2
                        ? "bg-emerald-500/20 text-emerald-300"
                        : val > 0
                        ? "bg-emerald-500/10 text-emerald-400"
                        : val < -2
                        ? "bg-rose-500/20 text-rose-300"
                        : "bg-rose-500/10 text-rose-400";
                    return (
                      <td key={mo} className={`text-center px-1 py-1 rounded ${cls}`}>
                        {val !== undefined ? `${val > 0 ? "+" : ""}${val.toFixed(1)}` : "—"}
                      </td>
                    );
                  })}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}
