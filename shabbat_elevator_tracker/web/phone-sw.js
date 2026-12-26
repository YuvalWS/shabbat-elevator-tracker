// Phone mode only (registered by phone.js): keeps the page, Python and the tracker in a
// cache so the phone can reload them without the internet (a reload on Shabbat must work).
// This site's files: the network first, the cache when offline. Pyodide's versioned files
// never change: the cache first.

const CACHE = "tracker-phone-v1";
const PINNED = "cdn.jsdelivr.net";

self.addEventListener("install", () => self.skipWaiting());
self.addEventListener("activate", (e) => e.waitUntil(self.clients.claim()));

self.addEventListener("fetch", (e) => {
  const req = e.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin === location.origin && url.pathname.includes("/api/v1/")) return;
  if (url.hostname === PINNED) e.respondWith(cacheFirst(req));
  else if (url.origin === location.origin) e.respondWith(networkFirst(req));
});

async function cacheFirst(req) {
  const c = await caches.open(CACHE);
  const hit = await c.match(req);
  if (hit) return hit;
  const r = await fetch(req);
  if (r.ok) c.put(req, r.clone());
  return r;
}

async function networkFirst(req) {
  const c = await caches.open(CACHE);
  try {
    // past the browser's own cache (GitHub Pages allows it 10 minutes), so an opened app is the
    // newest version; a page load cannot be re-made with other options, so by its address
    const r = req.mode === "navigate" ? await fetch(req.url, { cache: "no-cache" })
      : await fetch(req, req.cache === "default" ? { cache: "no-cache" } : {});
    if (r.ok) c.put(req, r.clone());
    return r;
  } catch (err) {
    const hit = (await c.match(req)) || (await c.match(req, { ignoreSearch: true }));
    if (hit) return hit;
    throw err;
  }
}
