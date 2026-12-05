"use client";

import React, { useEffect, useState } from "react";
import { BarChart3, Sparkles } from "lucide-react";
import { apiFetch } from "@/lib/api";

interface QuantileStat {
  min: number;
  p25: number;
  p50: number;
  p75: number;
  max: number;
  target_value: number | null;
  target_percentile: number | null;
  peer_count: number;
}

interface PeerQuantilesResponse {
  symbol: string;
  sector: string;
  as_of_date: string;
  quantiles: Record<string, QuantileStat>;
}

const LABELS: Record<string, string> = {
  roe_pct: "ROE %",
  opm_pct: "OPM %",
  debt_to_equity: "Debt / Equity",
  ttm_pe: "TTM P/E",
  ret_20d: "20D Return",
  amihud_illiq_20d: "Amihud Illiq",
};

export default function StockQuantilesAndShapPanel({ symbol }: { symbol: string }) {
  const [peerData, setPeerData] = useState<PeerQuantilesResponse | null>(null);
  const [shapDrivers, setShapDrivers] = useState<Array<{ feature: string; shap_value: number }>>([]);

  useEffect(() => {
    if (!symbol) return;
    let active = true;
    Promise.allSettled([
      apiFetch<PeerQuantilesResponse>(`/api/v1/stocks/${encodeURIComponent(symbol)}/peer-quantiles`),
      apiFetch<{ forecast?: { shap_top_drivers?: Array<{ feature: string; shap_value: number }> } }>(
        `/api/v1/ml/forecast/${encodeURIComponent(symbol)}/shap`
      ),
    ]).then(([pRes, sRes]) => {
      if (!active) return;
      if (pRes.status === "fulfilled" && pRes.value?.quantiles) setPeerData(pRes.value);
      if (sRes.status === "fulfilled" && sRes.value?.forecast?.shap_top_drivers) {
        setShapDrivers(sRes.value.forecast.shap_top_drivers);
      }
    });
    return () => {
      active = false;
    };
  }, [symbol]);

  if (!peerData && shapDrivers.length === 0) return null;

  return (
    <div className="grid grid-cols-1 lg:grid-cols-2 gap-4 my-6">
      {peerData && Object.keys(peerData.quantiles).length > 0 && (
        <div className="rounded-2xl border border-slate-800 bg-[#0b111e]/90 p-5 space-y-3">
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-2 text-sm font-semibold text-slate-100">
              <BarChart3 className="w-4 h-4 text-cyan-400" />
              <span>Sector Peer Quantile Strips ({peerData.sector})</span>
            </div>
            <span className="text-[11px] font-mono text-slate-400">as of {peerData.as_of_date}</span>
          </div>
          <div className="space-y-2.5">
            {Object.entries(peerData.quantiles).map(([key, q]) => {
              const pct = q.target_percentile ?? 50;
              return (
                <div key={key} className="space-y-1">
                  <div className="flex justify-between text-xs font-mono">
                    <span className="text-slate-300">{LABELS[key] || key}</span>
                    <span className="text-cyan-300">
                      {q.target_value !== null ? q.target_value.toFixed(2) : "—"} (P{Math.round(pct)} · n={q.peer_count})
                    </span>
                  </div>
                  <div className="relative h-2 rounded-full bg-slate-800">
                    <div
                      className="absolute top-0 bottom-0 bg-cyan-500/35 rounded-full"
                      style={{ left: "25%", width: "50%" }}
                    />
                    <div
                      className="absolute -top-0.5 w-2.5 h-3 rounded-sm bg-emerald-400 shadow"
                      style={{ left: `calc(${Math.min(97, Math.max(1, pct))}% - 5px)` }}
                    />
                  </div>
                </div>
              );
            })}
          </div>
        </div>
      )}

      {shapDrivers.length > 0 && (
        <div className="rounded-2xl border border-slate-800 bg-[#0b111e]/90 p-5 space-y-3">
          <div className="flex items-center gap-2 text-sm font-semibold text-slate-100">
            <Sparkles className="w-4 h-4 text-emerald-400" />
            <span>alpha_v3 TreeSHAP Attribution Drivers</span>
          </div>
          <div className="space-y-2">
            {shapDrivers.map((d) => {
              const pos = d.shap_value >= 0;
              const widthPct = Math.min(100, Math.abs(d.shap_value) * 2000);
              return (
                <div key={d.feature} className="space-y-1 text-xs font-mono">
                  <div className="flex justify-between">
                    <span className="text-slate-300">{d.feature}</span>
                    <span className={pos ? "text-emerald-400" : "text-rose-400"}>
                      {pos ? "+" : ""}
                      {(d.shap_value * 100).toFixed(2)}%
                    </span>
                  </div>
                  <div className="h-1.5 rounded-full bg-slate-800 overflow-hidden">
                    <div
                      className={`h-full ${pos ? "bg-emerald-400" : "bg-rose-400"}`}
                      style={{ width: `${Math.max(8, widthPct)}%` }}
                    />
                  </div>
                </div>
              );
            })}
          </div>
        </div>
      )}
    </div>
  );
}
