/* Standard Plans Linker: the service worker that lets the page open without internet.
 *
 * It keeps a copy of the page's own files (the page, the worker, the program's
 * Python files, the icons) and of the fonts.  The page's own files are always
 * fetched fresh when there's a connection, so updates arrive by themselves;
 * the saved copy is used only when there's none.  The PDF engine itself (from
 * jsDelivr) is saved by worker.js, not here.
 */
"use strict";

const SITE_CACHE = "spl-site-2026-12-11a";      // change this whenever the page's files change
const FONT_CACHE = "spl-fonts-1";
const PY = ["init", "util", "scan", "book", "contract", "callouts", "plan", "build", "check", "pipeline", "web"];
const SHELL = ["./", "index.html", "worker.js", "manifest.json", "icon-180.png", "icon-192.png", "icon-512.png", "icon-maskable-512.png"]
  .concat(PY.map((n) => `py/stdplans_linker/${n}.py`));

self.addEventListener("install", (event) => {
  event.waitUntil((async () => {
    const cache = await caches.open(SITE_CACHE);
    await cache.addAll(SHELL.map((u) => new Request(u, { cache: "reload" })));
    await self.skipWaiting();
  })());
});

self.addEventListener("activate", (event) => {
  event.waitUntil((async () => {
    for (const key of await caches.keys()) {
      if (key.startsWith("spl-site-") && key !== SITE_CACHE) await caches.delete(key);
    }
    await self.clients.claim();
  })());
});

self.addEventListener("fetch", (event) => {
  const req = event.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin === self.location.origin) {
    event.respondWith(networkFirst(req));
  } else if (url.hostname === "fonts.googleapis.com" || url.hostname === "fonts.gstatic.com") {
    event.respondWith(cacheFirst(req, FONT_CACHE));
  }
  // Anything else (the PDF engine on jsDelivr) goes to the network as usual: worker.js saves it.
});

function timeout(ms) {
  return new Promise((_, reject) => setTimeout(() => reject(new Error("timeout")), ms));
}

async function networkFirst(req) {
  const cache = await caches.open(SITE_CACHE);
  try {
    // A weak connection shouldn't keep the page waiting: after 6 s, use the saved copy.
    const res = await Promise.race([fetch(req), timeout(6000)]);
    if (res.ok && res.type === "basic") cache.put(req, res.clone()).catch(() => {});
    return res;
  } catch (err) {
    const hit = (await cache.match(req, { ignoreSearch: true })) ||
                (req.mode === "navigate" ? await cache.match("index.html") : undefined);
    if (hit) return hit;
    throw err;
  }
}

async function cacheFirst(req, name) {
  const cache = await caches.open(name);
  const hit = await cache.match(req);
  if (hit) return hit;
  const res = await fetch(req);
  if (res.ok || res.type === "opaque") cache.put(req, res.clone()).catch(() => {});
  return res;
}
