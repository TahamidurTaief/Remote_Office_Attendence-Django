/* The page side of the Android app. Loaded only there (templates/partials/native_app.html), before the other scripts.

   window.AndroidApp is AppBridge.java. An older app does not have every method, so each one is asked for before it is used. */
(function () {
  const bridge = window.AndroidApp;
  const can = (name) => Boolean(bridge) && typeof bridge[name] === 'function';
  const call = (name, ...values) => {
    try { return can(name) ? bridge[name](...values) : undefined; } catch (error) { console.error(error); return undefined; }
  };
  document.documentElement.classList.add('ft-app');

  // ── What lies on top of the page ──
  const LAYERS = '[role="dialog"], [role="alertdialog"], dialog[open], .ft-modal-backdrop, .fixed.inset-0';
  function shows(part) {
    const style = getComputedStyle(part);
    if (style.visibility === 'hidden' || style.pointerEvents === 'none' || Number(style.opacity) === 0) return false;
    const box = part.getBoundingClientRect();
    return box.width > 0 && box.height > 0 && box.right > 0 && box.bottom > 0 && box.left < innerWidth && box.top < innerHeight;
  }
  const layers = () => [...document.querySelectorAll(LAYERS)].filter(shows);

  // ── Back button of the phone: the app asks here first ──
  const stubborn = new Set(); // dialogs that stay open, like the lock screen. Back must not be stuck on them.
  function back() {
    stubborn.forEach((part) => { if (!part.isConnected || !shows(part)) stubborn.delete(part); });
    const layer = layers().filter((part) => !stubborn.has(part)).pop();
    if (layer) {
      const from = layer.contains(document.activeElement) ? document.activeElement : layer;
      from.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', code: 'Escape', bubbles: true, cancelable: true }));
      setTimeout(() => {
        if (layer.isConnected && shows(layer)) layer.querySelector('[aria-label^="Close"], [aria-label^="Dismiss"]')?.click();
        setTimeout(() => { if (layer.isConnected && shows(layer)) stubborn.add(layer); }, 350);
      }, 350);
    }
    const shell = document.body?.dataset.shellType;
    const homes = shell === 'staff' ? ['/staff/home/'] : shell ? ['/dashboard/', '/admin-panel/dashboard/'] : [];
    return JSON.stringify({ closed: Boolean(layer), home: homes[0] || '', atHome: !homes.length || homes.includes(location.pathname) });
  }

  // ── Pull to refresh: only from the very top, and not under a dialog ──
  function atTop(part) {
    if ((document.scrollingElement?.scrollTop || 0) > 0) return false;
    for (let item = part; item && item !== document.documentElement; item = item.parentElement) if (item.scrollTop > 0) return false;
    return true;
  }
  addEventListener('touchstart', (event) => {
    const part = event.target instanceof Element ? event.target : event.target?.parentElement;
    call('allowPull', event.touches.length === 1 && atTop(part) && !part?.closest('.leaflet-container, input[type="range"]') && !layers().length);
  }, { capture: true, passive: true });

  // ── Printing and files. A WebView does neither by itself ──
  if (can('print')) window.print = () => { call('print', document.title); };

  const blobs = new Map(); // the content policy does not let a page fetch its own blob: addresses
  if (can('saveStart')) {
    const create = URL.createObjectURL, revoke = URL.revokeObjectURL;
    URL.createObjectURL = (source) => {
      const address = create.call(URL, source);
      if (source instanceof Blob) blobs.set(address, source);
      return address;
    };
    URL.revokeObjectURL = (address) => { blobs.delete(address); revoke.call(URL, address); };
    document.addEventListener('click', (event) => {
      const link = event.target instanceof Element && event.target.closest('a[download]');
      if (!link || !/^(blob|data):/.test(link.href)) return;
      event.preventDefault();
      const blob = link.href.startsWith('data:') ? readData(link.href) : blobs.get(link.href);
      save(blob, link.download || 'download');
    }, true);
  }

  function readData(address) {
    const comma = address.indexOf(','), head = address.slice(5, comma), text = decodeURIComponent(address.slice(comma + 1));
    const type = head.split(';')[0] || 'text/plain';
    return new Blob([/;base64$/i.test(head) ? Uint8Array.from(atob(text), (sign) => sign.charCodeAt(0)) : text], { type });
  }
  function base64(bytes) {
    let text = '';
    for (let at = 0; at < bytes.length; at += 32768) text += String.fromCharCode.apply(null, bytes.subarray(at, at + 32768));
    return btoa(text);
  }
  async function save(blob, name) {
    const STEP = 393216; // a large report goes over in pieces, not as one huge string
    const file = blob && call('saveStart', String(name), blob.type || 'application/octet-stream');
    let good = Boolean(file);
    try {
      for (let at = 0; good && at < blob.size; at += STEP) good = call('saveChunk', file, base64(new Uint8Array(await blob.slice(at, at + STEP).arrayBuffer()))) === true;
    } catch (error) { good = false; }
    if (file) good = call('saveEnd', file, good) === true && good;
    if (!good) window.showToast?.('The file could not be saved. Try again.', 'error');
    return good;
  }

  // ── Feel ──
  document.addEventListener('click', (event) => {
    if (event.target instanceof Element && event.target.closest('.ft-btn-primary, .ft-btn-danger, .ft-bar-tab, button[type="submit"], [data-haptic]')) call('haptic');
  }, { capture: true, passive: true });
  const COPIED = 'input, textarea, [contenteditable], .select-text, .select-all, .ft-selectable, .font-mono, code, pre';
  addEventListener('contextmenu', (event) => { if (!(event.target instanceof Element && event.target.closest(COPIED))) event.preventDefault(); }, true);

  // ── Notifications: tell the server where this phone gets them ──
  const PUSH = 'ft_app_push';
  const ftApp = window.ftApp = {
    back, save,
    /* True when Firebase shows the news. Then the page must not show it a second time. */
    get pushed() { try { return localStorage.getItem(PUSH) === '1'; } catch (error) { return false; } },
    blocked(name) { return call('permissionState', name) === 'blocked'; },
    openSettings() { call('openSettings'); },
    async register() {
      const token = call('pushToken');
      let active = false;
      if (token) {
        try {
          const answer = await fetch('/notifications/push/app/', {
            method: 'POST', credentials: 'same-origin', body: new URLSearchParams({ token }),
            headers: { 'X-CSRFToken': document.querySelector('meta[name="csrf-token"]')?.content || '', Accept: 'application/json' },
          });
          active = answer.ok && (await answer.json()).active === true;
        } catch (error) { return; } // no line: what was true stays true
      }
      try { localStorage.setItem(PUSH, active ? '1' : '0'); } catch (error) { /* full */ }
    },
    /* Called by the app when a message arrives while it is open: the page fetches it now instead of in ten seconds. */
    news() { document.dispatchEvent(new CustomEvent('ft:news')); },
  };
  document.addEventListener('DOMContentLoaded', () => {
    if (document.querySelector('meta[name="ft-authenticated"]')?.content !== '1') return;
    call('signedIn'); // the app may now ask for notifications
    ftApp.register();
  });
})();
