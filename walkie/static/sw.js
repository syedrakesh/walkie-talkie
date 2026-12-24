/* Minimal service worker for PWA installability on iPhone & Ubuntu */
self.addEventListener("install", (event) => {
  self.skipWaiting();
});

self.addEventListener("activate", (event) => {
  event.waitUntil(self.clients.claim());
});

self.addEventListener("fetch", (event) => {
  // Always go straight to the local LAN server; fallback only if offline
  event.respondWith(fetch(event.request));
});
