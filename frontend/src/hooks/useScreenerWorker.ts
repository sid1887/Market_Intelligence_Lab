import { useDeferredValue, useEffect, useRef, useState } from "react";
import { loadOfflineScreenerSnapshot, saveOfflineScreenerSnapshot } from "@/lib/offlineStore";

export interface SortKey {
  column: string;
  direction: "asc" | "desc";
}

export type ScreenerRow = Record<string, unknown>;

export function useScreenerWorker(params: {
  rawCandidates: Array<ScreenerRow>;
  asOfDate: string;
  watchlist: string[];
  search: string;
  sectorFilter: string;
  capTierFilter: string;
  maxPrice: number | null;
  minRoe: number | null;
  above200SmaOnly: boolean;
  hideNoTrade: boolean;
  watchlistOnly: boolean;
  ticketSize: number;
  sorts: SortKey[];
}) {
  const workerRef = useRef<Worker | null>(null);
  const reqIdRef = useRef(0);
  const deferredSearch = useDeferredValue(params.search);
  const deferredMinRoe = useDeferredValue(params.minRoe);

  const [rows, setRows] = useState<Array<ScreenerRow>>([]);
  const [sectorCounts, setSectorCounts] = useState<Record<string, number>>({ ALL: 0 });
  const [capTierCounts, setCapTierCounts] = useState<Record<string, number>>({ ALL: 0 });
  const [workerReady, setWorkerReady] = useState(false);
  const [isOfflineFallback, setIsOfflineFallback] = useState(false);

  useEffect(() => {
    const w = new Worker(new URL("../workers/screener.worker.ts", import.meta.url), { type: "module" });
    workerRef.current = w;
    w.onmessage = (ev: MessageEvent) => {
      const msg = ev.data;
      if (msg.type === "UNIVERSE_READY") {
        setWorkerReady(true);
      } else if (msg.type === "QUERY_RESULT" && msg.requestId === reqIdRef.current) {
        setRows(msg.rows);
        setSectorCounts(msg.sectorCounts);
        setCapTierCounts(msg.capTierCounts);
      }
    };
    return () => {
      w.terminate();
      workerRef.current = null;
    };
  }, []);

  useEffect(() => {
    const w = workerRef.current;
    if (!w) return;
    if (params.rawCandidates.length > 0) {
      w.postMessage({ type: "SET_UNIVERSE", rows: params.rawCandidates });
      setIsOfflineFallback(false);
      if (params.rawCandidates.length >= 200) {
        void saveOfflineScreenerSnapshot({
          syncedAtIso: new Date().toISOString(),
          asOfDate: params.asOfDate,
          candidates: params.rawCandidates,
          watchlist: params.watchlist,
        });
      }
    } else if (typeof navigator !== "undefined" && !navigator.onLine) {
      void loadOfflineScreenerSnapshot().then((snap) => {
        if (snap?.candidates?.length) {
          w.postMessage({ type: "SET_UNIVERSE", rows: snap.candidates });
          setIsOfflineFallback(true);
        }
      });
    }
  }, [params.rawCandidates, params.asOfDate, params.watchlist]);

  useEffect(() => {
    const w = workerRef.current;
    if (!w || !workerReady) return;
    const reqId = ++reqIdRef.current;
    w.postMessage({
      type: "QUERY",
      query: {
        requestId: reqId,
        search: deferredSearch,
        sectorFilter: params.sectorFilter,
        capTierFilter: params.capTierFilter,
        maxPrice: params.maxPrice,
        minRoe: deferredMinRoe,
        above200SmaOnly: params.above200SmaOnly,
        hideNoTrade: params.hideNoTrade,
        watchlistOnly: params.watchlistOnly,
        ticketSize: params.ticketSize,
        sorts: params.sorts,
      },
    });
  }, [
    workerReady,
    deferredSearch,
    deferredMinRoe,
    params.sectorFilter,
    params.capTierFilter,
    params.maxPrice,
    params.above200SmaOnly,
    params.hideNoTrade,
    params.watchlistOnly,
    params.ticketSize,
    params.sorts,
  ]);

  return { rows, sectorCounts, capTierCounts, isOfflineFallback };
}
