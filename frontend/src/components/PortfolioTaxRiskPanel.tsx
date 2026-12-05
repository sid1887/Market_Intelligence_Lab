"use client";

import React, { useEffect, useState } from "react";
import { ShieldAlert, ReceiptIndianRupee } from "lucide-react";

interface TaxLotCandidate {
  lot_id: string;
  symbol: string;
  acquired_date: string;
  holding_days: number;
  tax_bucket: "STCG" | "LTCG";
  qty: number;
  cost_per_share: number;
  ltp: number;
  exit_charges_inr: number;
  net_unrealized_pnl_inr: number;
  harvest_action: string;
}

interface TaxHarvestResponse {
  financial_year: string;
  realized_stcg_inr: number;
  realized_ltcg_inr: number;
  ltcg_fy_exemption_limit_inr: number;
  ltcg_exemption_remaining_inr: number;
  lots: TaxLotCandidate[];
}

interface RiskAnalyticsResponse {
  total_market_value: number;
  positions_count?: number;
  hhi_concentration: number;
  weighted_beta: number;
  weighted_annual_vol?: number;
  sector_weights: Record<string, number>;
}

export default function PortfolioTaxRiskPanel() {
  const [tax, setTax] = useState<TaxHarvestResponse | null>(null);
  const [risk, setRisk] = useState<RiskAnalyticsResponse | null>(null);

  useEffect(() => {
    let active = true;
    Promise.allSettled([
      fetch("/api/portfolio/tax-harvesting").then((r) => (r.ok ? r.json() : null)),
      fetch("/api/portfolio/risk-analytics").then((r) => (r.ok ? r.json() : null)),
    ]).then(([tRes, rRes]) => {
      if (!active) return;
      if (tRes.status === "fulfilled" && tRes.value) setTax(tRes.value);
      if (rRes.status === "fulfilled" && rRes.value) setRisk(rRes.value);
    });
    return () => {
      active = false;
    };
  }, []);

  if (!tax && !risk) return null;

  const ltcgLimit = tax?.ltcg_fy_exemption_limit_inr || 125000;
  const ltcgUsed = Math.max(0, tax?.realized_ltcg_inr || 0);
  const ltcgUsedPct = Math.min(100, (ltcgUsed / ltcgLimit) * 100);

  return (
    <div className="grid grid-cols-1 lg:grid-cols-2 gap-4 mt-6">
      {tax && (
        <div className="rounded-2xl border border-slate-800 bg-[#0b111e]/90 p-5 space-y-3">
          <div className="flex items-center justify-between">
            <div className="flex items-center gap-2 text-sm font-semibold text-slate-100">
              <ReceiptIndianRupee className="w-4 h-4 text-emerald-400" />
              <span>Indian FIFO Tax & LTCG Exemption ({tax.financial_year})</span>
            </div>
            <span className="text-[11px] font-mono text-slate-400">Sec 111A (20%) · Sec 112A (12.5%)</span>
          </div>

          <div className="space-y-1.5">
            <div className="flex justify-between text-xs font-mono">
              <span className="text-slate-400">LTCG ₹1.25L Exemption Used:</span>
              <span className="text-emerald-400">
                ₹{ltcgUsed.toLocaleString("en-IN")} / ₹{ltcgLimit.toLocaleString("en-IN")}
              </span>
            </div>
            <div className="h-2 rounded-full bg-slate-800 overflow-hidden">
              <div
                className="h-full bg-gradient-to-r from-emerald-500 to-cyan-400"
                style={{ width: `${ltcgUsedPct}%` }}
              />
            </div>
            <div className="flex justify-between text-[11px] font-mono text-slate-400 pt-1">
              <span>Realized STCG: ₹{tax.realized_stcg_inr.toLocaleString("en-IN")}</span>
              <span>Remaining Exempt: ₹{tax.ltcg_exemption_remaining_inr.toLocaleString("en-IN")}</span>
            </div>
          </div>

          {tax.lots.length > 0 && (
            <div className="max-h-40 overflow-y-auto border-t border-slate-800/80 pt-2 space-y-1.5">
              {tax.lots.slice(0, 6).map((lot) => (
                <div
                  key={lot.lot_id}
                  className="flex items-center justify-between text-xs font-mono px-2 py-1 rounded bg-slate-900/70"
                >
                  <div>
                    <span className="text-slate-200 font-semibold">{lot.symbol}</span>
                    <span className="text-slate-500 ml-2">
                      {lot.tax_bucket} · {lot.holding_days}d
                    </span>
                  </div>
                  <div className="flex items-center gap-2">
                    <span className={lot.net_unrealized_pnl_inr >= 0 ? "text-emerald-400" : "text-rose-400"}>
                      {lot.net_unrealized_pnl_inr >= 0 ? "+" : ""}₹{lot.net_unrealized_pnl_inr.toLocaleString("en-IN")}
                    </span>
                    <span className="text-[10px] px-1.5 py-0.5 rounded bg-slate-800 text-cyan-300">
                      {lot.harvest_action}
                    </span>
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>
      )}

      {risk && (
        <div className="rounded-2xl border border-slate-800 bg-[#0b111e]/90 p-5 space-y-3">
          <div className="flex items-center gap-2 text-sm font-semibold text-slate-100">
            <ShieldAlert className="w-4 h-4 text-cyan-400" />
            <span>Portfolio Risk & Sector Concentration</span>
          </div>
          <div className="grid grid-cols-3 gap-2 text-center font-mono">
            <div className="p-2.5 rounded-xl bg-slate-900/80 border border-slate-800">
              <div className="text-[10px] text-slate-400">Portfolio Beta</div>
              <div className="text-base font-bold text-slate-100">{risk.weighted_beta.toFixed(2)}</div>
            </div>
            <div className="p-2.5 rounded-xl bg-slate-900/80 border border-slate-800">
              <div className="text-[10px] text-slate-400">HHI Concentration</div>
              <div className="text-base font-bold text-cyan-300">{risk.hhi_concentration.toFixed(3)}</div>
            </div>
            <div className="p-2.5 rounded-xl bg-slate-900/80 border border-slate-800">
              <div className="text-[10px] text-slate-400">Annualized Vol</div>
              <div className="text-base font-bold text-amber-300">
                {((risk.weighted_annual_vol || 0) * 100).toFixed(1)}%
              </div>
            </div>
          </div>
          <div className="space-y-1.5 pt-1">
            {Object.entries(risk.sector_weights)
              .sort((a, b) => b[1] - a[1])
              .slice(0, 5)
              .map(([sec, pct]) => (
                <div key={sec} className="space-y-0.5">
                  <div className="flex justify-between text-[11px] font-mono text-slate-300">
                    <span>{sec}</span>
                    <span>{pct.toFixed(1)}%</span>
                  </div>
                  <div className="h-1.5 rounded-full bg-slate-800 overflow-hidden">
                    <div className="h-full bg-cyan-500/80" style={{ width: `${Math.min(100, pct)}%` }} />
                  </div>
                </div>
              ))}
          </div>
        </div>
      )}
    </div>
  );
}
