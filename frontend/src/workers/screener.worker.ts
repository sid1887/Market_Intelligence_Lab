import { computeTicketFriction, TicketSize } from "@/lib/friction";

export type PredicateNode =
  | { and: PredicateNode[] }
  | { or: PredicateNode[] }
  | { not: PredicateNode }
  | { field: string; op: ">" | ">=" | "<" | "<=" | "=="; value: number | string };

export function evaluatePredicateAst(row: Record<string, unknown>, node: PredicateNode | null | undefined): boolean {
  if (!node) return true;
  if ("and" in node) return node.and.every((c) => evaluatePredicateAst(row, c));
  if ("or" in node) return node.or.some((c) => evaluatePredicateAst(row, c));
  if ("not" in node) return !evaluatePredicateAst(row, node.not);
  const raw = row[node.field];
  if (raw === null || raw === undefined) return false;
  const num = Number(raw);
  const tgt = Number(node.value);
  if (!Number.isNaN(num) && !Number.isNaN(tgt)) {
    if (node.op === ">") return num > tgt;
    if (node.op === ">=") return num >= tgt;
    if (node.op === "<") return num < tgt;
    if (node.op === "<=") return num <= tgt;
    return Math.abs(num - tgt) < 1e-9;
  }
  return node.op === "==" && String(raw).toLowerCase() === String(node.value).toLowerCase();
}

export interface ScreenerWorkerQuery {
  requestId: number;
  search: string;
  sectorFilter: string;
  capTierFilter: string;
  maxPrice: number | null;
  minRoe: number | null;
  above200SmaOnly: boolean;
  hideNoTrade: boolean;
  watchlistOnly: boolean;
  ticketSize: number;
  predicateAst?: PredicateNode | null;
  sorts: Array<{ column: string; direction: "asc" | "desc" }>;
}

function normalizeSector(raw: unknown): string {
  const s = String(raw || "Unclassified").trim();
  if (!s || s.toLowerCase() === "unknown" || s.toLowerCase() === "none") return "Unclassified";
  return s;
}

type RawScreenerRow = Record<string, unknown>;
type IndexedScreenerRow = RawScreenerRow & {
  symbol?: string;
  company_name?: string;
  sector?: string;
  industry?: string;
  is_watchlist?: unknown;
  roe_pct?: number | null;
  close?: number | null;
  sma_200?: number | null;
  sebi_cap_tier?: string;
  cap_tier?: string;
  _searchBlob: string;
  _sectorNorm: string;
};

let indexedUniverse: IndexedScreenerRow[] = [];

self.onmessage = (ev: MessageEvent) => {
  const msg = ev.data as {
    type: string;
    rows?: RawScreenerRow[];
    query?: ScreenerWorkerQuery;
    astA?: PredicateNode;
    astB?: PredicateNode;
    requestId?: number;
  };
  if (msg.type === "COMPARE_AST" && msg.astA && msg.astB) {
    const setA = new Set<string>();
    const setB = new Set<string>();
    for (const r of indexedUniverse) {
      const sym = String(r.symbol || "");
      if (!sym) continue;
      if (evaluatePredicateAst(r, msg.astA)) setA.add(sym);
      if (evaluatePredicateAst(r, msg.astB)) setB.add(sym);
    }
    const overlap = Array.from(setA).filter((s) => setB.has(s));
    const onlyA = Array.from(setA).filter((s) => !setB.has(s));
    const onlyB = Array.from(setB).filter((s) => !setA.has(s));
    const unionCount = new Set([...Array.from(setA), ...Array.from(setB)]).size;
    self.postMessage({
      type: "COMPARE_AST_RESULT",
      requestId: msg.requestId,
      countA: setA.size,
      countB: setB.size,
      overlapCount: overlap.length,
      jaccardPct: unionCount > 0 ? Math.round((overlap.length / unionCount) * 1000) / 10 : 0,
      overlapSymbols: overlap,
      onlyA,
      onlyB,
    });
    return;
  }
  if (msg.type === "SET_UNIVERSE") {
    indexedUniverse = (msg.rows || []).map((r: RawScreenerRow) => ({
      ...r,
      _searchBlob: `${String(r.symbol || "")} ${String(r.company_name || "")} ${String(r.sector || "")} ${String(r.industry || "")}`.toLowerCase(),
      _sectorNorm: normalizeSector(r.sector),
    }));
    self.postMessage({ type: "UNIVERSE_READY", total: indexedUniverse.length });
    return;
  }

  if (msg.type === "QUERY" && msg.query) {
    const q: ScreenerWorkerQuery = msg.query;
    const t0 = performance.now();
    const qLower = q.search.trim().toLowerCase();

    const matched: Array<IndexedScreenerRow & { _friction: ReturnType<typeof computeTicketFriction> }> = [];
    const sectorCounts: Record<string, number> = { ALL: 0 };
    const capTierCounts: Record<string, number> = { ALL: 0, LARGE: 0, MID: 0, SMALL: 0 };

    for (let i = 0; i < indexedUniverse.length; i++) {
      const row = indexedUniverse[i];
      if (q.watchlistOnly && !row.is_watchlist) continue;
      if (qLower && !row._searchBlob.includes(qLower)) continue;
      if (q.minRoe !== null && (row.roe_pct === null || row.roe_pct === undefined || row.roe_pct < q.minRoe)) {
        continue;
      }
      if (q.maxPrice !== null && (row.close === null || row.close === undefined || row.close > q.maxPrice)) {
        continue;
      }
      if (q.above200SmaOnly && !(row.close && row.sma_200 && row.close > row.sma_200)) continue;
      if (q.predicateAst && !evaluatePredicateAst(row, q.predicateAst)) continue;

      const friction = computeTicketFriction(Number(row.close || 0), (q.ticketSize || 5000) as TicketSize);
      if (q.hideNoTrade && !friction.isExecutable) continue;

      sectorCounts.ALL += 1;
      sectorCounts[row._sectorNorm] = (sectorCounts[row._sectorNorm] || 0) + 1;
      const capKey = String(row.sebi_cap_tier || row.cap_tier || "SMALL").toUpperCase();
      capTierCounts.ALL += 1;
      if (capKey in capTierCounts) capTierCounts[capKey] += 1;

      if (q.sectorFilter !== "ALL" && row._sectorNorm !== q.sectorFilter) continue;
      if (q.capTierFilter !== "ALL" && capKey !== q.capTierFilter) continue;

      matched.push({ ...row, _friction: friction });
    }

    if (q.sorts.length > 0) {
      matched.sort((a, b) => {
        for (const s of q.sorts) {
          const rawA = a[s.column];
          const rawB = b[s.column];
          const av = typeof rawA === "number" || typeof rawA === "string" ? rawA : (s.direction === "asc" ? Infinity : -Infinity);
          const bv = typeof rawB === "number" || typeof rawB === "string" ? rawB : (s.direction === "asc" ? Infinity : -Infinity);
          if (av !== bv) return s.direction === "asc" ? (av < bv ? -1 : 1) : av > bv ? -1 : 1;
        }
        return String(a.symbol || "") < String(b.symbol || "") ? -1 : 1;
      });
    }

    self.postMessage({
      type: "QUERY_RESULT",
      requestId: q.requestId,
      rows: matched,
      sectorCounts,
      capTierCounts,
      computeMs: Math.round((performance.now() - t0) * 100) / 100,
    });
  }
};
