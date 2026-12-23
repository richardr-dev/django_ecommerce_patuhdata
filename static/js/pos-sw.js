/* Keeps the selling screen on the tablet (served as /kasir/sw.js, scope /books/pos/). The network always comes first;
   the kept copy answers only when the server cannot be reached or is too slow. Nothing else is touched: receipts,
   the shift report and every POST go straight to the server. The sign-in page deletes the copy (pos/login.html). */
var CACHE = "pd-pos-1", PATIENCE = 5000, SELL = /^\/books\/pos\/\d+\/sell\/$/;
self.addEventListener("install", function () { self.skipWaiting(); });
self.addEventListener("activate", function (e) {
  e.waitUntil(caches.keys().then(function (names) {
    return Promise.all(names.filter(function (n) { return n.indexOf("pd-pos-") === 0 && n !== CACHE; }).map(function (n) { return caches.delete(n); }));
  }).then(function () { return self.clients.claim(); }));
});
self.addEventListener("fetch", function (e) {
  var req = e.request, url = new URL(req.url), here = url.origin === self.location.origin;
  if (req.method !== "GET") return;
  var page = here && req.mode === "navigate" && SELL.test(url.pathname);
  var file = (here && url.pathname.indexOf("/static/") === 0) || /^fonts\.(googleapis|gstatic)\.com$/.test(url.hostname);
  if (!page && !file) return;
  var key = page ? url.pathname : req.url;
  e.respondWith(caches.open(CACHE).then(function (cache) {
    return cache.match(key).then(function (kept) {
      var fresh = fetch(req).then(function (res) {
        if (page && res.type === "opaqueredirect") { cache.delete(key); return res; }    // signed out or shift closed
        if (page && res.status >= 500 && kept) return kept;
        if (res.ok || (file && res.type === "opaque")) cache.put(key, res.clone());
        return res;
      });
      if (!kept) return fresh;
      var late = new Promise(function (resolve) { setTimeout(function () { resolve(kept); }, PATIENCE); });
      return Promise.race([fresh.catch(function () { return kept; }), late]);
    });
  }));
});
