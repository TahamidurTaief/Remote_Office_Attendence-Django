/* Shell-wide helpers. Page changes and history are in navigation.js. */
document.addEventListener('alpine:init', () => {
  Alpine.store('zoom', {
    level: parseInt(localStorage.getItem('app_zoom_level') || '100'),
    levels: [80, 90, 100, 110, 120],
    init() {
      this.apply();
    },
    zoomIn() {
      const idx = this.levels.indexOf(this.level);
      if (idx !== -1 && idx < this.levels.length - 1) {
        this.level = this.levels[idx + 1];
        this.save();
      }
    },
    zoomOut() {
      const idx = this.levels.indexOf(this.level);
      if (idx !== -1 && idx > 0) {
        this.level = this.levels[idx - 1];
        this.save();
      }
    },
    reset() {
      this.level = 100;
      this.save();
    },
    save() {
      localStorage.setItem('app_zoom_level', this.level.toString());
      this.apply();
    },
    apply() {
      document.documentElement.style.fontSize = this.level + '%';
    }
  });
});

// Not errors: Alpine and the browser report an animation that a newer one replaced as a rejected promise.
window.addEventListener('unhandledrejection', (event) => {
  if (event.reason?.isFromCancelledTransition || /^Transition was (aborted|skipped)/.test(event.reason?.message || '')) event.preventDefault();
});

window.confirmAction = (message, onConfirm) =>
  window.dispatchEvent(new CustomEvent('open-confirm-modal', { detail: { message, onConfirm } }));

window.showToast = (message, type = 'info', redirectUrl = null) =>
  window.dispatchEvent(new CustomEvent('new-toast', { detail: { message, type, redirectUrl } }));

// Clear staff page cache before logout navigation; normal links navigate immediately
document.addEventListener('click', e => {
  const t = e.target.closest('button, a, input[type=submit], input[type=button], [role=button], .ft-btn, .ft-nav-item, .ft-topbar-icon, .ft-page-btn, summary, [onclick], [hx-get], [hx-post]');
  if (!t) return;

  if (t.tagName === 'A' && t.href && !t.href.startsWith('#') &&
      !t.href.includes('javascript:') && !t.getAttribute('target') &&
      !t.hasAttribute('hx-get') && !t.hasAttribute('hx-post') &&
      !t.getAttribute('download') && !e.ctrlKey && !e.metaKey && !e.shiftKey) {
    const href = t.href;
    if (href.includes('/logout/') && typeof window.clearStaffPageCache === 'function') {
      e.preventDefault();
      Promise.race([window.clearStaffPageCache(), new Promise(r => setTimeout(r, 250))]).finally(() => {
        window.location.href = href;
      });
    }
  }
}, true);

document.addEventListener('submit', e => {
  const form = e.target;
  if (!form || form.tagName !== 'FORM') return;
  const action = form.getAttribute('action') || '';
  if (action.includes('/logout/') && !form.dataset.ftCacheCleared && typeof window.clearStaffPageCache === 'function') {
    e.preventDefault();
    form.dataset.ftCacheCleared = '1';
    Promise.race([window.clearStaffPageCache(), new Promise(r => setTimeout(r, 250))]).finally(() => {
      form.submit();
    });
  }
}, true);

// Date and time in the top bar
(function() {
  function updateClock() {
    var now = new Date();
    var d = document.getElementById('ft-nav-date');
    var t = document.getElementById('ft-nav-time');
    if (d) {
      d.textContent = now.toLocaleDateString('en-GB', { timeZone: 'Asia/Dhaka', day: '2-digit', month: 'short', year: 'numeric' });
    }
    if (t) {
      t.textContent = now.toLocaleTimeString('en-US', { timeZone: 'Asia/Dhaka', hour: '2-digit', minute: '2-digit', hour12: true });
    }
  }
  updateClock();
  setInterval(updateClock, 15000);
})();

// "Log in again to sync" banner (c-sync-auth-banner)
(function () {
  window.showSyncAuthBanner = function (pendingCount) {
    const banner = document.getElementById('sync-auth-banner');
    const msgEl = document.getElementById('sync-auth-banner-msg');
    if (!banner || !msgEl) return;
    const parsed = Number(pendingCount);
    const count = Number.isFinite(parsed) && parsed >= 0 ? parsed : 0;
    msgEl.textContent = `Please log in again to sync ${count} pending punches`;
    banner.classList.remove('hidden');
    if (window.lucide) {
      window.lucide.createIcons();
    }
  };

  window.addEventListener('sync-auth-required', function (evt) {
    const detail = (evt && evt.detail) || {};
    window.showSyncAuthBanner(detail.count || 0);
  });
})();

// Icons of whatever htmx has just put on the page.
document.body.addEventListener('htmx:load', function (evt) {
    if (window.lucide) window.lucide.createIcons({ root: evt.detail.elt });
});

document.body.addEventListener('htmx:afterSwap', function (evt) {
    var container = document.getElementById('modal-container');
    if (!container || !evt.target || !container.contains(evt.target)) return;
    if (window.Alpine) {
        Alpine.initTree(container);
    }
    var modal = container.querySelector('[id^="modal-"]');
    if (modal) {
        var modalId = modal.id.slice('modal-'.length);
        window.dispatchEvent(new CustomEvent('open-modal', { detail: { id: modalId } }));
    }
});

// <form data-confirm="Delete “Chiller”?"> asks in the shared dialog before it is sent. A button can ask as well: the buttons of
// rows belong to the one form #ft-do and say where it goes with formaction.
document.addEventListener('submit', function (evt) {
    const form = evt.target;
    const question = evt.submitter?.dataset.confirm || form.dataset?.confirm;
    if (!question || form.dataset.confirmed) return;
    evt.preventDefault();
    evt.stopImmediatePropagation();
    const button = evt.submitter;
    window.confirmAction(question, function () {
        form.dataset.confirmed = '1';
        form.requestSubmit(button || undefined);
        delete form.dataset.confirmed;
    });
}, true);

// hx-confirm asks in the same dialog instead of the one of the browser.
document.addEventListener('htmx:confirm', function (evt) {
    if (!evt.detail.question) return;
    evt.preventDefault();
    window.confirmAction(evt.detail.question, () => evt.detail.issueRequest(true));
});

// Offer to install the app. The browser announces this once, on whatever page is open; the banner is on the staff home page.
window.ftInstall = {
  prompt: null,
  banner(on) { document.getElementById('install-banner')?.classList.toggle('hidden', !on); },
  show() { if (this.prompt && !localStorage.getItem('pwa_dismissed')) this.banner(true); },
  ask() {
    if (!this.prompt) return;
    this.prompt.prompt();
    this.prompt.userChoice.then((result) => { if (result.outcome === 'accepted') this.banner(false); this.prompt = null; });
  },
};
window.addEventListener('beforeinstallprompt', (event) => { event.preventDefault(); ftInstall.prompt = event; ftInstall.show(); });
window.addEventListener('appinstalled', () => { ftInstall.banner(false); ftInstall.prompt = null; });
