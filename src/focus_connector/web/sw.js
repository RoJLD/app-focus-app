// SPDX-License-Identifier: PolyForm-Noncommercial-1.0.0
// Service Worker PWA (cache statique + repli hors ligne). Les appels au connecteur (./api/…) ne passent
// jamais par le cache : hors ligne, la page garde ses tâches et sa file d'envoi dans IndexedDB.

const CACHE_NAME = "focus-v1-cache-v1.4";
const STATIC_ASSETS = ["./", "./manifest.json", "./ui/look.js", "./look.css", "./look.json", "./fonts/sora-700.woff2"];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(STATIC_ASSETS)).then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k)))
    ).then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  if (event.request.method !== "GET") return;
  const url = new URL(event.request.url);
  if (url.pathname.startsWith("/api/")) return;
  // Le réseau d'abord, pour qu'une nouvelle version de la page arrive ; le cache si le connecteur est arrêté.
  event.respondWith(
    fetch(event.request)
      .then((res) => {
        const copy = res.clone();
        caches.open(CACHE_NAME).then((cache) => cache.put(event.request, copy)).catch(() => {});
        return res;
      })
      .catch(() => caches.match(event.request).then((cached) => cached || caches.match("./")))
  );
});
