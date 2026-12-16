export interface OfflineScreenerSnapshot {
  key: "latest";
  syncedAtIso: string;
  asOfDate: string;
  candidates: Array<Record<string, unknown>>;
  watchlist: string[];
}

const DB_NAME = "mil_offline_store_v2";
const STORE_NAME = "snapshots";

function openDb(): Promise<IDBDatabase> {
  return new Promise((resolve, reject) => {
    const req = indexedDB.open(DB_NAME, 1);
    req.onupgradeneeded = () => {
      const db = req.result;
      if (!db.objectStoreNames.contains(STORE_NAME)) {
        db.createObjectStore(STORE_NAME, { keyPath: "key" });
      }
    };
    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error);
  });
}

export async function saveOfflineScreenerSnapshot(
  snapshot: Omit<OfflineScreenerSnapshot, "key">
): Promise<void> {
  if (typeof indexedDB === "undefined") return;
  const db = await openDb();
  return new Promise((resolve, reject) => {
    const tx = db.transaction(STORE_NAME, "readwrite");
    tx.objectStore(STORE_NAME).put({ key: "latest", ...snapshot });
    tx.oncomplete = () => {
      db.close();
      resolve();
    };
    tx.onerror = () => {
      db.close();
      reject(tx.error);
    };
  });
}

export async function loadOfflineScreenerSnapshot(): Promise<OfflineScreenerSnapshot | null> {
  if (typeof indexedDB === "undefined") return null;
  try {
    const db = await openDb();
    return await new Promise((resolve, reject) => {
      const tx = db.transaction(STORE_NAME, "readonly");
      const req = tx.objectStore(STORE_NAME).get("latest");
      req.onsuccess = () => {
        db.close();
        resolve((req.result as OfflineScreenerSnapshot) || null);
      };
      req.onerror = () => {
        db.close();
        reject(req.error);
      };
    });
  } catch {
    return null;
  }
}

export function attachSwUpdateListeners(
  reg: Pick<ServiceWorkerRegistration, "addEventListener" | "installing">,
  swContainer: Pick<ServiceWorkerContainer, "controller"> | undefined = typeof navigator !== "undefined" ? navigator.serviceWorker : undefined,
  targetWindow: Pick<Window, "dispatchEvent"> | undefined = typeof window !== "undefined" ? window : undefined
): void {
  reg.addEventListener("updatefound", () => {
    const installing = reg.installing;
    if (!installing) return;
    installing.addEventListener("statechange", () => {
      if (installing.state === "installed" && swContainer?.controller && targetWindow) {
        targetWindow.dispatchEvent(new CustomEvent("mil:sw-updated"));
      }
    });
  });
}

export function registerServiceWorkerSafely(): void {
  if (typeof window === "undefined" || !("serviceWorker" in navigator)) return;
  window.addEventListener(
    "load",
    () => {
      navigator.serviceWorker
        .register("/sw.js", { scope: "/" })
        .then((reg) => attachSwUpdateListeners(reg))
        .catch(() => {
          // Non-fatal in private browsing / localhost self-signed setups
        });
    },
    { once: true }
  );
}
