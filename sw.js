// Minimal service worker: it exists so the app can be installed as a standalone app.
// It deliberately caches nothing - the library and the videos change all the time,
// and a stale cached app.js after a deploy is worse than a few extra requests.
self.addEventListener('install', () => { self.skipWaiting(); });
self.addEventListener('activate', (event) => { event.waitUntil(self.clients.claim()); });

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;
  let url;
  try { url = new URL(req.url); } catch (e) { return; }
  if (url.origin !== self.location.origin) return;
  if (/^\/(api|f|d|t|zip|thumb)\//.test(url.pathname)) return;
  event.respondWith(fetch(req));
});
