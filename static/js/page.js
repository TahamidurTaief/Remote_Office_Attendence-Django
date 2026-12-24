/* Page lifecycle. Loaded in <head>, before anything that uses it.

   Pages are swapped into #ft-main-content without a reload (static/js/navigation.js), so DOMContentLoaded fires once a day,
   not once a page. A script in a page or fragment is written like this:

     <script data-ft-page>
       var total = 0;                                    // var or function, never let/const: the script runs on every visit
       ftPage.ready(() => {...});                        // the content is there and Alpine has started
       ftPage.on(window, 'online', refresh);             // the four below are undone when the page is left
       ftPage.every(1000, tick);  ftPage.after(500, once);  ftPage.leave(() => chart.destroy());
     </script>

   Only scripts marked data-ft-page run in swapped content. <script src> files load once per session of the shell. */
(function () {
  const done = new WeakSet();
  const loaded = new Map();
  const scopes = new Set();
  const named = new Map();

  class Scope {
    constructor(root) { this.root = root; this.undo = []; scopes.add(this); }
    add(fn) { this.undo.push(fn); }
    run(fn) {
      const before = running;
      running = this;
      try { return fn(); } finally { running = before; }
    }
    close() {
      scopes.delete(this);
      this.undo.splice(0).reverse().forEach((fn) => { try { fn(); } catch (error) { console.error(error); } });
    }
  }
  let running = null;
  let page = new Scope(document);
  const scope = () => running || page;
  const address = (src) => new URL(src, document.baseURI).href;

  const ftPage = window.ftPage = {
    // For values inside HTML built by hand: `<b>${ftPage.text(name)}</b>`. Names and reasons are typed by people.
    text(value) { return String(value ?? '').replace(/[&<>"']/g, (sign) => `&#${sign.charCodeAt(0)};`); },
    ready(fn) {
      const mine = scope();
      const start = () => { if (scopes.has(mine)) mine.run(fn); };
      if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', start, { once: true });
      else setTimeout(start, 0);  // after Alpine, which starts new content in a microtask
    },
    on(target, type, fn, options) {
      if (!target) return;
      target.addEventListener(type, fn, options);
      scope().add(() => target.removeEventListener(type, fn, options));
    },
    every(ms, fn) { const id = setInterval(fn, ms); scope().add(() => clearInterval(id)); return id; },
    after(ms, fn) { const id = setTimeout(fn, ms); scope().add(() => clearTimeout(id)); return id; },
    leave(fn) { scope().add(fn); },
    // The same as ready + leave, for a part of a page that may be set up again: the earlier one is undone first.
    register(name, init, destroy) {
      named.get(name)?.();
      const mine = scope();
      let active = false;
      const stop = () => { if (active) { active = false; destroy?.(); } if (named.get(name) === stop) named.delete(name); };
      named.set(name, stop);
      mine.add(stop);
      this.ready(() => { if (named.get(name) === stop) { active = true; init(); } });
    },
    // Alpine.data() in files that may load after Alpine has started.
    alpine(fn) {
      if (window.Alpine?.version && document.body?._x_dataStack) fn();
      else document.addEventListener('alpine:init', fn, { once: true });
    },

    // Used by navigation.js
    async load(root) {
      for (const script of root.querySelectorAll('script[src]')) {
        const src = address(script.getAttribute('src'));
        if (!loaded.has(src)) {
          loaded.set(src, new Promise((resolve) => {
            const copy = document.createElement('script');
            [...script.attributes].forEach((item) => { if (item.name !== 'defer' && item.name !== 'async') copy.setAttribute(item.name, item.value); });
            copy.onload = resolve;
            copy.onerror = () => { loaded.delete(src); console.error(`Not loaded: ${src}`); resolve(); };
            document.head.append(copy);
          }));
        }
        await loaded.get(src);
      }
    },
    run(root) {
      const scripts = root.matches?.('script') ? [root] : [...root.querySelectorAll('script')];
      const fresh = scripts.filter((script) => script.hasAttribute('data-ft-page') && !script.src && !done.has(script));
      if (!fresh.length) return;
      const mine = root.id === 'ft-main-content' ? page : new Scope(root);
      fresh.forEach((script) => {
        const copy = document.createElement('script');
        [...script.attributes].forEach((item) => copy.setAttribute(item.name, item.value));
        copy.textContent = script.textContent;
        done.add(script).add(copy);
        mine.run(() => script.replaceWith(copy));  // runs here and now
      });
    },
    sweep() { [...scopes].forEach((item) => { if (item !== page && !item.root.isConnected) item.close(); }); },
    close() {
      const old = page;
      page = new Scope(document);
      [...scopes].forEach((item) => { if (item !== page && item !== old) item.close(); });
      old.close();
    },
    // How much the current page has registered. For tests.
    get open() { return [...scopes].reduce((sum, item) => sum + item.undo.length, 0); },

    /* The "Go to page" field of a list. */
    jump(field) {
      const page = Math.min(Math.max(parseInt(field.value, 10) || 1, 1), Number(field.max)), url = field.dataset.baseUrl + page, target = field.dataset.hxTarget;
      field.value = page;
      if (target && window.htmx) htmx.ajax('GET', url, { target, select: field.dataset.hxSelect || target, swap: field.dataset.hxSwap || 'outerHTML' });
      else ftPage.visit(url);
    },
    visit(url, options) { window.ftNavigation ? ftNavigation.visit(url, options) : window.location.assign(url); },
    reload() { window.ftNavigation ? ftNavigation.reload() : window.location.reload(); },
  };

  // htmx is loaded with "defer". This runs before it looks at the page, because it was registered first.
  document.addEventListener('DOMContentLoaded', () => {
    htmx.config.historyEnabled = false;    // navigation.js owns the history; nothing of a page is written to localStorage
    htmx.config.historyCacheSize = 0;
    htmx.config.selfRequestsOnly = true;
    htmx.config.allowScriptTags = false;   // see run() above
    htmx.config.allowEval = false;

    // The parser has run everything in the first page itself.
    document.querySelectorAll('script').forEach((script) => {
      done.add(script);
      if (script.src) loaded.set(address(script.getAttribute('src')), Promise.resolve());
    });
    // Fragments swapped by hx-get and the like
    document.addEventListener('htmx:load', async (event) => {
      const part = event.detail.elt;
      if (part === document.body || part.closest?.('#ft-main-content')?.dataset.swapping) return;
      await ftPage.load(part);
      if (part.isConnected) ftPage.run(part);
      ftPage.sweep();
    });
  }, { once: true });

  try { localStorage.removeItem('htmx-history-cache'); } catch (error) { /* private mode */ }
})();
