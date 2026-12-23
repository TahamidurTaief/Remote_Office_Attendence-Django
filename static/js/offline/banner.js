// Status banner of c-offline-banner.
(function () {
  var banner = document.getElementById('ft-offline-banner');
  var textEl = document.getElementById('ft-offline-banner-text');
  var dotEl = document.getElementById('ft-offline-banner-dot');
  var retryBtn = document.getElementById('ft-offline-banner-retry');
  if (!banner || !textEl) return;

  var hideTimer = null;
  var wasVisible = false;

  function clearHideTimer() {
    if (hideTimer) {
      clearTimeout(hideTimer);
      hideTimer = null;
    }
  }

  function setVariant(variant) {
    banner.classList.remove(
      'bg-amber-500', 'text-slate-950',
      'bg-emerald-600', 'text-white',
      'bg-red-600'
    );
    if (dotEl) {
      dotEl.classList.remove('bg-slate-950/70', 'bg-white/80');
    }
    if (variant === 'synced') {
      banner.classList.add('bg-emerald-600', 'text-white');
      if (dotEl) dotEl.classList.add('bg-white/80');
    } else if (variant === 'error') {
      banner.classList.add('bg-red-600', 'text-white');
      if (dotEl) dotEl.classList.add('bg-white/80');
    } else {
      banner.classList.add('bg-amber-500', 'text-slate-950');
      if (dotEl) dotEl.classList.add('bg-slate-950/70');
    }
  }

  function showBanner(message, variant, showRetry) {
    clearHideTimer();
    setVariant(variant);
    textEl.textContent = message;
    if (retryBtn) {
      retryBtn.classList.toggle('hidden', !showRetry);
    }
    banner.classList.remove('hidden');
    wasVisible = true;
  }

  function showSyncedThenHide() {
    if (!wasVisible) return;
    showBanner('Synced', 'synced', false);
    hideTimer = setTimeout(function () {
      banner.classList.add('hidden');
      wasVisible = false;
    }, 2000);
  }

  async function getPendingItemsSafe() {
    if (!window.FieldTrackDB || typeof window.FieldTrackDB.getPendingSyncItems !== 'function') {
      return [];
    }
    try {
      var items = await window.FieldTrackDB.getPendingSyncItems();
      return (items || []).filter(function (item) {
        return item && item.status !== 'synced';
      });
    } catch (e) {
      return [];
    }
  }

  async function refreshOfflineState() {
    var pending = await getPendingItemsSafe();
    var count = pending.length;

    if (typeof navigator !== 'undefined' && navigator.onLine === false) {
      var msg = count > 0
        ? ('Offline. ' + count + ' waiting to be sent')
        : 'Offline. Your work is kept and sent later';
      showBanner(msg, 'offline', false);
      return;
    }

    var hasSyncError = pending.some(function (item) {
      return Boolean(item.last_error) || (item.retry_count || 0) > 0;
    });
    if (count > 0 && hasSyncError) {
      showBanner('Sync failed, retry', 'error', true);
      return;
    }

    if (count === 0 && wasVisible) {
      showSyncedThenHide();
    }
  }

  // Immediate first-paint check when page loads already offline
  if (typeof navigator !== 'undefined' && navigator.onLine === false) {
    showBanner('Offline. Your work is kept and sent later', 'offline', false);
  }

  if (retryBtn) {
    retryBtn.addEventListener('click', function () {
      if (window.SyncEngine && typeof window.SyncEngine.processQueue === 'function') {
        retryBtn.disabled = true;
        Promise.resolve(window.SyncEngine.processQueue()).finally(function () {
          retryBtn.disabled = false;
        });
      }
    });
  }

  window.addEventListener('offline', refreshOfflineState);
  window.addEventListener('online', function () {
    if (!window.SyncEngine) {
      refreshOfflineState();
    }
  });
  window.addEventListener('sync-queue-updated', refreshOfflineState);
  document.addEventListener('DOMContentLoaded', refreshOfflineState);
})();
