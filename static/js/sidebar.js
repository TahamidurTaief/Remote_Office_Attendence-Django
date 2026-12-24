/* Sidebar behaviour: accordion, search, keyboard navigation, mobile drawer, flyouts and pins. */
document.addEventListener('alpine:init', () => {
  const read = (key) => { try { return localStorage.getItem(key); } catch (e) { return null; } };
  const write = (key, value) => { try { localStorage.setItem(key, value); } catch (e) { /* private mode */ } };

  Alpine.data('ftSidebar', (active) => ({
    collapsed: read('ft_sidebar') === 'collapsed' && window.innerWidth >= 1024,
    mobileOpen: false,
    query: '',
    // The group holding the current page always opens; otherwise the last one the user opened.
    openGroup: active.group || read('ft_sidebar_group') || '',
    openNested: active.nested || read('ft_sidebar_nested') || '',
    flyout: '',
    returnFocus: null,
    openGroupBeforeCollapse: '',
    onPage: null,
    onBadges: null,

    init() {
      this.syncMain();
      if (this.collapsed) this.openGroupBeforeCollapse = this.openGroup;
      const nav = this.$el.querySelector('#ft-sidebar-nav');
      this.drawPins();
      this.$el.querySelectorAll('[data-search]').forEach((row) => Alpine.bind(row, { 'x-show': () => this.matches(row) }));
      nav.querySelectorAll('[data-nav-item]').forEach((item) => { item.tabIndex = -1; });
      this.$nextTick(() => {
        const current = nav.querySelector('[aria-current="page"]') || nav.querySelector('[data-nav-item]');
        if (current) current.tabIndex = 0;
        const saved = parseInt(sessionStorage.getItem('ft_sidebar_scroll'), 10);
        if (saved) nav.scrollTop = saved;
        if (window.lucide) window.lucide.createIcons({ root: this.$el });
      });
      nav.addEventListener('scroll', () => sessionStorage.setItem('ft_sidebar_scroll', nav.scrollTop), { passive: true });
      this.onPage = (event) => this.showPage(event.detail);
      window.addEventListener('ft:page', this.onPage);
      window.addEventListener('ft:badges', this.onBadges = (event) => this.showBadges(event.detail));
      this.$el.addEventListener('click', (event) => {
        const pin = event.target.closest('[data-pin]');
        if (pin) this.togglePin(pin);
      });
    },

    destroy() { window.removeEventListener('ft:page', this.onPage); window.removeEventListener('ft:badges', this.onBadges); },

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
      if (nav.group) { if (this.collapsed) this.openGroupBeforeCollapse = nav.group; else this.openGroup = nav.group; }
      if (nav.nested) this.openNested = nav.nested;
      this.flyout = '';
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

    // A row matches by its label, its search words, or those of a group it is in or, for a group, of its pages.
    matches(row) {
      const query = this.query.trim().toLowerCase();
      if (!query) return true;
      const words = (item) => `${item.querySelector('.ft-nav-label').textContent} ${item.dataset.search}`.toLowerCase().includes(query);
      for (let item = row; item; item = item.parentElement.closest('[data-search]')) if (words(item)) return true;
      return [...row.querySelectorAll('[data-search]')].some(words);
    },
    get hasResults() {
      return Array.from(this.$root.querySelectorAll('#ft-sidebar-nav [data-search]')).some((el) => this.matches(el));
    },

    isOpen(id) {
      if (this.collapsed) return this.flyout === id;
      return Boolean(this.query) || this.openGroup === id;
    },
    toggleGroup(id, button) {
      if (this.collapsed) {
        this.flyout = this.flyout === id ? '' : id;
        if (this.flyout) this.$nextTick(() => this.placeFlyout(id, button));
        return;
      }
      this.openGroup = this.openGroup === id ? '' : id;
      write('ft_sidebar_group', this.openGroup);
    },
    placeFlyout(id, button) {
      const panel = this.$root.querySelector('#submenu-' + id);
      const top = Math.min(button.getBoundingClientRect().top, window.innerHeight - panel.offsetHeight - 8);
      panel.style.setProperty('--flyout-top', Math.max(8, top) + 'px');
    },
    closeFlyout(id) { if (this.collapsed && this.flyout === id) this.flyout = ''; },
    isNestedOpen(id) { return this.collapsed || Boolean(this.query) || this.openNested === id; },
    toggleNested(id) {
      this.openNested = this.openNested === id ? '' : id;
      write('ft_sidebar_nested', this.openNested);
    },

    toggle() {
      this.collapsed = !this.collapsed;
      this.flyout = '';
      this.query = '';
      write('ft_sidebar', this.collapsed ? 'collapsed' : 'expanded');
      this.syncMain();
    },
    syncMain() {
      const main = document.getElementById('ft-main-area');
      if (main) main.classList.toggle('sidebar-collapsed', this.collapsed);
    },

    toggleDrawer() { if (this.mobileOpen) this.closeDrawer(); else this.openDrawer(); },
    openDrawer() {
      this.returnFocus = document.activeElement;
      this.collapsed = false;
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
      return Array.from(this.$root.querySelectorAll('#ft-sidebar-nav [data-nav-item]')).filter((el) => el.offsetParent !== null);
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
      const nav = document.getElementById('ft-sidebar-nav');
      if (nav) sessionStorage.setItem('ft_sidebar_scroll', nav.scrollTop);
      const url = button.dataset.pinned === '1' ? this.$root.dataset.unpinUrl : this.$root.dataset.pinUrl;
      htmx.ajax('POST', url, { values: { menu_key: button.dataset.pin }, target: '#ft-sidebar', swap: 'outerHTML' });
    }
  }));
});
