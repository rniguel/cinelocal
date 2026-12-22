// CineLocal Service Worker - Fast Revalidation (ETag / 304) & Zero Media Interference
const CACHE_NAME = 'cinelocal-perf-v7';

self.addEventListener('install', (event) => {
  self.skipWaiting();
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then(keys => Promise.all(keys.map(k => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;

  let url;
  try {
    url = new URL(req.url);
  } catch (e) {
    return;
  }

  if (url.origin !== self.location.origin) return;

  const p = url.pathname.toLowerCase();
  if (
    p.startsWith('/api/') ||
    p.startsWith('/webtorrent/') ||
    p.startsWith('/media/') ||
    /\.(?:jpg|jpeg|png|webp|ico|svg|gif|mp4|mkv|avi|webm|ts|m3u8)$/i.test(p)
  ) {
    return;
  }

  event.respondWith(
    fetch(req, { cache: 'no-cache' }).catch(() => caches.match(req))
  );
});

