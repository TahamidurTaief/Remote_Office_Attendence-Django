/**
 * FieldTrack Report Export Downloader
 * Handles heavy report exports via fetch() so retryable 503/429 export-busy
 * responses are explained clearly in the UI instead of navigating to a raw error page.
 */
(function (window, document) {
  'use strict';

  const BANNER_ID = 'ft-export-status-banner';
  let activeRetryTimer = null;

  function clearRetryTimer() {
    if (activeRetryTimer) {
      window.clearInterval(activeRetryTimer);
      activeRetryTimer = null;
    }
  }

  function getOrCreateBanner() {
    let banner = document.getElementById(BANNER_ID);
    if (banner) return banner;

    banner = document.createElement('div');
    banner.id = BANNER_ID;
    banner.setAttribute('role', 'status');
    banner.setAttribute('aria-live', 'polite');
    banner.className = 'fixed bottom-5 right-5 z-50 max-w-md rounded-xl border shadow-xl px-4 py-3 text-xs transition-all';
    document.body.appendChild(banner);
    return banner;
  }

  function removeBanner() {
    clearRetryTimer();
    const banner = document.getElementById(BANNER_ID);
    if (banner) banner.remove();
  }

  function renderBanner({ tone, title, message, retryUrl, retrySeconds, onRetry }) {
    const banner = getOrCreateBanner();
    const toneClasses = {
      info: 'bg-slate-900 text-white border-slate-700',
      busy: 'bg-amber-50 dark:bg-amber-950/90 text-amber-950 dark:text-amber-100 border-amber-300 dark:border-amber-700',
      success: 'bg-emerald-50 dark:bg-emerald-950/90 text-emerald-950 dark:text-emerald-100 border-emerald-300 dark:border-emerald-700',
      error: 'bg-rose-50 dark:bg-rose-950/90 text-rose-950 dark:text-rose-100 border-rose-300 dark:border-rose-700',
    };

    banner.className = `fixed bottom-5 right-5 z-50 max-w-md rounded-xl border shadow-xl px-4 py-3 text-xs ${toneClasses[tone] || toneClasses.info}`;
    banner.innerHTML = '';

    const row = document.createElement('div');
    row.className = 'flex items-start justify-between gap-3';

    const body = document.createElement('div');
    body.className = 'space-y-1 flex-1';

    const titleEl = document.createElement('p');
    titleEl.className = 'font-semibold';
    titleEl.textContent = title;
    body.appendChild(titleEl);

    const msgEl = document.createElement('p');
    msgEl.className = 'opacity-90 leading-relaxed';
    msgEl.textContent = message;
    body.appendChild(msgEl);

    if (retryUrl && typeof onRetry === 'function') {
      const actions = document.createElement('div');
      actions.className = 'flex items-center gap-2 pt-1.5';

      const retryBtn = document.createElement('button');
      retryBtn.type = 'button';
      retryBtn.className = 'px-2.5 py-1 rounded-md font-semibold bg-amber-600 hover:bg-amber-700 text-white transition-colors';
      retryBtn.textContent = 'Retry now';
      retryBtn.addEventListener('click', () => {
        clearRetryTimer();
        onRetry();
      });
      actions.appendChild(retryBtn);

      if (retrySeconds > 0) {
        const countdownEl = document.createElement('span');
        countdownEl.className = 'text-[11px] opacity-80';
        let remaining = retrySeconds;
        countdownEl.textContent = `Auto-retrying in ${remaining}s…`;
        actions.appendChild(countdownEl);

        clearRetryTimer();
        activeRetryTimer = window.setInterval(() => {
          remaining -= 1;
          if (remaining <= 0) {
            clearRetryTimer();
            onRetry();
          } else {
            countdownEl.textContent = `Auto-retrying in ${remaining}s…`;
          }
        }, 1000);
      }

      body.appendChild(actions);
    }

    const closeBtn = document.createElement('button');
    closeBtn.type = 'button';
    closeBtn.setAttribute('aria-label', 'Dismiss export notice');
    closeBtn.className = 'opacity-70 hover:opacity-100 font-bold text-sm leading-none px-1';
    closeBtn.textContent = '×';
    closeBtn.addEventListener('click', removeBanner);

    row.appendChild(body);
    row.appendChild(closeBtn);
    banner.appendChild(row);
  }

  function extractFilename(disposition, fallbackUrl) {
    if (disposition) {
      const utfMatch = disposition.match(/filename\*=UTF-8''([^;]+)/i);
      if (utfMatch && utfMatch[1]) {
        try {
          return decodeURIComponent(utfMatch[1]);
        } catch (e) {
          return utfMatch[1];
        }
      }
      const match = disposition.match(/filename="?([^";]+)"?/i);
      if (match && match[1]) return match[1];
    }
    try {
      const u = new URL(fallbackUrl, window.location.origin);
      const fmt = u.searchParams.get('format');
      if (fmt) return `attendance_report.${fmt}`;
    } catch (e) {}
    return 'attendance_report';
  }

  async function download(url, attempt = 0) {
    clearRetryTimer();
    renderBanner({
      tone: 'info',
      title: attempt > 0 ? 'Retrying report export…' : 'Preparing report export…',
      message: 'Generating your report file. This may take a moment.',
    });

    try {
      const resp = await fetch(url, {
        method: 'GET',
        credentials: 'same-origin',
        headers: { 'X-Requested-With': 'XMLHttpRequest' },
      });

      if (resp.status === 503 || resp.status === 429) {
        const retryAfterRaw = parseInt(resp.headers.get('Retry-After') || '5', 10);
        const retrySeconds = Number.isFinite(retryAfterRaw) && retryAfterRaw > 0 ? Math.min(retryAfterRaw, 60) : 5;
        let serverMsg = '';
        try {
          serverMsg = (await resp.text()).trim();
        } catch (e) {}
        const explanation = serverMsg || 'Export service is currently busy processing another report. Please retry shortly.';

        renderBanner({
          tone: 'busy',
          title: 'Report export busy (retryable)',
          message: `${explanation} Wait ${retrySeconds}s or click Retry now.`,
          retryUrl: url,
          retrySeconds: attempt < 2 ? retrySeconds : 0,
          onRetry: () => download(url, attempt + 1),
        });
        return;
      }

      if (!resp.ok) {
        renderBanner({
          tone: 'error',
          title: 'Export failed',
          message: resp.status === 403
            ? 'You do not have permission to export this report.'
            : `Unable to download report (HTTP ${resp.status}). Please try again.`,
        });
        return;
      }

      const blob = await resp.blob();
      const filename = extractFilename(resp.headers.get('Content-Disposition'), url);
      const blobUrl = window.URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = blobUrl;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      window.setTimeout(() => window.URL.revokeObjectURL(blobUrl), 5000);

      renderBanner({
        tone: 'success',
        title: 'Report ready',
        message: `Downloaded ${filename}.`,
      });
      window.setTimeout(removeBanner, 4000);
    } catch (err) {
      renderBanner({
        tone: 'error',
        title: 'Network error during export',
        message: 'Connection interrupted while downloading the report. You can retry safely.',
        retryUrl: url,
        retrySeconds: 0,
        onRetry: () => download(url, attempt + 1),
      });
    }
  }

  document.addEventListener('click', function (event) {
    const link = event.target.closest('a[data-report-export]');
    if (!link) return;
    event.preventDefault();
    download(link.href);
  });

  window.FieldTrackReportExport = { download };
})(window, document);
