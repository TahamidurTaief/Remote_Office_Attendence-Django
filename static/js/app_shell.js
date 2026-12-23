/* Shell-wide Alpine stores (history, zoom) and the top progress bar. */
document.addEventListener('alpine:init', () => {
  Alpine.store('navHistory', {
    backStack: JSON.parse(sessionStorage.getItem('auth_back_stack') || '[]'),
    forwardStack: JSON.parse(sessionStorage.getItem('auth_forward_stack') || '[]'),
    canGoBack() {
      return this.backStack.length > 1;
    },
    canGoForward() {
      return this.forwardStack.length > 0;
    },
    goBack() {
      if (this.canGoBack()) {
        const current = this.backStack.pop();
        this.forwardStack.unshift(current);
        sessionStorage.setItem('auth_back_stack', JSON.stringify(this.backStack));
        sessionStorage.setItem('auth_forward_stack', JSON.stringify(this.forwardStack));
        window.location.href = this.backStack[this.backStack.length - 1];
      } else {
        window.history.back();
      }
    },
    goForward() {
      if (this.canGoForward()) {
        const next = this.forwardStack.shift();
        this.backStack.push(next);
        sessionStorage.setItem('auth_back_stack', JSON.stringify(this.backStack));
        sessionStorage.setItem('auth_forward_stack', JSON.stringify(this.forwardStack));
        window.location.href = next;
      } else {
        window.history.forward();
      }
    }
  });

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

(function() {
  const authPathsToSkip = ['/accounts/login/', '/accounts/logout/', '/login/', '/logout/', '/verify/', '/mfa/', '/search/'];
  function isAuthPage(url) {
    return authPathsToSkip.some(path => url.includes(path));
  }

  const currentUrl = window.location.pathname + window.location.search;
  if (isAuthPage(currentUrl)) return;

  let backStack = JSON.parse(sessionStorage.getItem('auth_back_stack') || '[]');
  let forwardStack = JSON.parse(sessionStorage.getItem('auth_forward_stack') || '[]');

  if (backStack.length === 0) {
    backStack.push(currentUrl);
  } else {
    const lastPage = backStack[backStack.length - 1];
    if (lastPage !== currentUrl) {
      const fwdIndex = forwardStack.indexOf(currentUrl);
      if (fwdIndex !== -1) {
        const itemsToMove = forwardStack.slice(0, fwdIndex + 1);
        backStack.push(...itemsToMove);
        forwardStack = forwardStack.slice(fwdIndex + 1);
      } else {
        backStack.push(currentUrl);
        forwardStack = [];
      }
    }
  }

  sessionStorage.setItem('auth_back_stack', JSON.stringify(backStack));
  sessionStorage.setItem('auth_forward_stack', JSON.stringify(forwardStack));
})();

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

// Global Google-Style Loader Controller for HTMX & Page Navigation
(function() {
  let loaderTimer = null;
  let badgeTimer = null;
  let hideTimer = null;
  let resetTimer = null;
  let currentWidth = 0;

  function startLoader() {
    const loader = document.getElementById('ft-global-loader');
    const bar = document.getElementById('ft-global-loader-bar');
    const shimmer = document.getElementById('ft-global-loader-shimmer');
    const badge = document.getElementById('ft-global-loading-badge');
    const ping = document.getElementById('ft-global-loading-ping');
    if (!loader || !bar) return;

    if (hideTimer) clearTimeout(hideTimer);
    if (resetTimer) clearTimeout(resetTimer);

    loader.style.opacity = '1';
    shimmer?.classList.add('animate-shimmer');
    currentWidth = 15;
    bar.style.width = currentWidth + '%';

    if (loaderTimer) clearInterval(loaderTimer);
    loaderTimer = setInterval(() => {
      if (currentWidth < 88) {
        currentWidth += Math.random() * 6 + 2;
        bar.style.width = currentWidth + '%';
      }
    }, 180);

    if (badgeTimer) clearTimeout(badgeTimer);
    badgeTimer = setTimeout(() => {
      if (badge && loader.style.opacity === '1') {
        badge.style.opacity = '1';
        badge.style.transform = 'translateY(0)';
        ping?.classList.add('animate-ping');
      }
    }, 1200);
  }

  function stopLoader() {
    const loader = document.getElementById('ft-global-loader');
    const bar = document.getElementById('ft-global-loader-bar');
    const shimmer = document.getElementById('ft-global-loader-shimmer');
    const badge = document.getElementById('ft-global-loading-badge');
    const ping = document.getElementById('ft-global-loading-ping');
    if (!loader || !bar) return;

    if (loaderTimer) clearInterval(loaderTimer);
    if (badgeTimer) clearTimeout(badgeTimer);
    if (hideTimer) clearTimeout(hideTimer);
    if (resetTimer) clearTimeout(resetTimer);

    bar.style.width = '100%';

    if (badge) {
      badge.style.opacity = '0';
      badge.style.transform = 'translateY(-8px)';
    }
    ping?.classList.remove('animate-ping');

    hideTimer = setTimeout(() => {
      loader.style.opacity = '0';
      resetTimer = setTimeout(() => {
        bar.style.width = '0%';
        currentWidth = 0;
        shimmer?.classList.remove('animate-shimmer');
      }, 300);
    }, 200);
  }

  // HTMX Event Lifecycle
  document.addEventListener('htmx:configRequest', startLoader);
  document.addEventListener('htmx:afterRequest', stopLoader);
  document.addEventListener('htmx:responseError', stopLoader);
  document.addEventListener('htmx:timeout', stopLoader);

  // Standard Navigation Lifecycle
  window.addEventListener('beforeunload', startLoader);
  window.addEventListener('pageshow', stopLoader);
})();
