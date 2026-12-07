const CACHE_NAME = "claude-remote-v2";
const CORE_ASSETS = [
  "./",
  "./static/marked.min.js?v=20261022b",
  "./static/purify.min.js?v=20261022b",
  "./static/highlight.min.js",
  "./static/manifest.webmanifest",
  "./static/icon-192.png",
  "./static/icon-512.png",
];

async function cacheAssetSafe(cache, url) {
  try {
    const res = await fetch(url, { cache: "no-cache" });
    if (res && res.ok) {
      await cache.put(url, res.clone());
    }
  } catch (_) {}
}

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) =>
      Promise.all(CORE_ASSETS.map((u) => cacheAssetSafe(cache, u)))
    ).then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k)))
    ).then(() => self.clients.claim())
  );
});

async function networkFirstHtml(req) {
  const cache = await caches.open(CACHE_NAME);
  try {
    const res = await fetch(req);
    if (res && res.ok) {
      cache.put(req, res.clone()).catch(() => {});
    }
    return res;
  } catch (_) {
    const cached = (await cache.match(req)) || (await cache.match("./"));
    return cached || new Response("离线模式：无法连接服务器", {
      status: 503,
      headers: { "Content-Type": "text/plain; charset=utf-8" },
    });
  }
}

async function staleWhileRevalidateStatic(req) {
  const cache = await caches.open(CACHE_NAME);
  const cached = (await cache.match(req)) || (await cache.match(req, { ignoreSearch: true }));
  const netPromise = fetch(req).then((res) => {
    if (res && res.ok) {
      cache.put(req, res.clone()).catch(() => {});
    }
    return res;
  }).catch(() => null);

  if (cached) {
    return cached;
  }
  const netRes = await netPromise;
  return netRes || new Response("", { status: 504, statusText: "Offline" });
}

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;
  let url;
  try {
    url = new URL(req.url);
  } catch (_) {
    return;
  }
  if (url.origin !== self.location.origin) return;
  const accept = req.headers.get("accept") || "";
  if (
    url.pathname.includes("/api/") ||
    url.pathname.endsWith("/events") ||
    accept.includes("text/event-stream")
  ) {
    return;
  }

  if (
    req.mode === "navigate" ||
    accept.includes("text/html") ||
    url.pathname.endsWith("/") ||
    url.pathname.endsWith("/index.html") ||
    url.pathname.endsWith("/manifest.webmanifest") ||
    url.pathname.endsWith("/sw.js")
  ) {
    event.respondWith(networkFirstHtml(req));
    return;
  }

  if (url.pathname.includes("/static/")) {
    event.respondWith(staleWhileRevalidateStatic(req));
    return;
  }

  event.respondWith(networkFirstHtml(req));
});
