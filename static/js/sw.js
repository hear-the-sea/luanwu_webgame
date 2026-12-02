"use strict";

const STATIC_IMAGE_CACHE = "webgame-img-static-v2";
const MEDIA_IMAGE_CACHE = "webgame-img-media-v2";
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
  if (!response || !response.ok || response.status !== 200 || response.type !== "basic" || response.redirected) {
    return false;
  }
  if (!response.headers || typeof response.headers.get !== "function") {
    return false;
  }
  const contentType = response.headers.get("content-type");
  if (!contentType || !contentType.toLowerCase().startsWith("image/")) {
    return false;
  }
  return true;
}

const trimInFlight = new Map();
const trimPending = new Set();

async function trimCache(cacheName, cache, maxEntries) {
  if (trimInFlight.has(cacheName)) {
    trimPending.add(cacheName);
    return trimInFlight.get(cacheName);
  }
  const job = (async () => {
    let shouldRun = true;
    while (shouldRun) {
      trimPending.delete(cacheName);
      const keys = await cache.keys();
      if (keys.length > maxEntries) {
        const overflow = keys.length - maxEntries;
        for (let i = 0; i < overflow; i += 1) {
          await cache.delete(keys[i]);
        }
      }
      shouldRun = trimPending.has(cacheName);
    }
  })().finally(() => {
    trimInFlight.delete(cacheName);
    trimPending.delete(cacheName);
  });
  trimInFlight.set(cacheName, job);
  return job;
}

async function putInCache(cacheName, request, response, maxEntries) {
  if (!isCacheableResponse(response)) {
    return;
  }
  try {
    const cache = await caches.open(cacheName);
    await cache.put(request, response.clone());
    await trimCache(cacheName, cache, maxEntries);
  } catch (_err) {
    // 浏览器配额受限时静默忽略缓存写入
  }
}

async function handleCacheFirst(request) {
  const cache = await caches.open(STATIC_IMAGE_CACHE);
  const cached = await cache.match(request);
  if (cached) {
    if (isCacheableResponse(cached)) {
      return cached;
    }
    await cache.delete(request).catch(() => {});
  }
  let networkResponse;
  try {
    networkResponse = await fetch(request);
  } catch (_err) {
    return new Response("", { status: 504, statusText: "Gateway Timeout" });
  }
  if (isCacheableResponse(networkResponse)) {
    await putInCache(STATIC_IMAGE_CACHE, request, networkResponse, MAX_STATIC_ENTRIES);
  }
  return networkResponse;
}

async function handleStaleWhileRevalidate(request, event) {
  const cache = await caches.open(MEDIA_IMAGE_CACHE);
  const cached = await cache.match(request);
  let usableCached = null;
  if (cached) {
    if (isCacheableResponse(cached)) {
      usableCached = cached;
    } else {
      await cache.delete(request).catch(() => {});
    }
  }
  const fetchPromise = fetch(request)
    .then(async (networkResponse) => {
      if (isCacheableResponse(networkResponse)) {
        await putInCache(MEDIA_IMAGE_CACHE, request, networkResponse, MAX_MEDIA_ENTRIES);
      } else if (networkResponse && (networkResponse.status === 404 || networkResponse.status === 410)) {
        await cache.delete(request).catch(() => {});
      }
      return networkResponse;
    })
    .catch(() => usableCached);

  if (usableCached) {
    if (event && typeof event.waitUntil === "function") {
      event.waitUntil(fetchPromise);
    }
    return usableCached;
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
