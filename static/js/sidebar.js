/* Sidebar behaviour: accordion, search, keyboard navigation, mobile drawer, flyouts and pins. */
document.addEventListener('alpine:init', () => {
  const read = (key) => { try { return localStorage.getItem(key); } catch (e) { return null; } };
  const write = (key, value) => { try { localStorage.setItem(key, value); } catch (e) { /* private mode */ } };
  const wide = window.matchMedia('(min-width: 1024px)');
  const still = window.matchMedia('(prefers-reduced-motion: reduce)');

  Alpine.data('ftSidebar', (active) => ({
    collapsed: read('ft_sidebar') === 'collapsed' && wide.matches,
    mobileOpen: false,
    query: '',
    noResults: false,
    // The group holding the current page always opens; otherwise the last one the user opened.
    openGroup: active.group || read('ft_sidebar_group') || '',
    openNested: active.nested || read('ft_sidebar_nested') || '',
    flyout: '',
    returnFocus: null,
    stop: null,

    init() {
      const nav = this.$el.querySelector('#ft-sidebar-nav');
      const aside = this.$el.querySelector('aside');
      this.drawPins();
      nav.querySelectorAll('[data-nav-item]').forEach((item) => { item.tabIndex = -1; });
      this.$watch('query', () => this.filter());
      this.$nextTick(() => {
        const current = nav.querySelector('[aria-current="page"]') || nav.querySelector('[data-nav-item]');
        if (current) current.tabIndex = 0;
        const saved = parseInt(sessionStorage.getItem('ft_sidebar_scroll'), 10);
        if (saved) nav.scrollTop = saved;
        if (window.lucide) window.lucide.createIcons({ root: this.$el });
        // The first paint is already right; only what people do from here on moves.
        requestAnimationFrame(() => requestAnimationFrame(() => aside.classList.add('is-ready')));
      });

      const listeners = new AbortController();
      const { signal } = listeners;
      this.stop = () => listeners.abort();
      window.addEventListener('ft:page', (event) => this.showPage(event.detail), { signal });
      window.addEventListener('ft:badges', (event) => this.showBadges(event.detail), { signal });
      window.addEventListener('pagehide', () => this.keepScroll(), { signal });
      wide.addEventListener('change', () => {
        this.collapsed = wide.matches && read('ft_sidebar') === 'collapsed';
        this.flyout = '';
        this.closeDrawer();
      }, { signal });
      this.$el.addEventListener('click', (event) => {
        const pin = event.target.closest('[data-pin]');
        if (pin) this.togglePin(pin);
      });
      aside.addEventListener('pointerover', (event) => this.showTip(event.target));
      aside.addEventListener('pointerleave', () => this.showTip(null));
      aside.addEventListener('focusin', (event) => this.showTip(event.target.matches(':focus-visible') ? event.target : null));
      aside.addEventListener('focusout', () => this.showTip(null));
    },

    destroy() { this.stop?.(); },

    keepScroll() {
      const nav = document.getElementById('ft-sidebar-nav');
      if (nav) sessionStorage.setItem('ft_sidebar_scroll', nav.scrollTop);
    },

    // Name of an icon in the narrow sidebar.
    showTip(target) {
      const item = this.collapsed && !this.flyout && target?.closest('.ft-nav-item, [data-tip], [data-pinned-section] a');
      const tip = this.$refs.tip;
      tip.classList.toggle('is-on', Boolean(item));
      if (!item) return;
      const count = item.querySelector('.ft-badge-pill')?.textContent;
      tip.textContent = (item.dataset.tip || item.querySelector('.ft-nav-label').textContent) + (count ? ` (${count})` : '');
      const box = item.getBoundingClientRect();
      tip.style.top = `${box.top + (box.height - tip.offsetHeight) / 2}px`;
    },

    // Another page is open now (navigation.js): mark its entry, open its group, refresh the counters.
    showPage({ nav, badges }) {
      this.$root.querySelectorAll('[data-key]').forEach((row) => {
        const active = row.dataset.key === nav.key && !row.closest('[data-pinned-section]');
        const link = row.querySelector('a[data-nav-item]');
        (row.classList.contains('ft-submenu-item') ? row : link).classList.toggle('active', active);
        if (active) link.setAttribute('aria-current', 'page'); else link.removeAttribute('aria-current');
      });
      const mark = (name, id) => this.$root.querySelectorAll(`[data-nav-${name}]`).forEach((item) =>
        item.querySelector('button').classList.toggle('has-active', item.getAttribute(`data-nav-${name}`) === id));
      mark('group', nav.group);
      mark('nested', nav.nested);
      this.showBadges(badges);
      if (nav.group) this.openGroup = nav.group;
      if (nav.nested) this.openNested = nav.nested;
      this.flyout = '';
      this.query = '';
      this.reveal(this.$root.querySelector('#ft-sidebar-nav [aria-current="page"]'));
      if (this.mobileOpen) { this.returnFocus = null; this.closeDrawer(); }
    },

    showBadges(badges) {
      this.$root.querySelectorAll('[data-key], [data-nav-group], [data-nav-nested]').forEach((item) => {
        const holder = item.dataset.key ? item.querySelector('a') : item.querySelector('button');
        const count = badges[item.dataset.key || item.dataset.navGroup || item.dataset.navNested];
        let pill = holder.querySelector('.ft-badge-pill');
        if (!count) { pill?.remove(); return; }
        if (!pill) {
          pill = document.createElement('span');
          pill.className = 'ft-badge-pill';
          holder.querySelector('.ft-nav-label').after(pill);
        }
        pill.textContent = count;
      });
    },

    // Drawn here because fifty of them would make every page 18 KB larger.
    drawPins() {
      this.$el.querySelectorAll('[data-pinnable]').forEach((row) => {
        const pinned = 'isPinned' in row.dataset;
        const button = document.createElement('button');
        const text = `${pinned ? 'Unpin' : 'Pin'} ${row.querySelector('.ft-nav-label').textContent.trim()}`;
        button.type = 'button';
        button.tabIndex = -1;
        button.className = `ft-pin-button${pinned ? ' is-pinned' : ''}`;
        button.dataset.pin = row.dataset.key;
        button.dataset.pinned = pinned ? '1' : '0';
        button.title = text;
        button.setAttribute('aria-label', text);
        button.innerHTML = `<i data-lucide="${pinned ? 'pin-off' : 'pin'}" class="w-3.5 h-3.5"></i>`;
        row.append(button);
      });
    },

    // Scroll the menu, not the page, once the fold has reached its height.
    reveal(element) {
      if (element) setTimeout(() => element.scrollIntoView({ block: 'nearest', behavior: still.matches ? 'auto' : 'smooth' }), 210);
    },

    // An entry matches by its label, its search words, or those of the groups around it. A group stays while one of its pages does.
    filter() {
      const nav = this.$root.querySelector('#ft-sidebar-nav');
      const query = this.query.trim().toLowerCase();
      const rows = [...nav.querySelectorAll('[data-search]')];
      const hits = new Set();
      for (const row of rows) {
        const group = row.parentElement.closest('[data-search]');
        const words = `${row.querySelector('.ft-nav-label').textContent} ${row.dataset.search}`.toLowerCase();
        if (query && !words.includes(query) && !(group && hits.has(group))) continue;
        hits.add(row);
      }
      const shown = new Set(hits);
      hits.forEach((row) => { for (let up = row; up; up = up.parentElement.closest('[data-search]')) shown.add(up); });
      nav.classList.toggle('is-filtering', Boolean(query));
      rows.forEach((row) => { row.hidden = !shown.has(row); });
      nav.querySelectorAll('.ft-nav-heading').forEach((heading) => { heading.hidden = Boolean(query); });
      this.noResults = !shown.size;
    },
    openFirst() {
      if (this.query.trim()) this.visibleItems().find((item) => item.href)?.click();
    },
    searchFromRail() {
      this.toggle();
      this.$nextTick(() => this.$refs.search.focus());
    },

    isOpen(id) {
      if (this.collapsed) return this.flyout === id;
      return Boolean(this.query) || this.openGroup === id;
    },
    toggleGroup(id) {
      const group = this.$root.querySelector(`[data-nav-group="${id}"]`);
      if (this.collapsed) {
        this.flyout = this.flyout === id ? '' : id;
        this.showTip(null);
        if (this.flyout) this.$nextTick(() => this.placeFlyout(group));
        return;
      }
      this.openGroup = this.openGroup === id ? '' : id;
      write('ft_sidebar_group', this.openGroup);
      if (this.openGroup) this.reveal(group);
    },
    placeFlyout(group) {
      const panel = group.querySelector('.ft-fold');
      const top = Math.min(group.getBoundingClientRect().top, window.innerHeight - panel.offsetHeight - 8);
      panel.style.setProperty('--flyout-top', Math.max(8, top) + 'px');
    },
    closeFlyout(id) { if (this.flyout === id) this.flyout = ''; },
    isNestedOpen(id) { return this.collapsed || Boolean(this.query) || this.openNested === id; },
    toggleNested(id) {
      if (this.collapsed) return;
      this.openNested = this.openNested === id ? '' : id;
      write('ft_sidebar_nested', this.openNested);
      if (this.openNested) this.reveal(this.$root.querySelector(`[data-nav-nested="${id}"]`));
    },

    // The page takes its new width once and then slides there, which stays smooth however long the page is.
    toggle() {
      if (!wide.matches) return;
      const main = document.getElementById('ft-main-area');
      const before = main?.getBoundingClientRect().left;
      this.collapsed = !this.collapsed;
      this.flyout = '';
      this.query = '';
      this.showTip(null);
      write('ft_sidebar', this.collapsed ? 'collapsed' : 'expanded');
      document.documentElement.classList.toggle('ft-rail', this.collapsed);
      if (!main || !main.animate || still.matches) return;
      document.body.style.overflowX = 'clip';
      const slide = main.animate([{ transform: `translateX(${before - main.getBoundingClientRect().left}px)` }, { transform: 'none' }],
        { duration: 200, easing: 'cubic-bezier(.2, 0, 0, 1)' });
      slide.onfinish = slide.oncancel = () => { document.body.style.overflowX = ''; };
    },
    onShortcut(event) {
      // The focus reaches the drawer a moment after it opens; Escape has to work before that too.
      if (event.key === 'Escape' && this.mobileOpen && !event.target.closest?.('#ft-sidebar-aside')) { this.closeDrawer(); return; }
      if (event.key?.toLowerCase() !== 'b' || !(event.ctrlKey || event.metaKey) || event.shiftKey || event.altKey) return;
      if (event.target.isContentEditable || !wide.matches) return;
      event.preventDefault();
      this.toggle();
    },

    toggleDrawer() { if (this.mobileOpen) this.closeDrawer(); else this.openDrawer(); },
    openDrawer() {
      this.returnFocus = document.activeElement;
      this.mobileOpen = true;
      document.body.style.overflow = 'hidden';
      this.$nextTick(() => this.focusFirst());
    },
    closeDrawer() {
      if (!this.mobileOpen) return;
      this.mobileOpen = false;
      document.body.style.overflow = '';
      if (this.returnFocus && this.returnFocus.focus) this.returnFocus.focus();
    },

    visibleItems() {
      return Array.from(this.$root.querySelectorAll('#ft-sidebar-nav [data-nav-item]')).filter((el) => el.offsetParent !== null && getComputedStyle(el).visibility !== 'hidden');
    },
    focusItem(el) {
      if (!el) return;
      this.$root.querySelectorAll('[data-nav-item][tabindex="0"]').forEach((item) => { item.tabIndex = -1; });
      el.tabIndex = 0;
      el.focus();
    },
    focusFirst() { this.focusItem(this.visibleItems()[0]); },

    onKeydown(event) {
      if (event.key === 'Escape') {
        if (this.flyout) {
          const trigger = this.$root.querySelector('[aria-controls="submenu-' + this.flyout + '"]');
          this.flyout = '';
          this.focusItem(trigger);
        } else if (this.query) {
          this.query = '';
        } else { this.closeDrawer(); }
        return;
      }
      if (event.key === 'Tab' && this.mobileOpen) { this.trapFocus(event); return; }
      const item = event.target.closest('[data-nav-item]');
      if (!item) return;
      const items = this.visibleItems();
      const index = items.indexOf(item);
      const expanded = item.getAttribute('aria-expanded');
      const moves = {
        ArrowDown: () => this.focusItem(items[(index + 1) % items.length]),
        ArrowUp: () => this.focusItem(items[(index - 1 + items.length) % items.length]),
        Home: () => this.focusItem(items[0]),
        End: () => this.focusItem(items[items.length - 1]),
        ArrowRight: () => {
          if (expanded === 'false') item.click();
          else if (expanded === 'true') this.focusItem(items[index + 1]);
        },
        ArrowLeft: () => {
          if (expanded === 'true') { item.click(); return; }
          const group = item.closest('[role="group"]');
          if (group) this.focusItem(this.$root.querySelector('[aria-controls="' + group.id + '"]'));
        }
      };
      if (moves[event.key]) { event.preventDefault(); moves[event.key](); }
    },
    trapFocus(event) {
      const focusable = Array.from(this.$root.querySelectorAll('aside a[href], aside button, aside input'))
        .filter((el) => el.offsetParent !== null && el.tabIndex >= 0);
      const first = focusable[0];
      const last = focusable[focusable.length - 1];
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
    },

    togglePin(button) {
      this.keepScroll();
      const url = button.dataset.pinned === '1' ? this.$root.dataset.unpinUrl : this.$root.dataset.pinUrl;
      htmx.ajax('POST', url, { values: { menu_key: button.dataset.pin }, target: '#ft-sidebar', swap: 'outerHTML' });
    }
  }));
});
