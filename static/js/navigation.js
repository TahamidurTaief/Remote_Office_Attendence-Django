/* Moves between pages without a reload: links, forms, back and forward swap #ft-main-content, everything around it stays.

   One path for all of them: visit() or submit() -> htmx.ajax -> receive() -> show(). The server side is fieldtrack/partials.py.
   Not hx-boost itself: htmx 1.9 sends a boosted form even when the page has called preventDefault (every @submit.prevent).
   Opt out with hx-boost="false" on the element or around it, download, or target="_blank". */
(function () {
  const KEEP_MS = 30000;
  const OUTSIDE = /^\/(logout|login|admin|media|static|oauth)\/|\/(export|download|pdf)(\/|$)|\.(pdf|csv|xlsx|zip|apk|json|js)$/;
  const OFFLINE_PAGES = ['/staff/home/', '/staff/check-in/'];
  const pages = new Map();  // visited or prefetched pages of the last half minute; memory only
  const prefetching = new Map();
  let api, state = {}, depth = 0, request = 0, pending = null, here = location.pathname + location.search, skipPop = false;

  htmx.defineExtension('ft-navigation', { init(internal) { api = internal; } });
  const main = () => document.getElementById('ft-main-content');
  const shell = () => document.body.dataset.shellType || 'admin';
  const toast = (message, type) => window.showToast?.(message, type);
  const path = (url) => { const item = new URL(url, location.href); return item.pathname + item.search; };
  const index = () => history.state?.index || 0;
  const remember = () => history.replaceState({ ...history.state, ft: true, index: index(), y: window.scrollY }, '');

  function takes(url) {
    const target = new URL(url, location.href);
    return target.origin === location.origin && /^https?:$/.test(target.protocol) && !OUTSIDE.test(target.pathname) && !target.searchParams.has('export');
  }

  // Lets a form with unsaved input object. Returns false when it did; it calls go() after a yes.
  function mayLeave(go) {
    return window.dispatchEvent(new CustomEvent('ft:before-leave', { cancelable: true, detail: { go } }));
  }

  let signingIn = false;  // several answers may ask for the sign-in page at once; the first one decides
  function full(url, replace) {
    if (signingIn) return;
    signingIn = new URL(url, location.href).pathname === '/login/';
    if (replace) location.replace(url); else location.assign(url);
  }

  // Lists: a page marks its results with <div id="..." data-ft-results>. Filters, sorting and page numbers then replace only that.
  const results = () => [...(main()?.querySelectorAll('[data-ft-results][id]') || [])];
  const samePage = (url) => new URL(url, location.href).pathname === location.pathname;
  const busy = (on) => results().forEach((item) => { if (on) item.setAttribute('aria-busy', 'true'); else item.removeAttribute('aria-busy'); });

  // how: push | replace | none. y: where to scroll. part: only the results of this list.
  function visit(url, { how = 'push', y = 0, force = false, fresh = false, part = false } = {}) {
    if (!takes(url) || !main()) return full(url, how === 'replace');
    const target = new URL(url, location.href);
    if (pending === target.href) return undefined;
    if (!force && !mayLeave(() => visit(url, { how, y, force: true, fresh, part }))) return undefined;
    // Without a network the service worker still has these two, but only as whole pages.
    if (!navigator.onLine && shell() === 'staff' && OFFLINE_PAGES.includes(target.pathname) && how !== 'none') return full(url, how === 'replace');
    stop();
    const turn = ++request, key = target.pathname + target.search;
    if (key === here && how === 'push') how = 'replace';
    const known = !fresh && pages.get(key);
    if (known && Date.now() - known.at < KEEP_MS) return show(known.html, { url: target.href, how, y, turn, part, replay: true });
    if (!fresh && prefetching.has(key)) {
      pending = target.href;
      progress(true);
      return prefetching.get(key).then(() => {
        progress(false);
        if (turn !== request) return;
        pending = null;
        visit(url, { how, y, force: true, part, fresh: !pages.has(key) });
      });
    }
    pending = target.href;
    if (part) busy(true);
    return htmx.ajax('GET', key, {
      source: main(), target: main(), headers: { 'X-FT-Shell': shell(), 'HX-Boosted': 'true' },
      handler: (source, info) => receive(info, { url: target.href, how, y, turn, part }),
    }).catch(() => {});  // the failure is shown by the htmx:sendError listener
  }

  function submit(form, submitter, typing) {
    const action = submitter?.getAttribute('formaction') || form.getAttribute('action') || location.href;
    const method = (submitter?.getAttribute('formmethod') || form.getAttribute('method') || 'get').toLowerCase();
    if (method === 'get') {
      const target = new URL(action, location.href);
      const data = new FormData(form);
      if (submitter?.name) data.append(submitter.name, submitter.value);
      target.search = new URLSearchParams([...data].filter(([, value]) => typeof value === 'string'));
      return visit(target.href, { force: true, part: samePage(target) && results().length > 0, how: typing ? 'replace' : 'push' });
    }
    if (form.dataset.sending) return undefined;
    stop();
    const turn = ++request;
    pages.clear();
    form.dataset.sending = '1';
    const buttons = [...form.elements].filter((item) => item.type === 'submit' && !item.disabled);
    const finish = () => { delete form.dataset.sending; buttons.forEach((item) => { item.disabled = false; item.removeAttribute('aria-busy'); }); };
    form.addEventListener('htmx:afterRequest', finish, { once: true });
    const sent = htmx.ajax('POST', path(action), {
      source: form, target: main(), headers: { 'X-FT-Shell': shell(), 'HX-Boosted': 'true' },
      values: submitter?.name ? { [submitter.name]: submitter.value } : {},
      handler: (source, info) => {
        const answered = info.pathInfo.responsePath || path(action);
        // A page that came back without a redirect is the form with its errors: the address stays.
        const how = answered === path(action) && answered !== here ? 'none' : answered === here ? 'replace' : 'push';
        return receive(info, { url: new URL(answered, location.href).href, how, y: 0, turn, posted: true });
      },
    }).catch(() => {});
    buttons.forEach((item) => { item.disabled = true; });
    submitter?.setAttribute('aria-busy', 'true');
    return sent;
  }

  function stop() {
    pending = null;
    busy(false);
    if (main()) htmx.trigger(main(), 'htmx:abort');
  }

  function fire(header) {
    if (!header) return;
    let events;
    try { events = JSON.parse(header); } catch (error) { events = Object.fromEntries(header.split(',').map((name) => [name.trim(), null])); }
    Object.entries(events).forEach(([name, detail]) => htmx.trigger(document.body, name, detail && typeof detail === 'object' ? detail : { value: detail }));
  }

  function receive(info, { url, how, y, turn, posted, part }) {
    if (turn !== request) return undefined;
    pending = null;
    if (part) busy(false);
    const header = (name) => info.xhr.getResponseHeader(name);
    fire(header('HX-Trigger'));
    if (header('HX-Redirect')) return full(header('HX-Redirect'), how === 'replace');
    if (!header('X-FT-Page')) {
      if (!posted) return full(url, how === 'replace');
      toast('The server did not answer as expected. Reload the page and check whether it was saved.', 'error');
      return undefined;
    }
    const answered = info.pathInfo.responsePath;
    if (answered && !posted) {
      const target = new URL(answered, location.href);
      target.hash = new URL(url).hash;
      url = target.href;
    }
    if (!posted && info.xhr.status === 200) keep(path(url), info.xhr.responseText);
    return show(info.xhr.responseText, { url, how, y, turn, part: part && info.xhr.status === 200 });
  }

  function keep(key, html) {
    pages.set(key, { html, at: Date.now() });
    if (pages.size > 12) pages.delete(pages.keys().next().value);
  }

  function record(how, url) {
    if (how === 'push') history.pushState({ ft: true, index: index() + 1, y: 0 }, '', url);
    else if (how === 'replace') history.replaceState({ ft: true, index: index(), y: 0 }, '', url);
    here = location.pathname + location.search;
    depth = index();
  }

  // The field that has the focus, with its caret and what was typed since, for when it is swapped away. Returns how to put it back.
  function keepFocus(area) {
    const field = document.activeElement;
    if (!field || !area.contains(field) || field === area) return () => {};
    const { id, name, value } = field, tag = field.tagName.toLowerCase();
    let caret = null;
    try { caret = [field.selectionStart, field.selectionEnd]; } catch (error) { /* this type of input has none */ }
    return (fresh) => {
      const same = (id && document.getElementById(id)) || (name && fresh.querySelector(`${tag}[name="${CSS.escape(name)}"]`));
      if (!same || !fresh.contains(same)) return;
      if (tag === 'textarea' || (tag === 'input' && caret && caret[0] !== null)) same.value = value;
      same.focus({ preventScroll: true });
      try { if (caret && caret[0] !== null) same.setSelectionRange(...caret); } catch (error) { /* as above */ }
    };
  }

  // The results of a list. False when the answer does not have the same parts.
  function showPart(parsed, next, url, how) {
    const pairs = results().map((old) => [old, parsed.getElementById(old.id)]);
    if (!pairs.length || pairs.some(([, fresh]) => !fresh)) return false;
    if (how === 'push') remember();
    record(how, url);
    pairs.forEach(([old, fresh]) => {
      const focusAgain = keepFocus(old);
      const settle = api.makeSettleInfo(old);
      api.selectAndSwap('outerHTML', old, old, fresh.outerHTML, settle);
      settle.tasks.forEach((task) => task.call());
      const shown = document.getElementById(old.id);
      if (window.lucide) lucide.createIcons({ root: shown });
      htmx.trigger(shown, 'htmx:afterSettle', { target: shown, elt: shown });
      setTimeout(() => focusAgain(shown), 0);  // after Alpine has filled the new fields
    });
    const top = document.getElementById(pairs[0][0].id);
    if (how === 'push' && top.getBoundingClientRect().top < 0) top.scrollIntoView({ block: 'start' });
    apply({ ...next, heading: state.heading });
    const said = document.getElementById('ft-announcer');
    if (said) said.textContent = 'Results updated';
    return true;
  }

  async function show(html, { url, how, y, turn, replay, part }) {
    const parsed = new DOMParser().parseFromString(html, 'text/html');
    const data = parsed.getElementById('ft-page-state');
    if (!data) { full(url, true); return; }
    await ftPage.load(parsed);
    if (turn !== request) return;
    const next = JSON.parse(data.textContent), content = main();
    if (replay) next.messages = [];
    if (part && showPart(parsed, next, url, how)) return;
    const typed = part && document.activeElement?.name ? document.activeElement : null;

    if (how !== 'none') remember();
    if (window.Chart) content.querySelectorAll('canvas').forEach((canvas) => Chart.getChart(canvas)?.destroy());
    ftPage.close();
    window.dispatchEvent(new CustomEvent('ft:leave'));
    document.getElementById('modal-container')?.replaceChildren();  // dialogs of the page that is left
    document.body.style.overflow = '';
    content.dataset.swapping = '1';
    const settle = api.makeSettleInfo(content);
    api.selectAndSwap('innerHTML', content, content, html, settle);
    record(how, url);
    ftPage.run(content);
    settle.tasks.forEach((task) => task.call());
    delete content.dataset.swapping;
    apply(next);
    if (window.lucide) lucide.createIcons({ root: content });
    const detail = { target: content, elt: content };
    htmx.trigger(content, 'htmx:afterSwap', detail);
    htmx.trigger(content, 'htmx:afterSettle', detail);
    skeleton(false);
    place(content, new URL(url).hash, y);
    const again = typed && [...content.querySelectorAll('input, select')].find((item) => item.name === typed.name);
    if (again) { again.focus(); if (again.setSelectionRange && /text|search/.test(again.type)) again.setSelectionRange(again.value.length, again.value.length); }
  }

  function place(content, hash, y) {
    const anchor = hash.length > 1 && document.getElementById(decodeURIComponent(hash.slice(1)));
    if (anchor) anchor.scrollIntoView(); else window.scrollTo(0, y);
    content.scrollTop = 0;
    const wrong = content.querySelector('[aria-invalid="true"]:not([type=hidden])');
    const field = wrong || content.querySelector('[autofocus]');
    (field || content).focus({ preventScroll: !wrong });
    content.classList.remove('ft-enter');
    void content.offsetWidth;
    content.classList.add('ft-enter');
  }

  // Everything around the content that depends on the page.
  function apply(next) {
    state = next;
    document.title = next.title;
    const said = document.getElementById('ft-announcer');
    if (said) said.textContent = next.heading;
    document.querySelectorAll('[data-page-heading]').forEach((item) => { item.textContent = next.heading; });
    document.querySelectorAll('[data-audit-link]').forEach((item) => { item.href = next.audit; });
    window.dispatchEvent(new CustomEvent('ft:page', { detail: next }));
    tabs(next.tab);
    next.messages.forEach((item) => toast(item.text, item.type));
  }

  function tabs(active) {
    const bar = document.getElementById('ft-mobile-bottom-nav');
    if (!bar) return;
    bar.querySelectorAll('[data-tab]').forEach((item) => {
      if (item.dataset.tab === active) item.setAttribute('aria-current', 'page'); else item.removeAttribute('aria-current');
    });
    bar.dataset.active = active;
  }

  // ── Thin progress bar, shown for what takes longer than a blink ──
  let running = 0, barTimer, slowTimer;
  function progress(on, share) {
    const bar = document.getElementById('ft-progress');
    if (!bar) return;
    if (share !== undefined) { bar.style.setProperty('--share', share); return; }
    running = Math.max(0, running + (on ? 1 : -1));
    clearTimeout(barTimer);
    if (running) barTimer = setTimeout(() => bar.classList.add('is-on'), 120);
    else { bar.classList.remove('is-on'); bar.style.removeProperty('--share'); }
  }
  function skeleton(on) {
    clearTimeout(slowTimer);
    const cover = document.getElementById('ft-nav-skeleton');
    if (cover && !on) cover.classList.add('hidden');
    if (cover && on) slowTimer = setTimeout(() => cover.classList.remove('hidden'), 300);
  }

  document.addEventListener('htmx:beforeSend', (event) => {
    progress(true);
    if (event.detail.elt === main()) skeleton(true);
  });
  document.addEventListener('htmx:afterRequest', (event) => {
    progress(false);
    if (event.detail.elt === main()) skeleton(false);
  });
  document.addEventListener('htmx:xhr:progress', (event) => {
    if (event.detail.lengthComputable && event.target.dataset?.sending) progress(true, event.detail.loaded / event.detail.total);
  });
  ['htmx:sendError', 'htmx:timeout'].forEach((name) => document.addEventListener(name, (event) => {
    const mine = event.detail.elt === main() || (event.detail.elt.dataset?.sending && !event.detail.elt.dataset.ftRow);
    if (!mine) return;
    pending = null;
    busy(false);
    toast(navigator.onLine ? 'The server cannot be reached. Try again in a moment.' : 'You are offline. This page stays open.', 'error');
  }));
  document.addEventListener('htmx:beforeRequest', (event) => { if (event.detail.requestConfig.verb !== 'get') pages.clear(); });

  // Answers to other htmx requests: a redirect stays inside the shell, and shared events work everywhere.
  document.addEventListener('htmx:beforeOnLoad', (event) => {
    const { xhr } = event.detail;
    const target = xhr.getResponseHeader('HX-Redirect');
    if (!target && xhr.getResponseHeader('HX-Refresh') !== 'true') return;
    if (target && !takes(target)) return;
    event.preventDefault();
    pages.clear();
    fire(xhr.getResponseHeader('HX-Trigger'));
    if (target) visit(target, { force: true, fresh: true }); else reload();
  });
  // hx-push-url: htmx says so, the entry is ours. Typing replaces, everything else adds a step to go back to.
  document.addEventListener('htmx:pushedIntoHistory', (event) => {
    const url = event.detail.path;
    if (path(url) === here) return;
    remember();
    if (document.activeElement?.matches('input[type=search], input[type=text], input:not([type])')) history.replaceState({ ft: true, index: index(), y: 0 }, '', url);
    else history.pushState({ ft: true, index: index() + 1, y: 0 }, '', url);
    here = location.pathname + location.search;
    depth = index();
  });
  document.addEventListener('htmx:replacedInHistory', (event) => {
    history.replaceState({ ft: true, index: index(), y: 0 }, '', event.detail.path);
    here = location.pathname + location.search;
  });
  document.addEventListener('ft:toast', (event) => toast(event.detail.message, event.detail.type || 'success'));
  document.addEventListener('ft:close-modal', (event) => window.dispatchEvent(new CustomEvent('close-modal', { detail: event.detail })));
  document.addEventListener('ft:refresh-list', () => reload());
  document.addEventListener('ft:counts', (event) => Object.entries(event.detail).forEach(([name, count]) => {
    if (name !== 'elt') document.querySelectorAll(`[data-ft-count="${CSS.escape(name)}"]`).forEach((item) => { item.textContent = count; });
  }));

  // ── A change inside a row (fieldtrack/hx.py: changed, refused) ──
  // data-ft-inline: a field with hx-post. The new value shows at once. The page's own default is what the server knows,
  // so a refusal or a lost connection puts it back. data-ft-choices: the <template> or other select with the same choices, one for all.
  const inline = (event) => event.target.closest?.('[data-ft-inline]');
  window.ftFill = function (field) {
    const choices = field?.dataset.ftChoices && document.getElementById(field.dataset.ftChoices);
    if (!choices) return;
    delete field.dataset.ftChoices;
    const known = new Set([...field.options].map((item) => item.value));
    const items = [...(choices.content || choices).querySelectorAll('option')].filter((item) => !known.has(item.value));
    field.append(...items.map((item) => new Option(item.text, item.value)));
  };
  ['pointerdown', 'focusin'].forEach((name) => document.addEventListener(name, (event) => ftFill(event.target.closest?.('select[data-ft-choices]'))));
  function settle(field, saved) {
    if (field.type === 'checkbox') { if (saved) field.defaultChecked = field.checked; else field.checked = field.defaultChecked; }
    else if (field.options) [...field.options].forEach((item) => { if (saved) item.defaultSelected = item.selected; else item.selected = item.defaultSelected; });
    else if (saved) field.defaultValue = field.value; else field.value = field.defaultValue;
  }
  document.addEventListener('htmx:afterRequest', (event) => {
    const { elt, xhr, successful } = event.detail;
    if (!elt.matches?.('[data-ft-inline], [data-ft-row]')) return;
    if (elt.matches('[data-ft-inline]')) settle(elt, successful);
    if (!successful && !xhr.getResponseHeader?.('HX-Trigger')) {
      toast(xhr.status === 403 || xhr.status === 404 ? 'You may not change this.' : navigator.onLine ? 'It was not saved. Try again.' : 'You are offline. Nothing was changed.', 'error');
    }
  });
  // <form data-ft-row="#leave-row-7">: the answer is that row. A row that is no longer there gets the whole page back.
  // The button says it when the form serves several rows.
  const rowOf = (form, submitter) => submitter?.dataset.ftRow || form.dataset.ftRow;
  function rowForm(form, submitter) {
    if (form.dataset.sending) return;
    form.dataset.sending = '1';
    submitter?.setAttribute('aria-busy', 'true');
    form.addEventListener('htmx:afterRequest', () => { delete form.dataset.sending; submitter?.removeAttribute('aria-busy'); }, { once: true });
    htmx.ajax('POST', path(submitter?.getAttribute('formaction') || form.getAttribute('action')), { source: form, target: rowOf(form, submitter), swap: 'outerHTML' }).catch(() => {});
  }

  function reload() { pages.clear(); visit(location.href, { how: 'none', y: window.scrollY, force: true, fresh: true }); }

  // Page scripts that save with fetch() change data too.
  const send = window.fetch;
  window.fetch = function (input, options) {
    const method = (options?.method || input?.method || 'GET').toUpperCase();
    if (method !== 'GET' && method !== 'HEAD') pages.clear();
    return send.apply(this, arguments);
  };

  // ── Links and forms, after the page's own handlers had their say ──
  function link(event) {
    const item = event.target.closest?.('a[href]');
    if (!item || item.hasAttribute('download') || (item.target && item.target !== '_self') || item.closest('[hx-boost="false"]')) return null;
    if (item.hasAttribute('hx-get') || item.hasAttribute('hx-post') || item.hasAttribute('hx-delete') || !takes(item.href)) return null;
    return item;
  }
  document.addEventListener('click', (event) => {
    if (event.defaultPrevented || event.button !== 0 || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    const item = link(event);
    if (!item) return;
    if (item.hash && path(item.href) === here) return;  // a place on this page
    if (item.getAttribute('href').startsWith('#')) return;
    event.preventDefault();
    // The tab bar switches between places instead of going deeper: back leaves it.
    visit(item.href, { how: item.closest('#ft-mobile-bottom-nav') ? 'replace' : 'push', part: samePage(item.href) && !!item.closest('[data-ft-results]') });
  });

  // Filters work while typing. Each request cancels the one before it. data-ft-results="submit": only with the button.
  let typing;
  function live(event) {
    const { form } = event.target;
    if (!form || !main()?.contains(form) || (form.getAttribute('method') || 'get').toLowerCase() !== 'get' || form.hasAttribute('hx-get')) return;
    const parts = results();
    if (!parts.length || parts.some((item) => item.dataset.ftResults === 'submit') || !samePage(form.getAttribute('action') || location.href)) return;
    const text = event.target.matches('input[type=text], input[type=search], input:not([type])');
    if (text !== (event.type === 'input')) return;
    clearTimeout(typing);
    typing = setTimeout(() => { if (form.isConnected) submit(form, null, text); }, text ? 300 : 0);
  }
  document.addEventListener('input', live);
  document.addEventListener('change', live);
  document.addEventListener('submit', (event) => {
    const form = event.target;
    if (event.defaultPrevented || form.closest('[hx-boost="false"]') || ['hx-get', 'hx-post', 'hx-put', 'hx-patch', 'hx-delete'].some((name) => form.hasAttribute(name))) return;
    const goal = event.submitter?.getAttribute('formtarget') || form.getAttribute('target');
    if ((goal && goal !== '_self') || form.getAttribute('method') === 'dialog') return;
    if (!takes(event.submitter?.getAttribute('formaction') || form.getAttribute('action') || location.href)) return;
    event.preventDefault();
    if (rowOf(form, event.submitter) && document.querySelector(rowOf(form, event.submitter))) rowForm(form, event.submitter);
    else submit(form, event.submitter);
  });

  // ── Back and forward ──
  history.scrollRestoration = 'manual';
  history.replaceState({ ft: true, index: index(), y: history.state?.y || 0 }, '');
  depth = index();
  window.addEventListener('popstate', (event) => {
    if (skipPop) { skipPop = false; return; }
    const url = location.pathname + location.search;
    if (url === here) return;  // only the #part changed
    const target = location.href, y = event.state?.y || 0, step = index() - depth;
    if (!mayLeave(() => history.go(step || -1))) { skipPop = true; history.go(-step || 1); return; }
    depth = index();
    visit(target, { how: 'none', y, force: true });
  });
  window.addEventListener('pagehide', remember);

  // ── Prefetch: pages of the menu, after a moment of intent ──
  function prefetch(item) {
    const key = path(item.href);
    if (key === here || prefetching.size >= 2 || prefetching.has(key) || navigator.connection?.saveData || /report/.test(key)) return;
    if (Date.now() - (pages.get(key)?.at || 0) < KEEP_MS) return;
    const job = send(key, { credentials: 'same-origin', headers: { 'HX-Request': 'true', 'HX-Target': 'ft-main-content', 'X-FT-Shell': shell(), 'X-FT-Prefetch': '1' } })
      .then(async (answer) => { if (answer.ok && !answer.redirected && answer.headers.get('X-FT-Page')) keep(key, await answer.text()); })
      .catch(() => {}).finally(() => prefetching.delete(key));
    prefetching.set(key, job);
  }
  const menu = (event) => { const item = event.target.closest?.('#ft-sidebar-nav a[href], #ft-mobile-bottom-nav a[href]'); return item && takes(item.href) ? item : null; };
  let intent;
  document.addEventListener('mouseover', (event) => {
    clearTimeout(intent);
    const item = menu(event);
    if (item) intent = setTimeout(() => prefetch(item), 200);
  }, { passive: true });
  document.addEventListener('touchstart', (event) => { const item = menu(event); if (item) prefetch(item); }, { passive: true });

  document.addEventListener('DOMContentLoaded', () => {
    const data = document.getElementById('ft-page-state');
    if (!data) return;
    const first = JSON.parse(data.textContent);
    state = first;
    tabs(first.tab);
    setTimeout(() => first.messages.forEach((item) => toast(item.text, item.type)), 0);
    if (history.state?.y) window.scrollTo(0, history.state.y);
    if (window.lucide) lucide.createIcons();
  });

  // Check-in has to open without a network, but only whole pages are kept for that, and inside the shell no whole page is loaded.
  window.addEventListener('load', () => {
    if (shell() !== 'staff' || !navigator.serviceWorker?.controller) return;
    setTimeout(() => OFFLINE_PAGES.filter((item) => item !== location.pathname).forEach((item) =>
      send(item, { credentials: 'same-origin', headers: { 'X-FT-Prefetch': '1' } }).catch(() => {})), 4000);
  });

  window.ftNavigation = {
    visit, reload,
    back(home) { if (index() > 0) history.back(); else visit(home, { how: 'replace' }); },
    get canGoBack() { return index() > 0; },
    // Puts the state of a page into its address (an open tab), so a reload and a shared link show the same. No step to go back to.
    mark(name, value) {
      const target = new URL(location.href);
      target.searchParams.set(name, value);
      history.replaceState(history.state, '', target);
      here = location.pathname + location.search;
    },
    get state() { return state; },
  };
})();
