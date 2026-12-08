const CACHE_NAME = "claude-remote-v16";
const STATIC_ASSETS = [
  "./static/marked.min.js?v=20261022b",
  "./static/purify.min.js?v=20261022b",
  "./static/ui-theme.css?v=20261208e",
  "./static/ui-enhance.js?v=20261208e",
  "./static/file-viewer.js?v=20261208e",
  "./static/highlight.min.js",
  "./static/icon-192.png?v=20261207b",
  "./static/icon-512.png?v=20261207b",
  "./favicon.ico",
];

const OFFLINE_HTML =
  '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">' +
  '<meta name="viewport" content="width=device-width,initial-scale=1">' +
  '<title>Claude Code</title><style>' +
  'body{font-family:system-ui,-apple-system,sans-serif;background:#0f1115;color:#e8eaf0;' +
  'display:flex;align-items:center;justify-content:center;min-height:100dvh;margin:0;text-align:center;padding:24px;box-sizing:border-box}' +
  '@media(prefers-color-scheme:light){body{background:#f4f6fa;color:#1e293b}}' +
  '.btn{padding:10px 24px;border-radius:10px;border:0;background:#d97757;color:#fff;font-size:15px;font-weight:600;cursor:pointer}' +
  '.msg{line-height:1.6;margin:12px 0 20px;font-size:15px;opacity:.92}' +
  '</style></head><body><div>' +
  '<div style="font-size:44px">📡</div>' +
  '<p class="msg">无法连接到 Claude Code<br>请确认已连接 Tailscale 或本机服务已启动后重试</p>' +
  '<button class="btn" onclick="location.reload()">重新加载</button>' +
  '</div></body></html>';

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) =>
      Promise.all(STATIC_ASSETS.map((url) => cache.add(url).catch(() => {})))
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

async function staleWhileRevalidateStatic(req, event) {
  const cache = await caches.open(CACHE_NAME);
  const cached = await cache.match(req);
  const netPromise = fetch(req)
    .then((resp) => {
      if (resp && resp.ok) {
        cache.put(req, resp.clone()).catch(() => {});
      }
      return resp;
    })
    .catch(() => null);
  if (cached) {
    if (event && typeof event.waitUntil === "function") {
      event.waitUntil(netPromise);
    }
    return cached;
  }
  const fresh = await netPromise;
  return fresh || new Response("", { status: 504, statusText: "Gateway Timeout" });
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
  if (url.pathname.includes("/api/") || url.pathname.endsWith("/events") || accept.includes("text/event-stream")) {
    return;
  }

  if (req.mode === "navigate" || accept.includes("text/html")) {
    event.respondWith(
      fetch(req, { cache: "no-cache" }).catch(
        () =>
          new Response(OFFLINE_HTML, {
            status: 503,
            headers: { "Content-Type": "text/html; charset=utf-8" },
          })
      )
    );
    return;
  }

  if (
    url.pathname.includes("/static/") &&
    !url.pathname.endsWith("/sw.js") &&
    !url.pathname.endsWith("/manifest.webmanifest")
  ) {
    event.respondWith(staleWhileRevalidateStatic(req, event));
    return;
  }
});
