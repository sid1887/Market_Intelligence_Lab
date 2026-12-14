/**
 * Lightweight IndexedDB persistence for the MIL Screener snapshot (Phase 6 Sprint 6A).
 * Enables instant offline fallback when the network or backend is unreachable.
 */

const DB_NAME = "mil-offline-cache";
const DB_VERSION = 1;
const STORE_NAME = "screenerSnapshots";

export interface OfflineScreenerSnapshot<T = unknown> {
  key: string;
  as_of_date?: string;
  cached_at: string;
  results: T[];
}

function openCacheDb(): Promise<IDBDatabase | null> {
  if (typeof window === "undefined" || !("indexedDB" in window)) {
    return Promise.resolve(null);
  }
  return new Promise((resolve) => {
    try {
      const req = window.indexedDB.open(DB_NAME, DB_VERSION);
      req.onupgradeneeded = () => {
        const db = req.result;
        if (!db.objectStoreNames.contains(STORE_NAME)) {
          db.createObjectStore(STORE_NAME, { keyPath: "key" });
        }
      };
      req.onsuccess = () => resolve(req.result);
      req.onerror = () => resolve(null);
    } catch {
      resolve(null);
    }
  });
}

export async function saveOfflineScreenerSnapshot<T>(
  screenMode: string,
  payload: { as_of_date?: string; results: T[] }
): Promise<void> {
  if (!payload.results || payload.results.length === 0) return;
  const db = await openCacheDb();
  if (!db) return;
  try {
    await new Promise<void>((resolve) => {
      const tx = db.transaction(STORE_NAME, "readwrite");
      const store = tx.objectStore(STORE_NAME);
      store.put({
        key: `screener:${screenMode}`,
        as_of_date: payload.as_of_date,
        cached_at: new Date().toISOString(),
        results: payload.results,
      });
      tx.oncomplete = () => resolve();
      tx.onerror = () => resolve();
    });
  } catch {
    // Ignore storage quota or private-mode errors
  } finally {
    db.close();
  }
}

export async function readOfflineScreenerSnapshot<T>(
  screenMode: string
): Promise<OfflineScreenerSnapshot<T> | null> {
  const db = await openCacheDb();
  if (!db) return null;
  try {
    return await new Promise<OfflineScreenerSnapshot<T> | null>((resolve) => {
      const tx = db.transaction(STORE_NAME, "readonly");
      const store = tx.objectStore(STORE_NAME);
      const req = store.get(`screener:${screenMode}`);
      req.onsuccess = () => resolve((req.result as OfflineScreenerSnapshot<T>) || null);
      req.onerror = () => resolve(null);
    });
  } catch {
    return null;
  } finally {
    db.close();
  }
}
