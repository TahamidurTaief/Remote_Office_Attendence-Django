(function () {
  const currentScript = document.currentScript;

  function initNotificationPoller() {
    const configEl = currentScript || document.querySelector('script[data-feed-url]') || document.querySelector('script[src*="notification_poller.js"]');
    if (!configEl) return;

    const feedUrl = configEl.getAttribute('data-feed-url');
    const pushConfigUrl = configEl.getAttribute('data-push-config-url') || '/notifications/push/config/';
    const pushSubscriptionUrl = configEl.getAttribute('data-push-subscription-url') || '/notifications/push/subscription/';
    const userId = configEl.getAttribute('data-user-id');
    if (!feedUrl || !userId) return;

    const storageKey = `ft_notif_cursor_${userId}`;
    const permPromptedKey = `ft_notif_perm_prompted_${userId}`;
    let inFlight = false;
    let pollInterval = null;
    // One poller serves notifications, the unread badge and session validity.
    const VISIBLE_DELAY = 10000;
    const HIDDEN_DELAY = 120000;
    const MAX_DELAY = 10 * 60000;
    let failures = 0;
    // The answer this page has already shown. The server answers "unchanged" without looking anything up while it still holds.
    let version = null;
    // Shared by the tabs of one browser: news that arrived in a hidden tab waits here until somebody looks.
    const heldKey = `ft_notif_held_${userId}`;
    const polledKey = `ft_notif_polled_${userId}`;
    let userWasActive = true;
    ['pointerdown', 'keydown', 'touchstart', 'scroll'].forEach((name) => {
      window.addEventListener(name, () => { userWasActive = true; }, { passive: true });
    });
    let pushSyncInProgress = false;

    function urlBase64ToUint8Array(base64String) {
      try {
        const padding = '='.repeat((4 - (base64String.length % 4)) % 4);
        const base64 = (base64String + padding)
          .replace(/-/g, '+')
          .replace(/_/g, '/');
        const rawData = window.atob(base64);
        const outputArray = new Uint8Array(rawData.length);
        for (let i = 0; i < rawData.length; ++i) {
          outputArray[i] = rawData.charCodeAt(i);
        }
        return outputArray;
      } catch (e) {
        return null;
      }
    }

    function withTimeout(promise, ms = 10000) {
      let timerId = null;
      const timeoutPromise = new Promise((_, reject) => {
        timerId = setTimeout(() => {
          reject(new Error('Operation timed out'));
        }, ms);
      });
      return Promise.race([promise, timeoutPromise]).finally(() => {
        if (timerId) clearTimeout(timerId);
      });
    }

    async function fetchWithTimeout(url, options = {}, ms = 10000) {
      const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
      let timerId = null;
      const opts = Object.assign({}, options);
      if (controller) {
        timerId = setTimeout(() => {
          controller.abort();
        }, ms);
        opts.signal = controller.signal;
      }
      try {
        return await fetch(url, opts);
      } finally {
        if (timerId) {
          clearTimeout(timerId);
        }
      }
    }

    function isSigntechAndroidApp() {
      return typeof navigator !== 'undefined' &&
        /SigntechApp/i.test(navigator.userAgent || '');
    }

    async function syncWebPushSubscription() {
      if (pushSyncInProgress) return;
      if (isSigntechAndroidApp()) {
        return;
      }
      if (typeof window === 'undefined' || !('Notification' in window) || Notification.permission !== 'granted') {
        return;
      }
      if (!('serviceWorker' in navigator) || typeof window.PushManager === 'undefined') {
        return;
      }
      if (!pushConfigUrl || !pushSubscriptionUrl) {
        return;
      }

      pushSyncInProgress = true;
      try {
        const configRes = await fetchWithTimeout(pushConfigUrl, {
          method: 'GET',
          headers: {
            'Accept': 'application/json',
            'X-Requested-With': 'XMLHttpRequest'
          },
          cache: 'no-store'
        }, 10000);

        if (!configRes || !configRes.ok) return;
        const config = await configRes.json();
        if (!config || !config.public_key || typeof config.public_key !== 'string' || !config.public_key.trim()) {
          return;
        }

        const registration = await withTimeout(navigator.serviceWorker.ready, 10000);
        if (!registration || !registration.pushManager) return;

        let subscription = await withTimeout(registration.pushManager.getSubscription(), 10000);
        if (!subscription) {
          const applicationServerKey = urlBase64ToUint8Array(config.public_key.trim());
          if (!applicationServerKey) return;
          subscription = await withTimeout(registration.pushManager.subscribe({
            userVisibleOnly: true,
            applicationServerKey: applicationServerKey
          }), 10000);
        }

        if (!subscription) return;

        const subJson = typeof subscription.toJSON === 'function' ? subscription.toJSON() : {};
        const endpoint = subJson.endpoint || subscription.endpoint;
        if (!endpoint) return;

        let p256dh = subJson.keys && subJson.keys.p256dh;
        let auth = subJson.keys && subJson.keys.auth;

        if (!p256dh && typeof subscription.getKey === 'function') {
          const rawKey = subscription.getKey('p256dh');
          if (rawKey) {
            p256dh = btoa(String.fromCharCode.apply(null, new Uint8Array(rawKey)));
          }
        }
        if (!auth && typeof subscription.getKey === 'function') {
          const rawAuth = subscription.getKey('auth');
          if (rawAuth) {
            auth = btoa(String.fromCharCode.apply(null, new Uint8Array(rawAuth)));
          }
        }

        if (!p256dh || !auth) return;

        const csrfToken = config.csrf_token || '';

        const postRes = await fetchWithTimeout(pushSubscriptionUrl, {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            'Accept': 'application/json',
            'X-CSRFToken': csrfToken,
            'X-Requested-With': 'XMLHttpRequest'
          },
          cache: 'no-store',
          body: JSON.stringify({
            endpoint: endpoint,
            keys: {
              p256dh: p256dh,
              auth: auth
            }
          })
        }, 10000);

        if (!postRes || !postRes.ok) {
          return;
        }
      } catch (err) {
        // Silently recover if browser push fails or times out, keeping foreground notifications working
      } finally {
        pushSyncInProgress = false;
      }
    }

    function isSafeSameOriginPath(url) {
      if (typeof url !== 'string') return false;
      const trimmed = url.trim();
      if (!trimmed.startsWith('/') || trimmed.startsWith('//') || trimmed.includes('\\')) {
        return false;
      }
      try {
        const baseOrigin = typeof window !== 'undefined' && window.location ? window.location.origin : 'http://localhost';
        const parsed = new URL(trimmed, baseOrigin);
        return parsed.origin === baseOrigin && parsed.pathname.startsWith('/');
      } catch (e) {
        return false;
      }
    }

    function requestDeviceNotificationPermission() {
      if (isSigntechAndroidApp()) return;
      if (typeof window === 'undefined' || !('Notification' in window)) return;

      if (Notification.permission === 'granted') {
        syncWebPushSubscription();
        return;
      }

      if (Notification.permission !== 'default') return;
      if (localStorage.getItem(permPromptedKey)) return;

      localStorage.setItem(permPromptedKey, '1');
      try {
        const onPermResult = (permission) => {
          if (permission === 'granted') {
            syncWebPushSubscription();
          }
        };
        const res = Notification.requestPermission(onPermResult);
        if (res && typeof res.then === 'function') {
          res.then(onPermResult).catch(() => {});
        }
      } catch (e) {
        // Silently recover if browser throws
      }
    }

    function showDeviceNotification(item) {
      const safeRedirect = isSafeSameOriginPath(item.redirect_url) ? item.redirect_url : '/notifications/';
      const title = item.title || 'FieldTrack Alert';

      // In the app Firebase shows the news while nobody looks, and a toast in the page does while somebody does. Never both.
      if (isSigntechAndroidApp() && (!document.hidden || window.ftApp?.pushed)) return;

      if (
        isSigntechAndroidApp() &&
        typeof window !== 'undefined' &&
        window.AndroidApp &&
        typeof window.AndroidApp.showNotification === 'function'
      ) {
        try {
          const text = item.message || item.title || '';
          if (typeof window.AndroidApp.showNews === 'function') window.AndroidApp.showNews(String(item.type), title, text, safeRedirect);
          else window.AndroidApp.showNotification(title, text, safeRedirect);
        } catch (e) {}
        return;
      }

      if (typeof window === 'undefined' || !('Notification' in window) || Notification.permission !== 'granted') {
        return;
      }
      if (!('serviceWorker' in navigator) || typeof navigator.serviceWorker.getRegistration !== 'function') {
        return;
      }

      navigator.serviceWorker.getRegistration().then((registration) => {
        if (!registration || typeof registration.showNotification !== 'function') return;

        const options = {
          body: item.message || item.title || '',
          icon: '/static/icons/icon.png',
          tag: `ft-notif-${item.id}`,
          data: {
            id: item.id,
            notification_id: item.id,
            url: safeRedirect
          }
        };

        registration.showNotification(title, options).catch(() => {});
      }).catch(() => {});
    }

    function getCsrfToken() {
      if (window.CSRFProvider && typeof window.CSRFProvider.getToken === 'function') {
        return window.CSRFProvider.getToken();
      }
      const meta = document.querySelector('meta[name="csrf-token"]');
      if (meta && meta.content && !meta.content.includes('<input')) return meta.content.trim();
      const input = document.querySelector('input[name="csrfmiddlewaretoken"]');
      return input ? input.value.trim() : '';
    }

    function showMissingCheckoutBanner(item) {
      const existing = document.getElementById('ft-missing-checkout-banner');
      if (existing) existing.remove();

      const banner = document.createElement('div');
      banner.id = 'ft-missing-checkout-banner';
      banner.setAttribute('role', 'alert');
      banner.className = 'fixed bottom-4 right-4 z-50 max-w-sm rounded-xl border border-amber-300 bg-amber-50 p-4 shadow-lg text-amber-950 dark:bg-amber-950/90 dark:border-amber-700 dark:text-amber-100';

      const titleEl = document.createElement('div');
      titleEl.className = 'font-bold text-sm mb-1';
      titleEl.textContent = item.title || 'Missing Checkout Reminder';

      const msgEl = document.createElement('p');
      msgEl.className = 'text-xs mb-3';
      msgEl.textContent = item.message || 'Please check out or review your session.';

      const actionsEl = document.createElement('div');
      actionsEl.className = 'flex items-center gap-2';

      const safeRedirect = isSafeSameOriginPath(item.redirect_url) ? item.redirect_url : '/staff/check-in/';
      const actionLink = document.createElement('a');
      actionLink.href = safeRedirect;
      actionLink.className = 'px-3 py-1.5 rounded-lg bg-amber-600 text-white text-xs font-semibold hover:bg-amber-700';
      actionLink.textContent = safeRedirect.includes('forgot-checkout') ? 'Submit Correction' : 'Check Out';

      const snoozeBtn = document.createElement('button');
      snoozeBtn.type = 'button';
      snoozeBtn.id = 'ft-missing-checkout-snooze-btn';
      snoozeBtn.className = 'px-3 py-1.5 rounded-lg border border-amber-400 text-xs font-semibold hover:bg-amber-100 dark:hover:bg-amber-900/50';
      snoozeBtn.textContent = 'Snooze 1h';
      snoozeBtn.addEventListener('click', async () => {
        snoozeBtn.disabled = true;
        const snoozeUrl = isSafeSameOriginPath(item.snooze_url) ? item.snooze_url : '/attendance/reminders/snooze/';
        const fetchFn = (window.CSRFProvider && typeof window.CSRFProvider.fetchWithCsrf === 'function')
          ? window.CSRFProvider.fetchWithCsrf.bind(window.CSRFProvider)
          : fetch;
        try {
          const resp = await fetchFn(snoozeUrl, {
            method: 'POST',
            credentials: 'same-origin',
            headers: {
              'Accept': 'application/json',
              'X-CSRFToken': getCsrfToken(),
              'X-Requested-With': 'XMLHttpRequest'
            }
          });
          if (resp && resp.ok) {
            banner.remove();
            if (typeof window.showToast === 'function') {
              window.showToast('Reminders snoozed for 60 minutes.', 'info');
            }
          } else {
            snoozeBtn.disabled = false;
          }
        } catch (e) {
          snoozeBtn.disabled = false;
        }
      });

      const dismissBtn = document.createElement('button');
      dismissBtn.type = 'button';
      dismissBtn.className = 'ml-auto text-xs opacity-70 hover:opacity-100 px-1';
      dismissBtn.textContent = '✕';
      dismissBtn.addEventListener('click', () => banner.remove());

      actionsEl.appendChild(actionLink);
      actionsEl.appendChild(snoozeBtn);
      actionsEl.appendChild(dismissBtn);
      banner.appendChild(titleEl);
      banner.appendChild(msgEl);
      banner.appendChild(actionsEl);
      document.body.appendChild(banner);
    }

    async function handleMissingCheckoutNotification(item) {
      if (window.FieldTrackDB && typeof window.FieldTrackDB.getReminderSuppressionState === 'function') {
        try {
          const sup = await window.FieldTrackDB.getReminderSuppressionState();
          if (sup && sup.syncPending) {
            if (typeof window.showToast === 'function') {
              window.showToast('Sync pending: local checkout queued on this device.', 'info', '/staff/check-in/');
            }
            return;
          }
        } catch (e) {}
      }
      showMissingCheckoutBanner(item);
      showDeviceNotification(item);
    }

    function updateNotifBadge(unreadCount) {
      const count = Number(unreadCount) || 0;
      // One badge in the desktop bar, one in the phone header.
      document.querySelectorAll('#ft-notif-badge, [data-notif-badge]').forEach((badge) => {
        badge.textContent = count > 0 ? String(count) : '';
        badge.classList.toggle('hidden', count <= 0);
        badge.classList.toggle('flex', count > 0);
      });
    }

    function readStore(key) {
      try { return localStorage.getItem(key); } catch (e) { return null; }
    }

    function writeStore(key, value) {
      try {
        if (value === null) localStorage.removeItem(key); else localStorage.setItem(key, value);
      } catch (e) { /* private mode */ }
    }

    function showToasts(items) {
      items.forEach((item) => {
        if (item.type === 'missing') {
          handleMissingCheckoutNotification(item);
        } else if (typeof window.showToast === 'function') {
          const redirect = isSafeSameOriginPath(item.redirect_url) ? item.redirect_url : null;
          window.showToast(item.message || item.title || 'New notification', 'info', redirect, true);
        }
      });
    }

    // The first answer after the app was opened again holds what the phone has already shown.
    let alreadyShown = true;

    function receive(items) {
      const quiet = alreadyShown;
      alreadyShown = document.hidden;
      if (window.ftApp?.pushed && (quiet || document.hidden)) return; // the bell counts them
      items.forEach((item) => {
        if (['schedule_event', 'announcement', 'notice'].includes(item.type) || (typeof item.type === 'string' && item.type.startsWith('task'))) {
          showDeviceNotification(item);
        }
      });
      if (!document.hidden) {
        showToasts(items);
        return;
      }
      if (!items.length) return;
      let held = [];
      try { held = JSON.parse(readStore(heldKey)) || []; } catch (e) { /* start again */ }
      writeStore(heldKey, JSON.stringify(held.concat(items).slice(-20)));
    }

    function showHeld() {
      const held = readStore(heldKey);
      if (!held) return;
      writeStore(heldKey, null);
      try { showToasts(JSON.parse(held)); } catch (e) { /* unreadable */ }
    }

    async function poll() {
      if (inFlight) return;
      if (!navigator.onLine) return;
      // Of all hidden tabs one is enough, and none is needed beside a visible one.
      if (document.hidden && Date.now() - Number(readStore(polledKey) || 0) < HIDDEN_DELAY / 2) return;
      writeStore(polledKey, String(Date.now()));

      inFlight = true;
      const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
      let timeoutId = null;

      if (controller) {
        timeoutId = setTimeout(() => {
          controller.abort();
        }, 10000);
      }

      try {
        const storedCursor = localStorage.getItem(storageKey);
        let url = feedUrl;
        if (storedCursor !== null && storedCursor !== '' && !isNaN(storedCursor)) {
          const sep = url.includes('?') ? '&' : '?';
          url = `${url}${sep}after=${encodeURIComponent(storedCursor)}`;
          if (version) url += `&version=${encodeURIComponent(version)}`;
        }

        const fetchOptions = {
          method: 'GET',
          headers: {
            'Accept': 'application/json',
            'X-Requested-With': 'XMLHttpRequest',
            // Background polling must not keep an unattended session alive.
            'X-FT-User-Active': userWasActive ? '1' : '0'
          },
          cache: 'no-store'
        };
        if (controller) {
          fetchOptions.signal = controller.signal;
        }

        const res = await fetch(url, fetchOptions);
        userWasActive = false;

        if (res.status === 401) {
          version = null;
          if (document.hidden) return; // said when somebody looks at the page
          window.location.href = '/login/?device_notice=logged_in_elsewhere';
          return;
        }
        failures = res.ok ? 0 : failures + 1;

        if (res.status === 400) {
          // If server rejects a corrupted cursor, reset cursor for clean bootstrap
          localStorage.removeItem(storageKey);
        } else if (res.ok) {
          const data = await res.json();
          if (data && data.unchanged) return;
          version = (data && data.version) || null;
          if (data && typeof data.unread_count !== 'undefined') {
            updateNotifBadge(data.unread_count);
          }
          if (data && typeof data.next_cursor !== 'undefined' && data.next_cursor !== null) {
            localStorage.setItem(storageKey, String(data.next_cursor));
          }

          if (Array.isArray(data.notifications)) {
            receive(data.notifications);
          }
        }
      } catch (err) {
        failures += 1;
      } finally {
        if (timeoutId) {
          clearTimeout(timeoutId);
        }
        inFlight = false;
      }
    }

    function delay() {
      const usual = document.hidden ? HIDDEN_DELAY : VISIBLE_DELAY;
      const wait = Math.min(usual * 2 ** Math.min(failures, 6), MAX_DELAY);
      return wait * (0.9 + Math.random() * 0.2); // so that not everybody asks at the same moment
    }

    function startInterval() {
      if (pollInterval) clearTimeout(pollInterval);
      pollInterval = setTimeout(async () => {
        await poll();
        startInterval();
      }, delay());
    }

    function resumeImmediately() {
      if (!document.hidden && navigator.onLine) {
        poll();
      }
    }

    document.addEventListener('visibilitychange', () => {
      if (!document.hidden) {
        showHeld();
        resumeImmediately();
      }
      startInterval();
    });

    document.addEventListener('ft:news', () => { alreadyShown = false; resumeImmediately(); });

    window.addEventListener('online', () => {
      resumeImmediately();
    });

    document.addEventListener('click', (event) => {
      const trigger = event.target && event.target.closest && event.target.closest('[data-notification-permission-trigger]');
      if (trigger) {
        requestDeviceNotificationPermission();
      }
    });

    // "Got it" on an announcement also settles its notification (apps/announcements/views.py).
    document.addEventListener('ft:bell', (event) => updateNotifBadge(event.detail.unread));

    // Initial bootstrap / poll and schedule interval
    if (!document.hidden) showHeld();
    poll();
    startInterval();
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', initNotificationPoller);
  } else {
    initNotificationPoller();
  }
})();
