"use client";

import React, { useEffect, useState, useCallback } from "react";
import { Bookmark, Bell, Plus, Play, CheckCircle2 } from "lucide-react";
import { apiFetch } from "@/lib/api";

interface ScreenerPreset {
  preset_id: string;
  name: string;
  description?: string;
  predicate_ast_json: string;
}

interface OutboxItem {
  event_id: string;
  symbol: string;
  payload_json: string;
  created_at: string;
}

export interface ScreenerPresetsAndAlertsBarProps {
  currentFilters: {
    minRoe: number | null;
    maxPrice: number | null;
    above200SmaOnly: boolean;
    sectorFilter: string;
  };
  onApplyPreset: (ast: Record<string, unknown>) => void;
}

export default function ScreenerPresetsAndAlertsBar({
  currentFilters,
  onApplyPreset,
}: ScreenerPresetsAndAlertsBarProps) {
  const [presets, setPresets] = useState<ScreenerPreset[]>([]);
  const [outbox, setOutbox] = useState<OutboxItem[]>([]);
  const [showAlerts, setShowAlerts] = useState(false);
  const [savingPreset, setSavingPreset] = useState(false);
  const [presetMsg, setPresetMsg] = useState<string | null>(null);
  const [ruleSym, setRuleSym] = useState("RELIANCE");
  const [ruleRoe, setRuleRoe] = useState("15");

  const loadData = useCallback(async () => {
    try {
      const [pRes, oRes] = await Promise.allSettled([
        apiFetch<{ presets: ScreenerPreset[] }>("/api/v1/screener/presets", { useCache: false }),
        apiFetch<{ notifications: OutboxItem[] }>("/api/v1/alerts/outbox?limit=10", { useCache: false }),
      ]);
      if (pRes.status === "fulfilled" && Array.isArray(pRes.value?.presets)) {
        setPresets(pRes.value.presets);
      }
      if (oRes.status === "fulfilled" && Array.isArray(oRes.value?.notifications)) {
        setOutbox(oRes.value.notifications);
      }
    } catch {
      // Non-fatal
    }
  }, []);

  useEffect(() => {
    void loadData();
  }, [loadData]);

  const handleSavePreset = async () => {
    const name = window.prompt("Save screener preset as:", "Quality Compounders");
    if (!name) return;
    setSavingPreset(true);
    try {
      const clauses: Array<Record<string, unknown>> = [];
      if (currentFilters.minRoe !== null) {
        clauses.push({ field: "roe_pct", op: ">=", value: currentFilters.minRoe });
      }
      if (currentFilters.maxPrice !== null) {
        clauses.push({ field: "close", op: "<=", value: currentFilters.maxPrice });
      }
      const ast = clauses.length > 0 ? { and: clauses } : { field: "roe_pct", op: ">=", value: 12 };
      await apiFetch("/api/v1/screener/presets", {
        method: "POST",
        body: JSON.stringify({
          name,
          description: `Sector=${currentFilters.sectorFilter}, SMA200=${currentFilters.above200SmaOnly}`,
          predicate_ast: ast,
        }),
      });
      setPresetMsg(`Saved "${name}"`);
      setTimeout(() => setPresetMsg(null), 2500);
      await loadData();
    } catch {
      setPresetMsg("Auth required to save preset");
      setTimeout(() => setPresetMsg(null), 2500);
    } finally {
      setSavingPreset(false);
    }
  };

  const handleCreateAndEvalAlert = async () => {
    try {
      await apiFetch("/api/v1/alerts/rules", {
        method: "POST",
        body: JSON.stringify({
          symbol: ruleSym.trim().toUpperCase(),
          rule_name: `ROE >= ${ruleRoe}%`,
          condition: { field: "roe_pct", op: ">=", value: Number(ruleRoe) || 15 },
          cooldown_minutes: 60,
        }),
      });
      await apiFetch("/api/v1/alerts/evaluate", { method: "POST" });
      await loadData();
    } catch {
      // ignore
    }
  };

  return (
    <div className="px-3 py-1.5 border-b border-white/[0.06] bg-slate-950/60 flex flex-wrap items-center gap-2 text-[11px]">
      <div className="flex items-center gap-1.5 text-slate-400 font-mono">
        <Bookmark className="w-3.5 h-3.5 text-cyan-400" />
        <span>Presets:</span>
      </div>
      {presets.slice(0, 4).map((p) => (
        <button
          key={p.preset_id}
          onClick={() => {
            try {
              onApplyPreset(JSON.parse(p.predicate_ast_json));
            } catch {}
          }}
          className="px-2 py-0.5 rounded bg-slate-900 border border-slate-700/70 text-slate-300 hover:border-cyan-500/50 hover:text-cyan-300 transition-colors"
        >
          {p.name}
        </button>
      ))}
      <button
        onClick={handleSavePreset}
        disabled={savingPreset}
        className="flex items-center gap-1 px-2 py-0.5 rounded bg-cyan-950/40 border border-cyan-500/30 text-cyan-300 hover:bg-cyan-900/50 transition-colors"
      >
        <Plus className="w-3 h-3" />
        <span>{savingPreset ? "Saving..." : "Save Preset"}</span>
      </button>
      {presetMsg && (
        <span className="flex items-center gap-1 text-emerald-400 font-mono">
          <CheckCircle2 className="w-3 h-3" />
          {presetMsg}
        </span>
      )}

      <div className="ml-auto relative">
        <button
          onClick={() => setShowAlerts((v) => !v)}
          className="flex items-center gap-1.5 px-2.5 py-0.5 rounded bg-slate-900 border border-slate-700/70 text-slate-300 hover:border-amber-500/40 transition-colors font-mono"
        >
          <Bell className="w-3 h-3 text-amber-400" />
          <span>Alerts ({outbox.length})</span>
        </button>

        {showAlerts && (
          <div className="absolute right-0 mt-1.5 w-80 rounded-xl border border-slate-700 bg-[#0b111e] shadow-2xl p-3 z-50 space-y-2.5">
            <div className="flex items-center justify-between text-xs font-semibold text-slate-200">
              <span>Watchlist Alert Rules</span>
              <button
                onClick={handleCreateAndEvalAlert}
                className="flex items-center gap-1 px-2 py-0.5 rounded bg-emerald-500/15 border border-emerald-500/30 text-emerald-300 text-[10px]"
              >
                <Play className="w-2.5 h-2.5" /> Add & Eval
              </button>
            </div>
            <div className="grid grid-cols-2 gap-1.5">
              <input
                value={ruleSym}
                onChange={(e) => setRuleSym(e.target.value)}
                placeholder="Symbol"
                className="px-2 py-1 rounded bg-slate-900 border border-slate-700 text-slate-200 text-xs font-mono"
              />
              <input
                value={ruleRoe}
                onChange={(e) => setRuleRoe(e.target.value)}
                placeholder="Min ROE %"
                className="px-2 py-1 rounded bg-slate-900 border border-slate-700 text-slate-200 text-xs font-mono"
              />
            </div>
            <div className="max-h-40 overflow-y-auto space-y-1">
              {outbox.length === 0 ? (
                <p className="text-[11px] text-slate-400">No triggered alerts yet.</p>
              ) : (
                outbox.map((item) => {
                  let title = item.symbol;
                  try {
                    title = JSON.parse(item.payload_json).title || item.symbol;
                  } catch {}
                  return (
                    <div
                      key={item.event_id}
                      className="p-1.5 rounded bg-slate-900/90 border border-slate-800 text-[11px] text-slate-300"
                    >
                      <div className="font-semibold text-amber-300">{title}</div>
                      <div className="text-[10px] text-slate-500 font-mono">{item.created_at.slice(0, 16)}</div>
                    </div>
                  );
                })
              )}
            </div>
          </div>
        )}
      </div>
    </div>
  );
}
