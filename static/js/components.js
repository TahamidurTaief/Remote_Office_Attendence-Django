/* Shared state for form components, so their markup stays small.
   Declare every property a component assigns, also handlers: see scripts/check_alpine_state.js. */
document.addEventListener('alpine:init', () => {
  // Knows whether a form was changed; warns before the page is left with unsaved input.
  Alpine.data('ftDirtyForm', () => ({
    dirty: false, initial: '', submitting: false, onUnload: null, onLeave: null,
    init() {
      this.initial = this.snapshot();
      const check = () => { this.dirty = this.snapshot() !== this.initial; };
      this.$root.addEventListener('input', check);
      this.$root.addEventListener('change', check);
      this.$root.addEventListener('submit', () => { this.submitting = true; });
      this.$root.addEventListener('htmx:afterRequest', () => { this.submitting = false; });
      this.onUnload = (event) => { if (this.dirty && !this.submitting) event.preventDefault(); };
      this.onLeave = (event) => {
        if (!this.dirty || this.submitting) return;
        event.preventDefault();
        window.confirmAction('Leave this page? What you typed is not saved.', () => { this.dirty = false; event.detail.go(); });
      };
      window.addEventListener('beforeunload', this.onUnload);
      window.addEventListener('ft:before-leave', this.onLeave);
    },
    destroy() {
      window.removeEventListener('beforeunload', this.onUnload);
      window.removeEventListener('ft:before-leave', this.onLeave);
    },
    snapshot() {
      return JSON.stringify([...new FormData(this.$root)].map(([key, value]) => [key, value.name ?? value]));
    },
    discard() {
      this.$root.reset();
      this.dirty = false;
      this.$root.querySelectorAll('input, select, textarea').forEach((el) => el.dispatchEvent(new Event('change')));
    },
  }));

  // <c-modal>: opened with $dispatch('open-modal', {id}), closed with 'close-modal'.
  // Dialogs that a page names with data-ft-late="<address>" are fetched the first time one of them is asked for.
  let late = null;
  ['modal', 'drawer'].forEach((kind) => window.addEventListener('open-' + kind, (event) => {
    const { id } = event.detail || {}, place = document.querySelector('[data-ft-late]');
    if (!id || !place || document.getElementById(`${kind}-${id}`)) return;
    if (late?.place !== place) {
      late = { place, done: fetch(place.dataset.ftLate, { headers: { 'X-Requested-With': 'XMLHttpRequest' } }).then((answer) => {
        if (!answer.ok || answer.redirected) throw new Error(`dialogs: ${answer.status}`);
        return answer.text();
      }).then((html) => { place.removeAttribute('data-ft-late'); place.innerHTML = html; htmx.process(place); }) };
    }
    const { detail } = event, { done } = late;
    done.then(() => setTimeout(() => { if (place.isConnected) window.dispatchEvent(new CustomEvent('open-' + kind, { detail })); }), () => {
      late = null;
      window.showToast?.(navigator.onLine ? 'It could not be opened. Try again.' : 'You are offline. Try again when you are connected.', 'error');
    });
  }));

  Alpine.data('ftModal', (id, fixed = false) => ({
    open: false, onOpen: null, onClose: null, opener: null,
    init() {
      this.onOpen = (event) => {
        if (event.detail?.id !== id) return;
        this.opener = document.activeElement;
        this.open = true;
        if (window.SoundFX) SoundFX.playModalOpen();
        this.$nextTick(() => {
          if (window.lucide) lucide.createIcons();
          const field = this.$root.querySelector("textarea, input:not([type=hidden]), button[type=submit], button:not([aria-label='Close modal'])");
          if (field) field.focus();
        });
      };
      this.onClose = (event) => { if (!event.detail?.id || event.detail.id === id) this.close(); };
      window.addEventListener('open-modal', this.onOpen);
      window.addEventListener('close-modal', this.onClose);
    },
    destroy() {
      window.removeEventListener('open-modal', this.onOpen);
      window.removeEventListener('close-modal', this.onClose);
    },
    close() {
      if (!this.open) return;
      if (window.SoundFX) SoundFX.playModalClose();
      this.open = false;
      if (this.opener?.isConnected) this.opener.focus({ preventScroll: true });
      this.opener = null;
    },
    dismiss() { if (!fixed) this.close(); },
    trapFocus(event) {
      if (!this.open) return;
      const fields = this.$root.querySelectorAll("button:not([disabled]), [href], input:not([disabled]):not([type=hidden]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex='-1'])");
      if (!fields.length) return;
      const first = fields[0], last = fields[fields.length - 1];
      if (event.shiftKey && document.activeElement === first) { last.focus(); event.preventDefault(); }
      else if (!event.shiftKey && document.activeElement === last) { first.focus(); event.preventDefault(); }
    },
  }));

  // <c-right-drawer>
  Alpine.data('ftDrawer', (id) => ({
    open: false, onOpen: null, onClose: null,
    init() {
      this.onOpen = (event) => {
        if (event.detail?.id !== id) return;
        this.open = true;
        this.$nextTick(() => { if (window.lucide) lucide.createIcons(); });
      };
      this.onClose = (event) => { if (!event.detail?.id || event.detail.id === id) this.open = false; };
      window.addEventListener('open-drawer', this.onOpen);
      window.addEventListener('close-drawer', this.onClose);
    },
    destroy() {
      window.removeEventListener('open-drawer', this.onOpen);
      window.removeEventListener('close-drawer', this.onClose);
    },
  }));

  // Phone header: back button on every page but the home pages.
  Alpine.data('ftMobileHeader', (home) => ({
    scrolled: false,
    isSubpage: false,
    look() { this.isSubpage = !['/', '/dashboard/', '/dashboard', '/admin-panel/dashboard/', '/staff/home/', '/staff/home'].includes(window.location.pathname); },
    init() {
      this.look();
      window.addEventListener('ft:page', () => { this.look(); this.$nextTick(() => window.lucide?.createIcons({ root: this.$root })); });
      const main = document.getElementById('ft-main-content');
      const check = () => { this.scrolled = window.scrollY > 4 || (main ? main.scrollTop > 4 : false); };
      window.addEventListener('scroll', check, { passive: true });
      if (main) main.addEventListener('scroll', check, { passive: true });
      check();
    },
    goBack() { ftNavigation.back(home); },
  }));

  // Light or dark theme (c-theme-toggle). Every copy of the button on the page stays in step.
  Alpine.data('ftTheme', () => ({
    get dark() { return Alpine.store('ftTheme').dark; },
    toggle() {
      const dark = !this.dark;
      Alpine.store('ftTheme').dark = dark;
      document.documentElement.classList.toggle('dark', dark);
      try { localStorage.setItem('ft_theme', dark ? 'dark' : 'light'); } catch (e) { /* private mode */ }
      if (typeof window.ftUpdateThemeColor === 'function') window.ftUpdateThemeColor(dark);
    },
  }));
  Alpine.store('ftTheme', { dark: document.documentElement.classList.contains('dark') });

  Alpine.data('ftToasts', () => ({
    toasts: [],
    addToast(message, type, redirectUrl, news = false) {
      const toast = { id: Date.now() + Math.random(), message, type, redirectUrl, news };
      this.toasts.push(toast);
      while (this.toasts.length > 3) this.makeRoom(toast);
      this.$nextTick(() => { if (window.lucide) lucide.createIcons(); });
      setTimeout(() => this.removeToast(toast.id), news || type === 'error' ? 8000 : 4500);
    },
    // Three at once. Notifications beyond that are counted in one toast; the answer to what the person just did stays readable.
    makeRoom(latest) {
      const news = this.toasts.filter((toast) => toast.news);
      if (news.length < 2) {
        const oldest = this.toasts.find((toast) => toast !== latest && toast.type !== 'error') || this.toasts[0];
        this.removeToast(oldest.id);
        return;
      }
      const last = news.slice(-2);
      const count = last.reduce((sum, toast) => sum + (toast.count || 1), 0);
      const group = { id: Date.now() + Math.random(), message: `${count} more notifications`, type: 'info', redirectUrl: '/notifications/', news: true, count };
      this.toasts = this.toasts.map((toast) => (toast.id === last[0].id ? group : toast)).filter((toast) => toast.id !== last[1].id);
      setTimeout(() => this.removeToast(group.id), 8000);
    },
    removeToast(id) { this.toasts = this.toasts.filter((toast) => toast.id !== id); },
    handleToastClick(toast) {
      this.removeToast(toast.id);
      const url = toast.redirectUrl;
      if (typeof url === 'string' && url.startsWith('/') && !url.startsWith('//') && !url.includes('\\')) ftPage.visit(url);
    },
  }));

  Alpine.data('ftPalette', () => ({
    open: false,
    query: '',
    selectedIndex: 0,
    get results() {
      return Array.from(this.$root.querySelectorAll('#search-results-list a.search-result-item'));
    },
    init() {
      window.addEventListener('open-command-palette', () => this.openPalette());
      window.addEventListener('ft:page', () => this.closePalette());
      window.addEventListener('keydown', (e) => {
        // "/" goes to the search field of the page, or opens this search when there is none.
        if (e.key === '/' && !e.ctrlKey && !e.metaKey && !e.altKey && !e.target.closest('input, textarea, select, [contenteditable=true]')) {
          e.preventDefault();
          const field = document.querySelector('[data-search-focus]');
          if (field) field.focus(); else this.openPalette();
        }
        if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k') {
          e.preventDefault();
          this.openPalette();
        }
      });
      document.addEventListener('htmx:afterSwap', (e) => {
        if (e.target.id === 'search-results-list') {
          this.selectedIndex = 0;
          this.updateActiveItem();
          if (window.lucide) lucide.createIcons();
        }
      });
    },
    openPalette() {
      ftPanel(this, 'palette');
      this.open = true;
      this.query = '';
      this.selectedIndex = 0;
      this.$nextTick(() => {
        const inp = this.$root.querySelector('#ft-cmd-input');
        if (inp) {
          inp.focus();
          htmx.trigger(inp, 'keyup');
        }
        if (window.lucide) lucide.createIcons();
      });
    },
    closePalette() {
      this.open = false;
      this.query = '';
    },
    navigate() {
      const items = this.results;
      const activeItem = items[this.selectedIndex];
      if (activeItem) {
        this.closePalette();
        ftPage.visit(activeItem.href);
      }
    },
    moveDown() {
      const items = this.results;
      if (items.length > 0) {
        this.selectedIndex = Math.min(this.selectedIndex + 1, items.length - 1);
        this.updateActiveItem();
      }
    },
    moveUp() {
      const items = this.results;
      if (items.length > 0) {
        this.selectedIndex = Math.max(this.selectedIndex - 1, 0);
        this.updateActiveItem();
      }
    },
    updateActiveItem() {
      const items = this.results;
      items.forEach((item, idx) => {
        if (idx === this.selectedIndex) {
          item.classList.add('bg-primary-light', 'text-primary');
          item.classList.remove('text-slate-700', 'dark:text-slate-200');
          item.scrollIntoView({ block: 'nearest' });
        } else {
          item.classList.remove('bg-primary-light', 'text-primary');
          item.classList.add('text-slate-700', 'dark:text-slate-200');
        }
      });
    }
  }));

  Alpine.data('ftLockScreen', (minutes, urls) => ({
    urls,
    isLocked: false,
    password: '',
    errorMessage: '',
    isSubmitting: false,
    idleTimer: null,
    idleThresholdMs: minutes * 60000,

    init() {
      this.resetIdleTimer();
      this.setupActivityListeners();
    },

    setupActivityListeners() {
      const events = ['mousemove', 'keydown', 'touchstart', 'scroll', 'click'];
      events.forEach(evt => {
        window.addEventListener(evt, () => this.resetIdleTimer(), { passive: true });
      });
    },

    resetIdleTimer() {
      if (this.isLocked || !this.idleThresholdMs) return;  // the app has no idle limit
      if (this.idleTimer) clearTimeout(this.idleTimer);
      this.idleTimer = setTimeout(() => this.lockWorkspace('idle'), this.idleThresholdMs);
    },

    lockWorkspace(reason = 'manual') {
      ftPanel(this, 'lock');
      this.isLocked = true;
      this.errorMessage = '';
      this.password = '';

      fetch(urls.lock, {
        method: 'POST',
        headers: {
          'X-CSRFToken': document.querySelector('meta[name="csrf-token"]').content,
          'Content-Type': 'application/x-www-form-urlencoded'
        },
        body: 'reason=' + encodeURIComponent(reason)
      }).catch(err => console.error('Workspace lock record error:', err));
    },

    unlockWorkspace() {
      if (!this.password.trim()) {
        this.errorMessage = 'Please enter your password.';
        return;
      }
      this.isSubmitting = true;
      this.errorMessage = '';

      fetch(urls.unlock, {
        method: 'POST',
        headers: {
          'X-CSRFToken': document.querySelector('meta[name="csrf-token"]').content,
          'Content-Type': 'application/x-www-form-urlencoded'
        },
        body: 'password=' + encodeURIComponent(this.password)
      })
      .then(res => res.json().then(data => ({ status: res.status, data })))
      .then(({ status, data }) => {
        this.isSubmitting = false;
        if (status === 200 && data.valid) {
          this.isLocked = false;
          this.password = '';
          this.resetIdleTimer();
        } else {
          this.errorMessage = data.message || 'Incorrect password.';
        }
      })
      .catch(err => {
        this.isSubmitting = false;
        this.errorMessage = 'Connection error. Please try again.';
      });
    }
  }));

  Alpine.data('ftConfirm', () => ({
      open: false,
      message: '',
      onConfirmCb: null,
      opener: null,
      init() {
        window.addEventListener('open-confirm-modal', e => {
          this.message = e.detail.message;
          this.onConfirmCb = () => { e.detail.onConfirm(); this.close(); };
          this.opener = document.activeElement;
          this.open = true;
          this.$nextTick(() => this.$refs.no.focus());  // Enter by habit must not delete
        });
      },
      close() {
        if (!this.open) return;
        this.open = false;
        if (this.opener?.isConnected) this.opener.focus({ preventScroll: true });
        this.opener = null;
      }
    }));

  Alpine.data('ftSelect', (value) => ({
  observer: null,
  open: false,
  search: '',
  options: [],
  selectedValue: value,
  selectedLabel: '',
  activeIndex: -1,
  dropUp: false,

  toggle() {
    ftPanel(this, 'select');
    ftFill(this.getSelect());
    this.open = !this.open;
    if (!this.open) return;
    this.activeIndex = -1;
    this.checkPosition();
    this.$nextTick(() => this.$refs.searchInput.focus());
    if (window.SoundFX) (window.SoundFX.playDropdownOpen || window.SoundFX.playClick)?.call(window.SoundFX);
  },

  checkPosition() {
    this.$nextTick(() => {
      if (!this.$refs.trigger) return;
      const rect = this.$refs.trigger.getBoundingClientRect();
      const spaceBelow = window.innerHeight - rect.bottom;
      const spaceAbove = rect.top;
      this.dropUp = spaceBelow < 240 && spaceAbove > spaceBelow;
    });
  },

  getSelect() {
    if (this.$refs.select) return this.$refs.select;
    if (this.$refs.selectContainer) return this.$refs.selectContainer.querySelector('select');
    return null;
  },

  syncOptions() {
    const select = this.getSelect();
    if (!select) return;
    this.options = Array.from(select.options).map((opt, index) => ({
      value: opt.value,
      label: opt.text.trim(),
      group: (opt.parentElement && opt.parentElement.tagName === 'OPTGROUP') ? (opt.parentElement.getAttribute('label') || '') : '',
      index: index
    }));
    this.selectedValue = select.value;
    const selectedOpt = Array.from(select.options).find(opt => opt.selected) || select.options[select.selectedIndex];
    this.selectedLabel = selectedOpt ? selectedOpt.text.trim() : '';
  },

  init() {
    this.$nextTick(() => {
      const select = this.getSelect();
      if (select) {
        select.className = 'ft-pick-native';
        this.syncOptions();  // the server marked the chosen option
        this.observer = new MutationObserver(() => this.syncOptions());
        this.observer.observe(select, { childList: true, subtree: true });
      }
    });
  },
  destroy() { this.observer?.disconnect(); },

  selectOption(value) {
    const select = this.getSelect();
    if (!select) return;
    select.value = value;
    select.dispatchEvent(new Event('change', { bubbles: true }));
    select.dispatchEvent(new Event('input', { bubbles: true }));
    this.syncOptions();
    this.open = false;
    this.search = '';
    this.activeIndex = -1;
    if (window.SoundFX) {
      if (typeof window.SoundFX.playDropdownSelect === 'function') {
        window.SoundFX.playDropdownSelect();
      } else if (typeof window.SoundFX.playClick === 'function') {
        window.SoundFX.playClick();
      }
    }
  },

  get filteredOptions() {
    if (!this.search) return this.options;
    const q = this.search.toLowerCase();
    return this.options.filter(o => o.label.toLowerCase().includes(q));
  },

  navigateOptions(dir) {
    const opts = this.filteredOptions;
    if (opts.length === 0) return;
    if (dir === 'down') {
      this.activeIndex = (this.activeIndex + 1) % opts.length;
    } else if (dir === 'up') {
      this.activeIndex = (this.activeIndex - 1 + opts.length) % opts.length;
    }
    this.$nextTick(() => {
      const activeEl = this.$refs.listContainer.querySelector('[data-active="true"]');
      if (activeEl) {
        activeEl.scrollIntoView({ block: 'nearest' });
      }
    });
  },

  selectActive() {
    const opts = this.filteredOptions;
    if (this.activeIndex >= 0 && this.activeIndex < opts.length) {
      this.selectOption(opts[this.activeIndex].value);
    }
  }
}));

  Alpine.data('ftDatetime', (value, withTime) => ({
    toggle() { ftPanel(this, 'datetime'); this.open = !this.open; },
      open: false,
      viewMode: 'days',      /* days | months | years */
      displayYear: 0,
      displayMonth: 0,
      selectedYear: null,
      selectedMonth: null,
      selectedDay: null,
      hour: 0,
      minute: 0,
      ampm: 'AM',
      showTime: withTime,

      get today() { return new Date(); },

      get monthName() {
        return new Date(this.displayYear, this.displayMonth, 1)
          .toLocaleString('en-US', { month: 'long' });
      },

      get daysInMonth() {
        return new Date(this.displayYear, this.displayMonth + 1, 0).getDate();
      },

      get firstWeekday() {
        return new Date(this.displayYear, this.displayMonth, 1).getDay();
      },

      get yearRange() {
        const base = Math.floor(this.displayYear / 12) * 12;
        return Array.from({ length: 12 }, (_, i) => base + i);
      },

      get formattedValue() {
        if (!this.selectedDay) return '';
        const y = this.selectedYear;
        const m = String(this.selectedMonth + 1).padStart(2, '0');
        const d = String(this.selectedDay).padStart(2, '0');
        if (!this.showTime) return `${y}-${m}-${d}`;
        let h = this.hour;
        if (this.ampm === 'PM' && h < 12) h += 12;
        if (this.ampm === 'AM' && h === 12) h = 0;
        return `${y}-${m}-${d}T${String(h).padStart(2,'0')}:${String(this.minute).padStart(2,'0')}`;
      },

      get displayLabel() {
        if (!this.selectedDay) return '';
        const months = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
        const base = `${months[this.selectedMonth]} ${this.selectedDay}, ${this.selectedYear}`;
        if (!this.showTime) return base;
        return `${base}  ${String(this.hour).padStart(2,'0')}:${String(this.minute).padStart(2,'0')} ${this.ampm}`;
      },

      isSelected(day) {
        return day === this.selectedDay &&
               this.displayMonth === this.selectedMonth &&
               this.displayYear === this.selectedYear;
      },

      isToday(day) {
        const t = this.today;
        return day === t.getDate() &&
               this.displayMonth === t.getMonth() &&
               this.displayYear === t.getFullYear();
      },

      prevMonth() {
        if (this.displayMonth === 0) { this.displayMonth = 11; this.displayYear--; }
        else this.displayMonth--;
      },

      nextMonth() {
        if (this.displayMonth === 11) { this.displayMonth = 0; this.displayYear++; }
        else this.displayMonth++;
      },

      selectDay(day) {
        this.selectedDay = day;
        this.selectedMonth = this.displayMonth;
        this.selectedYear = this.displayYear;
        if (!this.showTime) { this.open = false; }
        this.$nextTick(() => { const el = this.$refs.hidden; if(el) el.dispatchEvent(new Event('change',{bubbles:true})); });
      },

      selectMonth(m) {
        this.displayMonth = m;
        this.viewMode = 'days';
      },

      selectYear(y) {
        this.displayYear = y;
        this.viewMode = 'months';
      },

      confirm() {
        this.open = false;
        this.$nextTick(() => { const el = this.$refs.hidden; if(el) el.dispatchEvent(new Event('change',{bubbles:true})); });
      },

      init() {
        const now = new Date();
        const initVal = value;
        if (initVal) {
          const d = new Date(initVal);
          if (!isNaN(d)) {
            this.displayYear = d.getFullYear();
            this.displayMonth = d.getMonth();
            this.selectedYear = d.getFullYear();
            this.selectedMonth = d.getMonth();
            this.selectedDay = d.getDate();
            if (this.showTime) {
              let h = d.getHours();
              this.minute = d.getMinutes();
              this.ampm = h >= 12 ? 'PM' : 'AM';
              this.hour = h % 12 || 12;
            }
            return;
          }
        }
        this.displayYear = now.getFullYear();
        this.displayMonth = now.getMonth();
        if (this.showTime) {
          let h = now.getHours();
          this.minute = now.getMinutes();
          this.ampm = h >= 12 ? 'PM' : 'AM';
          this.hour = h % 12 || 12;
        }
      }
  }));

  Alpine.data('ftTime', (value) => ({
    toggle() { ftPanel(this, 'time'); this.open = !this.open; },
  open: false,
  hour: 12,
  minute: 0,
  ampm: 'AM',

  get formattedValue() {
    let h = this.hour;
    if (this.ampm === 'PM' && h < 12) h += 12;
    if (this.ampm === 'AM' && h === 12) h = 0;
    return `${String(h).padStart(2,'0')}:${String(this.minute).padStart(2,'0')}`;
  },

  get displayLabel() {
    return `${String(this.hour).padStart(2,'0')}:${String(this.minute).padStart(2,'0')} ${this.ampm}`;
  },

  init() {
    const initVal = value;
    if (initVal) {
      const parts = initVal.split(':');
      if (parts.length >= 2) {
        let h = parseInt(parts[0], 10);
        let m = parseInt(parts[1], 10);
        if (!isNaN(h) && !isNaN(m)) {
          this.minute = m;
          this.ampm = h >= 12 ? 'PM' : 'AM';
          this.hour = h % 12 || 12;
        }
      }
    }
  },

  confirm() {
    this.open = false;
    this.$nextTick(() => { 
      const el = this.$refs.hidden; 
      if(el) {
        el.dispatchEvent(new Event('change',{bubbles:true})); 
        el.dispatchEvent(new Event('input',{bubbles:true})); 
      }
    });
  }
  }));

  Alpine.data('ftPeople', () => ({
    choose() {
      ftPanel(this, 'people');
      ftFill(this.getSelect());
      this.parseOptions();
      this.search = '';
      this.open = true;
      this.$nextTick(() => this.$refs.searchInput?.focus());
    },
       open: false,
       search: '',
       selectedIds: [],
       options: [],

       getSelect() {
         const wrapper = this.$refs.rawSelect || this.$el;
         if (wrapper && wrapper.tagName === 'SELECT') return wrapper;
         return wrapper ? wrapper.querySelector('select') : null;
       },

       parseOptions() {
         const sel = this.getSelect();
         if (!sel) return;
         sel.style.display = 'none';
         this.options = Array.from(sel.options || [])
           .filter(opt => opt.value)
           .map(opt => ({
             id: String(opt.value),
             label: opt.text.trim(),
             selected: opt.selected
           }));
         this.selectedIds = this.options.filter(o => o.selected).map(o => o.id);
       },

       init() {
         this.$nextTick(() => this.parseOptions());
         setTimeout(() => {
           if (this.options.length === 0) this.parseOptions();
         }, 150);
       },

       toggleEmployee(id) {
         id = String(id);
         if (this.selectedIds.includes(id)) {
           this.selectedIds = this.selectedIds.filter(i => i !== id);
         } else {
           this.selectedIds.push(id);
         }
         this.syncSelect();
       },

       removeEmployee(id) {
         id = String(id);
         this.selectedIds = this.selectedIds.filter(i => i !== id);
         this.syncSelect();
       },

       syncSelect() {
         const sel = this.getSelect();
         if (!sel) return;
         Array.from(sel.options || []).forEach(opt => {
           opt.selected = this.selectedIds.includes(String(opt.value));
         });
         sel.dispatchEvent(new Event('change', { bubbles: true }));
       },

       get filteredOptions() {
         if (!this.search) return this.options;
         const q = this.search.toLowerCase();
         return this.options.filter(o => o.label.toLowerCase().includes(q));
       },

       get selectedObjects() {
         return this.options.filter(o => this.selectedIds.includes(o.id));
       }
  }));

  Alpine.data('ftEmployees', (urls) => ({
    menu(event, isButton = false) {
      const row = event.target.closest('[data-emp]');
      if (!row) return;
      event.preventDefault();
      const [id, uuid, step, status, completion] = row.dataset.emp.split(' ');
      const at = (url) => url.replace('/0/', `/${id}/`);
      const wizard = (number) => urls.wizard.replace(/0{8}-[0-]+/, uuid).replace(/1\/$/, `${number}/`);
      const to = (state) => at(urls.lifecycle) + state;
      this.$dispatch('open-action-menu', { event, isButton, emp: {
        id: Number(id), status, completion: Number(completion), name: row.dataset.title, number: row.dataset.subtitle,
        detailUrl: at(urls.detailUrl), drawerUrl: at(urls.drawerUrl), deleteUrl: at(urls.deleteUrl), editUrl: wizard(1), resumeUrl: wizard(step),
        inactiveUrl: to('inactive'), activeUrl: to('active'), suspendUrl: to('suspended'), archiveUrl: to('archived'),
      } });
    },
  }));

  Alpine.data('ftDatepicker', (value) => ({
    open: false,
    dateValue: value,
    displayValue: '',
    year: new Date().getFullYear(),
    month: new Date().getMonth(),
    viewMode: 'days', // 'days' | 'months' | 'years'
    yearRangeStart: Math.floor(new Date().getFullYear() / 12) * 12,
    monthNames: ['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September', 'October', 'November', 'December'],
    monthShortNames: ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'],
    days: ['Su', 'Mo', 'Tu', 'We', 'Th', 'Fr', 'Sa'],
    blankDays: [],
    dayList: [],
    yearsList: Array.from({ length: 110 }, (_, i) => new Date().getFullYear() - 90 + i),

    toggle() {
        ftPanel(this, 'date');
        this.open = !this.open;
    },

    init() {
        if (this.dateValue) {
            const d = new Date(this.dateValue + 'T00:00:00');
            if (!isNaN(d)) {
                this.year = d.getFullYear();
                this.month = d.getMonth();
            }
        }
        this.yearRangeStart = Math.floor(this.year / 12) * 12;
        this.updateDisplay();
        this.generateCalendar();
    },

    updateDisplay() {
        if (this.dateValue) {
            const d = new Date(this.dateValue + 'T00:00:00');
            if (!isNaN(d)) {
                const year = d.getFullYear();
                const month = String(d.getMonth() + 1).padStart(2, '0');
                const day = String(d.getDate()).padStart(2, '0');
                this.displayValue = `${year}-${month}-${day}`;
                return;
            }
        }
        this.displayValue = '';
    },

    generateCalendar() {
        const firstDay = new Date(this.year, this.month, 1).getDay();
        const daysInMonth = new Date(this.year, this.month + 1, 0).getDate();
        
        this.blankDays = Array.from({ length: firstDay });
        this.dayList = Array.from({ length: daysInMonth }, (_, i) => i + 1);
    },

    get yearGrid() {
        return Array.from({ length: 12 }, (_, i) => this.yearRangeStart + i);
    },

    prev() {
        if (this.viewMode === 'days') {
            if (this.month === 0) {
                this.month = 11;
                this.year--;
            } else {
                this.month--;
            }
            this.generateCalendar();
        } else if (this.viewMode === 'months') {
            this.year--;
        } else if (this.viewMode === 'years') {
            this.yearRangeStart -= 12;
        }
    },

    next() {
        if (this.viewMode === 'days') {
            if (this.month === 11) {
                this.month = 0;
                this.year++;
            } else {
                this.month++;
            }
            this.generateCalendar();
        } else if (this.viewMode === 'months') {
            this.year++;
        } else if (this.viewMode === 'years') {
            this.yearRangeStart += 12;
        }
    },

    selectYear(y) {
        this.year = y;
        this.generateCalendar();
        this.viewMode = 'months';
    },

    selectMonth(mIdx) {
        this.month = mIdx;
        this.generateCalendar();
        this.viewMode = 'days';
    },

    selectDate(day) {
        const formattedMonth = String(this.month + 1).padStart(2, '0');
        const formattedDay = String(day).padStart(2, '0');
        this.dateValue = `${this.year}-${formattedMonth}-${formattedDay}`;
        this.updateDisplay();
        this.open = false;
        
        this.$nextTick(() => {
            if (this.$refs.hiddenInput) {
                this.$refs.hiddenInput.dispatchEvent(new Event('change', { bubbles: true }));
            }
        });
    },

    clearDate() {
        this.dateValue = '';
        this.displayValue = '';
        this.open = false;
    },

    selectToday() {
        const today = new Date();
        this.year = today.getFullYear();
        this.month = today.getMonth();
        this.yearRangeStart = Math.floor(this.year / 12) * 12;
        this.viewMode = 'days';
        this.selectDate(today.getDate());
    },

    isSelected(day) {
        if (!this.dateValue) return false;
        const d = new Date(this.dateValue + 'T00:00:00');
        return d.getFullYear() === this.year && d.getMonth() === this.month && d.getDate() === day;
    }
}));
});
