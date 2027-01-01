/* 台股盤後戰情 — Service Worker (基礎離線快取)
 * 策略：
 * 1. /api/* 本機動態 API 一律直連網路，絕不快取。
 * 2. HTML 頁面與 data/*.json 採「網路優先（Network-First）」，離線時退回快取。
 * 3. 圖示、manifest 與 CDN 圖表資源採「快取優先並背景更新（Stale-While-Revalidate）」。
 */

const CACHE_NAME = "tw-market-pulse-v3.2";
const APP_SHELL = [
  "./",
  "./index.html",
  "./manifest.json",
  "./icon-192.png",
  "./icon-512.png",
  "./data/indices_history.json"
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then(async (cache) => {
      await Promise.allSettled(
        APP_SHELL.map((url) =>
          cache.add(new Request(url, { cache: "reload" })).catch(() => null)
        )
      );
    })
  );
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(
        keys
          .filter((key) => key !== CACHE_NAME)
          .map((key) => caches.delete(key))
      )
    )
  );
  self.clients.claim();
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;

  let url;
  try {
    url = new URL(req.url);
  } catch (_) {
    return;
  }

  // 本機 API 一律直連，避免干擾推播與即時更新
  if (url.pathname.startsWith("/api/")) return;

  const isSameOrigin = url.origin === self.location.origin;
  const isDataJson = isSameOrigin && url.pathname.includes("/data/") && url.pathname.endsWith(".json");
  const isNavigate = req.mode === "navigate" || (isSameOrigin && (url.pathname.endsWith("/") || url.pathname.endsWith("/index.html")));

  // HTML 與盤後 JSON：網路優先，確保連線時拿到最新數據；離線時退回快取
  if (isNavigate || isDataJson) {
    event.respondWith(
      fetch(req)
        .then((res) => {
          if (res && res.ok) {
            const copy = res.clone();
            caches.open(CACHE_NAME).then((cache) => cache.put(req, copy)).catch(() => null);
          }
          return res;
        })
        .catch(async () => {
          const cached = await caches.match(req);
          if (cached) return cached;
          if (isNavigate) {
            const shell = await caches.match("./index.html");
            if (shell) return shell;
          }
          return new Response("目前處於離線狀態且尚無快取資料", {
            status: 503,
            headers: { "Content-Type": "text/plain; charset=utf-8" }
          });
        })
    );
    return;
  }

  // 同源靜態資源（圖示、manifest）與允許的外部 CDN（Chart.js）：快取優先並背景更新
  const isAllowedCdn = url.hostname === "cdn.jsdelivr.net";
  if (isSameOrigin || isAllowedCdn) {
    event.respondWith(
      caches.match(req).then((cached) => {
        const networkFetch = fetch(req)
          .then((res) => {
            if (res && (res.ok || res.type === "opaque")) {
              const copy = res.clone();
              caches.open(CACHE_NAME).then((cache) => cache.put(req, copy)).catch(() => null);
            }
            return res;
          })
          .catch(() => cached);
        return cached || networkFetch;
      })
    );
  }
});
