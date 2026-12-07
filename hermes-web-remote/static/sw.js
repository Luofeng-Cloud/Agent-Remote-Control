const CACHE_NAME = "hermes-remote-v2";
const PRECACHE_ASSETS = [
  "./",
  "./static/marked.min.js?v=20261022b",
  "./static/purify.min.js?v=20261022b",
  "./static/icon-192.png",
  "./static/icon-512.png",
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) =>
      Promise.all(PRECACHE_ASSETS.map((url) => cache.add(url).catch(() => {})))
    ).then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

async function networkFirst(req) {
  try {
    const resp = await fetch(req);
    if (resp && resp.ok) {
      const cache = await caches.open(CACHE_NAME);
      cache.put(req, resp.clone()).catch(() => {});
    }
    return resp;
  } catch (_) {
    const cached = await caches.match(req);
    if (cached) return cached;
    if (req.mode === "navigate") {
      const shell = await caches.match("./");
      if (shell) return shell;
    }
    return new Response("Offline", {
      status: 503,
      statusText: "Service Unavailable",
      headers: { "Content-Type": "text/plain; charset=utf-8" },
    });
  }
}

async function cacheFirstStatic(req) {
  const cached = await caches.match(req);
  if (cached) return cached;
  try {
    const resp = await fetch(req);
    if (resp && resp.ok) {
      const cache = await caches.open(CACHE_NAME);
      cache.put(req, resp.clone()).catch(() => {});
    }
    return resp;
  } catch (_) {
    const fallback = await caches.match(req, { ignoreSearch: true });
    if (fallback) return fallback;
    return new Response("", { status: 504, statusText: "Gateway Timeout" });
  }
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
  if (url.pathname.includes("/api/") || url.pathname.endsWith("/events")) return;

  const accept = req.headers.get("accept") || "";
  if (
    req.mode === "navigate" ||
    url.pathname.endsWith("/") ||
    url.pathname.endsWith(".html") ||
    accept.includes("text/html")
  ) {
    event.respondWith(networkFirst(req));
    return;
  }

  if (
    url.pathname.includes("/static/") &&
    !url.pathname.endsWith("/sw.js") &&
    !url.pathname.endsWith("/manifest.webmanifest")
  ) {
    event.respondWith(cacheFirstStatic(req));
    return;
  }

  event.respondWith(networkFirst(req));
});
