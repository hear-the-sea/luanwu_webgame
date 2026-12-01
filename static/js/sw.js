"use strict";

const STATIC_IMAGE_CACHE = "webgame-img-static-v1";
const MEDIA_IMAGE_CACHE = "webgame-img-media-v1";
const ACTIVE_CACHES = new Set([STATIC_IMAGE_CACHE, MEDIA_IMAGE_CACHE]);

const MAX_STATIC_ENTRIES = 400;
const MAX_MEDIA_ENTRIES = 500;

const IMAGE_PATH_PREFIXES = [
  "/static/images/",
  "/static/items/",
  "/static/buildings/",
  "/static/season-assets/",
  "/static/season-troops/",
  "/media/",
];
const IMAGE_EXTENSION_RE = /\.(webp|png|jpe?g|gif|svg|avif)$/i;
const HASHED_STATIC_IMAGE_RE = /^\/static\/.+\.[0-9a-f]{12}\.(webp|png|jpe?g|gif|svg|avif)$/i;

function isCacheableImageRequest(request, url) {
  if (!request || request.method !== "GET") {
    return false;
  }
  if (url.origin !== self.location.origin) {
    return false;
  }
  const matchesPrefix = IMAGE_PATH_PREFIXES.some((prefix) => url.pathname.startsWith(prefix));
  if (!matchesPrefix) {
    return false;
  }
  return request.destination === "image" || IMAGE_EXTENSION_RE.test(url.pathname);
}

function isCacheableResponse(response) {
  return Boolean(response && response.ok && response.status === 200 && response.type === "basic");
}

async function trimCache(cache, maxEntries) {
  const keys = await cache.keys();
  if (keys.length <= maxEntries) {
    return;
  }
  const overflow = keys.length - maxEntries;
  for (let i = 0; i < overflow; i += 1) {
    await cache.delete(keys[i]);
  }
}

async function putInCache(cacheName, request, response, maxEntries) {
  if (!isCacheableResponse(response)) {
    return;
  }
  try {
    const cache = await caches.open(cacheName);
    await cache.put(request, response.clone());
    await trimCache(cache, maxEntries);
  } catch (_err) {
    // 浏览器配额受限时静默忽略缓存写入
  }
}

async function handleCacheFirst(request) {
  const cache = await caches.open(STATIC_IMAGE_CACHE);
  const cached = await cache.match(request);
  if (cached) {
    return cached;
  }
  const networkResponse = await fetch(request);
  if (isCacheableResponse(networkResponse)) {
    await putInCache(STATIC_IMAGE_CACHE, request, networkResponse, MAX_STATIC_ENTRIES);
  }
  return networkResponse;
}

async function handleStaleWhileRevalidate(request, event) {
  const cache = await caches.open(MEDIA_IMAGE_CACHE);
  const cached = await cache.match(request);
  const fetchPromise = fetch(request)
    .then(async (networkResponse) => {
      if (isCacheableResponse(networkResponse)) {
        await putInCache(MEDIA_IMAGE_CACHE, request, networkResponse, MAX_MEDIA_ENTRIES);
      }
      return networkResponse;
    })
    .catch(() => cached);

  if (cached) {
    if (event && typeof event.waitUntil === "function") {
      event.waitUntil(fetchPromise);
    }
    return cached;
  }
  const response = await fetchPromise;
  return response || new Response("", { status: 504, statusText: "Gateway Timeout" });
}

self.addEventListener("install", (event) => {
  event.waitUntil(self.skipWaiting());
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches
      .keys()
      .then((keys) =>
        Promise.all(
          keys
            .filter((key) => key.startsWith("webgame-img-") && !ACTIVE_CACHES.has(key))
            .map((key) => caches.delete(key))
        )
      )
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  let url;
  try {
    url = new URL(event.request.url);
  } catch (_err) {
    return;
  }
  if (!isCacheableImageRequest(event.request, url)) {
    return;
  }
  if (HASHED_STATIC_IMAGE_RE.test(url.pathname)) {
    event.respondWith(handleCacheFirst(event.request));
    return;
  }
  event.respondWith(handleStaleWhileRevalidate(event.request, event));
});
