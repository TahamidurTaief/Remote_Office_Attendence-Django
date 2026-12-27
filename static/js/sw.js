/**
 * FieldTrack Service Worker (sw.js)
 * Caches ONLY static assets (HTML shell / CSS / JS / fonts / icons / images).
 * Business data and dynamic API endpoints are NEVER cached here.
 */

const CACHE_NAME = 'fieldtrack-static-v16';
const STAFF_SHELL_CACHE = 'fieldtrack-staff-shell-v1';
const OFFLINE_URL = '/offline.html';
const OFFLINE_SHELL_PAGES = ['/staff/home/', '/staff/check-in/'];

const STATIC_ASSETS = [
  OFFLINE_URL,
  '/static/css/dist/styles.css',
  '/static/js/csrf_provider.js',
  '/static/js/sidebar.js',
  '/static/js/app_shell.js',
  '/static/js/page.js',
  '/static/js/native_app.js',
  '/static/css/native_app.css',
  '/static/js/navigation.js',
  '/static/js/panels.js',
  '/static/js/components.js',
  '/static/js/password.js',
  '/static/js/ai_chatbot.js',
  '/static/vendor/htmx.min.js',
  '/static/vendor/alpine-collapse.min.js',
  '/static/vendor/alpine.min.js',
  '/static/vendor/lucide.subset.js',
  '/static/vendor/chart.min.js',
  '/static/js/location_tracker.js',
  '/static/js/location_guard.js',
  '/static/js/offline/banner.js',
  '/static/js/offline/db.js',
  '/static/js/offline/sync_engine.js',
  '/static/js/photo_prep.js',
  '/static/icons/icon-72.png',
  '/static/icons/icon-192.png',
  '/static/icons/icon-512.png',
  '/static/icons/icon-monochrome.png',
  '/static/main_logo.jpg',
  '/manifest.json'
];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => {
      return cache.addAll(STATIC_ASSETS).catch((err) => {
        console.warn('[SW] Cache addAll warning:', err);
      });
    })
  );
  self.skipWaiting();
});

self.addEventListener('activate', (event) => {
  const keepCaches = new Set([CACHE_NAME, STAFF_SHELL_CACHE]);
  event.waitUntil(
    Promise.all([
      caches.keys().then((keys) => {
        return Promise.all(
          keys
            .filter((key) => !keepCaches.has(key))
            .map((key) => caches.delete(key))
        );
      }),
      self.registration.navigationPreload
        ? self.registration.navigationPreload.enable().catch(() => {})
        : Promise.resolve()
    ]).then(() => self.clients.claim())
  );
});

self.addEventListener('message', (event) => {
  const data = event && event.data;
  if (!data || data.type !== 'CLEAR_STAFF_CACHE') return;
  event.waitUntil(
    Promise.all([
      caches.delete(STAFF_SHELL_CACHE),
      caches.open(CACHE_NAME).then((cache) => Promise.all(
        OFFLINE_SHELL_PAGES.map((path) => cache.delete(path, { ignoreSearch: true }))
      ))
    ]).catch(() => {})
  );
});

self.addEventListener('fetch', (event) => {
  // 0. Only handle HTTP/HTTPS GET requests from same origin
  if (!event.request || !event.request.url || event.request.method !== 'GET') {
    return;
  }

  // Parts of pages (navigation inside the open application, lists, dialogs) have the address of a whole page.
  // Kept under it they would be shown as that page when the phone is offline.
  if (event.request.headers && event.request.headers.get('HX-Request')) {
    return;
  }

  const reqUrl = event.request.url;
  if (!reqUrl.startsWith('http://') && !reqUrl.startsWith('https://')) {
    // Ignore non-http(s) schemes like chrome-extension://, moz-extension://, blob:, data:
    return;
  }

  let url;
  try {
    url = new URL(reqUrl);
  } catch (e) {
    return;
  }

  // Strictly ignore cross-origin and extension requests
  if (url.origin !== self.location.origin) {
    return;
  }

  // 1a. Network-first page cache with offline fallback for staff shell pages
  if (OFFLINE_SHELL_PAGES.includes(url.pathname)) {
    event.respondWith(
      Promise.resolve(event.preloadResponse)
        .then((preloadResponse) => preloadResponse || fetch(event.request))
        .then(async (networkResponse) => {
          const authHeader = networkResponse && networkResponse.headers && typeof networkResponse.headers.get === 'function'
            ? networkResponse.headers.get('X-FT-Authenticated')
            : null;
          const isLoginUrl = Boolean(networkResponse && networkResponse.url && networkResponse.url.includes('/login'));
          let hasLoggedInUser = Boolean(
            networkResponse &&
            networkResponse.status === 200 &&
            networkResponse.type === 'basic' &&
            !networkResponse.redirected &&
            !isLoginUrl &&
            (authHeader === null || authHeader === '1')
          );
          if (hasLoggedInUser && authHeader === null && typeof networkResponse.clone === 'function') {
            try {
              const bodyText = await networkResponse.clone().text();
              if (
                !bodyText.includes('name="ft-authenticated" content="1"') ||
                bodyText.includes('id="loginForm"')
              ) {
                hasLoggedInUser = false;
              }
            } catch (e) {
              hasLoggedInUser = false;
            }
          }
          if (hasLoggedInUser) {
            const responseToCache = networkResponse.clone();
            caches.open(STAFF_SHELL_CACHE).then((cache) => {
              cache.put(event.request, responseToCache).catch(() => {});
            });
          }
          return networkResponse;
        })
        .catch(() => {
          return caches.open(STAFF_SHELL_CACHE).then((staffCache) => {
            return staffCache.match(event.request).then((cachedResponse) => {
              if (cachedResponse) {
                return cachedResponse;
              }
              return staffCache.match(url.pathname).then((pathFallback) => {
                if (pathFallback) {
                  return pathFallback;
                }
                return caches.match(OFFLINE_URL).then((offlinePage) => {
                  return offlinePage || new Response('Offline - cached page unavailable.', {
                    status: 503,
                    statusText: 'Service Unavailable',
                    headers: { 'Content-Type': 'text/plain' }
                  });
                });
              });
            });
          });
        })
    );
    return;
  }

  // 1b. NEVER cache business data, API calls, or sensitive documents/media
  if (
    url.pathname.startsWith('/api/') ||
    url.pathname.startsWith('/attendance/') ||
    url.pathname.startsWith('/leave/') ||
    url.pathname.startsWith('/expense/') ||
    url.pathname.startsWith('/staff/') ||
    url.pathname.startsWith('/admin-panel/') ||
    url.pathname.startsWith('/projects/') ||
    url.pathname.startsWith('/schedule/') ||
    url.pathname.startsWith('/notifications/') ||
    url.pathname.startsWith('/employees/') ||
    url.pathname.startsWith('/branches/') ||
    url.pathname.startsWith('/reports/') ||
    url.pathname.startsWith('/media/') ||     // Employee docs, NID, salary PDFs — never cache
    url.pathname.startsWith('/backups/')
  ) {
    // For navigation requests offline, show branded offline.html instead of Chrome dino
    if (event.request.mode === 'navigate') {
      event.respondWith(
        Promise.resolve(event.preloadResponse)
          .then((preloadResponse) => preloadResponse || fetch(event.request))
          .catch(() => caches.match(OFFLINE_URL).then((offlinePage) => {
            return offlinePage || new Response('Offline', {
              status: 503,
              statusText: 'Service Unavailable',
              headers: { 'Content-Type': 'text/plain' }
            });
          }))
      );
    }
    // Network-only for all business logic & sensitive data
    return;
  }

  // 1c. Navigation fallback for remaining same-origin routes (e.g. /, /dashboard/, /login/)
  if (event.request.mode === 'navigate' && url.pathname !== OFFLINE_URL) {
    event.respondWith(
      Promise.resolve(event.preloadResponse)
        .then((preloadResponse) => preloadResponse || fetch(event.request))
        .catch(() => caches.match(OFFLINE_URL).then((offlinePage) => {
          return offlinePage || new Response('Offline', {
            status: 503,
            statusText: 'Service Unavailable',
            headers: { 'Content-Type': 'text/plain' }
          });
        }))
    );
    return;
  }

  // 2. Cache-first strategy ONLY for static assets (.js, .css, images, fonts, icons, static files)
  if (
    url.pathname.startsWith('/static/') ||
    // Root-level icons only: an attachment such as /crm/files/1.png is business data.
    /^\/[^/]+\.(png|jpg|svg|ico)$/.test(url.pathname) ||
    url.pathname === '/manifest.json'
  ) {
    event.respondWith(
      caches.match(event.request).then((cachedResponse) => {
        if (cachedResponse) {
          // Return cached asset and update cache in background
          fetch(event.request)
            .then((networkResponse) => {
              if (
                networkResponse &&
                networkResponse.status === 200 &&
                (event.request.url.startsWith('http://') || event.request.url.startsWith('https://'))
              ) {
                caches.open(CACHE_NAME).then((cache) => {
                  cache.put(event.request, networkResponse).catch(() => {});
                });
              }
            })
            .catch(() => {});
          return cachedResponse;
        }

        return fetch(event.request).then((networkResponse) => {
          if (
            networkResponse &&
            networkResponse.status === 200 &&
            networkResponse.type === 'basic' &&
            (event.request.url.startsWith('http://') || event.request.url.startsWith('https://'))
          ) {
            const responseToCache = networkResponse.clone();
            caches.open(CACHE_NAME).then((cache) => {
              cache.put(event.request, responseToCache).catch(() => {});
            });
          }
          return networkResponse;
        });
      })
    );
  }
});

function isSafeSameOriginPath(url) {
  if (typeof url !== 'string') return false;
  const trimmed = url.trim();
  if (!trimmed.startsWith('/') || trimmed.startsWith('//') || trimmed.includes('\\')) {
    return false;
  }
  try {
    const baseOrigin = self.location ? self.location.origin : 'http://localhost';
    const parsed = new URL(trimmed, baseOrigin);
    return parsed.origin === baseOrigin && parsed.pathname.startsWith('/');
  } catch (e) {
    return false;
  }
}

self.addEventListener('push', (event) => {
  let data = {};
  if (event.data) {
    try {
      const parsed = event.data.json();
      if (parsed && typeof parsed === 'object' && !Array.isArray(parsed)) {
        data = parsed;
      } else if (typeof parsed === 'string' && parsed.trim()) {
        data = { body: parsed.trim() };
      }
    } catch (e) {
      try {
        const text = event.data.text();
        if (typeof text === 'string' && text.trim()) {
          data = { body: text.trim() };
        }
      } catch (err) {
        data = {};
      }
    }
  }

  const title = data.title || 'FieldTrack Alert';
  const rawUrl = data.url || data.redirect_url;
  const targetUrl = isSafeSameOriginPath(rawUrl) ? rawUrl.trim() : '/staff/home/';
  const notifId = data.id || data.notification_id || 'push';

  const options = {
    body: data.body || data.message || '',
    icon: '/static/icons/icon-192.png',
    badge: '/static/icons/icon-monochrome.png',
    tag: data.tag || `ft-notif-${notifId}`,
    data: {
      id: notifId,
      notification_id: notifId,
      url: targetUrl
    }
  };

  event.waitUntil(
    self.registration.showNotification(title, options)
  );
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();

  const rawUrl = event.notification.data && event.notification.data.url;
  const targetPath = isSafeSameOriginPath(rawUrl) ? rawUrl.trim() : '/staff/home/';
  const targetUrl = new URL(targetPath, self.location.origin).href;

  event.waitUntil(
    self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then((clientList) => {
      for (const client of clientList) {
        if (client.url && 'focus' in client) {
          try {
            const clientOrigin = new URL(client.url).origin;
            if (clientOrigin === self.location.origin) {
              if ('navigate' in client && client.url !== targetUrl) {
                return client.navigate(targetUrl).then((navigated) => {
                  return (navigated || client).focus();
                });
              }
              return client.focus();
            }
          } catch (e) {
            // Keep inspecting remaining clients
          }
        }
      }
      if (self.clients.openWindow) {
        return self.clients.openWindow(targetUrl);
      }
    })
  );
});
