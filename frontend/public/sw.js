// MIL Service Worker v2 — Honest Multi-Tier Offline Shell + Web Push Handler
const SHELL_CACHE = "mil-app-shell-v2";
const STATIC_ASSET_CACHE = "mil-static-assets-v2";
const SHELL_ROUTES = [
  "/",
  "/portfolio",
  "/backtest",
  "/manifest.webmanifest",
  "/icons/icon-192x192.png",
  "/icons/icon-512x512.png",
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(SHELL_CACHE).then((cache) => cache.addAll(SHELL_ROUTES).catch(() => undefined))
  );
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  const keep = new Set([SHELL_CACHE, STATIC_ASSET_CACHE]);
  event.waitUntil(
    caches
      .keys()
      .then((names) => Promise.all(names.filter((n) => !keep.has(n)).map((n) => caches.delete(n))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return; // Never intercept POST/DELETE/PUT mutations

  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;

  // Never cache live market/portfolio/SSE API calls in SW (handled via L1/L2 SWR & IndexedDB)
  if (url.pathname.startsWith("/api/") || url.pathname.includes("/events/stream")) {
    return;
  }

  // Immutable hashed Next.js assets & fonts -> Stale-While-Revalidate
  if (
    url.pathname.startsWith("/_next/static/") ||
    req.destination === "font" ||
    req.destination === "image"
  ) {
    event.respondWith(
      caches.open(STATIC_ASSET_CACHE).then(async (cache) => {
        const cached = await cache.match(req);
        const networkPromise = fetch(req)
          .then((res) => {
            if (res && res.ok) cache.put(req, res.clone());
            return res;
          })
          .catch(() => cached);
        return cached || networkPromise;
      })
    );
    return;
  }

  // App Router navigations -> Network-First with route-aware cached shell fallback
  if (req.mode === "navigate") {
    event.respondWith(
      fetch(req)
        .then((res) => {
          if (res && res.ok) {
            const copy = res.clone();
            caches.open(SHELL_CACHE).then((c) => c.put(req, copy)).catch(() => {});
          }
          return res;
        })
        .catch(async () => {
          const exact = await caches.match(req);
          if (exact) return exact;
          if (url.pathname.startsWith("/portfolio")) {
            return (await caches.match("/portfolio")) || (await caches.match("/"));
          }
          if (url.pathname.startsWith("/backtest")) {
            return (await caches.match("/backtest")) || (await caches.match("/"));
          }
          return await caches.match("/");
        })
    );
  }
});

self.addEventListener("push", (event) => {
  let payload = { title: "MIL Quant Alert", body: "New market signal triggered.", url: "/" };
  try {
    if (event.data) {
      const text = event.data.text();
      payload = text.startsWith("{") ? { ...payload, ...JSON.parse(text) } : { ...payload, body: text };
    }
  } catch {
    // Keep safe defaults
  }

  event.waitUntil(
    self.registration.showNotification(payload.title, {
      body: payload.body,
      icon: "/icons/icon-192x192.png",
      badge: "/icons/badge-96x96.png",
      tag: payload.dedupe_key || payload.symbol || "mil-alert",
      data: {
        url: payload.url || (payload.symbol ? `/stocks/${encodeURIComponent(payload.symbol)}` : "/"),
      },
      actions: [
        { action: "inspect", title: "Inspect Symbol" },
        { action: "dismiss", title: "Dismiss" },
      ],
    })
  );
});

self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  if (event.action === "dismiss") return;
  const targetUrl = (event.notification.data && event.notification.data.url) || "/";
  event.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((clientsArr) => {
      for (const client of clientsArr) {
        if ("focus" in client) {
          client.focus();
          if ("navigate" in client) return client.navigate(targetUrl);
          return client;
        }
      }
      return self.clients.openWindow(targetUrl);
    })
  );
});
