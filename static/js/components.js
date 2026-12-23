/* Shared state for form components, so their markup stays small. */
document.addEventListener('alpine:init', () => {
  // Knows whether a form was changed; warns before the page is left with unsaved input.
  Alpine.data('ftDirtyForm', () => ({
    dirty: false,
    init() {
      this.initial = this.snapshot();
      const check = () => { this.dirty = this.snapshot() !== this.initial; };
      this.$root.addEventListener('input', check);
      this.$root.addEventListener('change', check);
      this.$root.addEventListener('submit', () => { this.submitting = true; });
      window.addEventListener('beforeunload', (event) => {
        if (this.dirty && !this.submitting && this.$root.isConnected) event.preventDefault();
      });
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

  Alpine.data('ftSelect', (value) => ({
  open: false,
  search: '',
  options: [],
  selectedValue: value,
  selectedLabel: '',
  activeIndex: -1,
  dropUp: false,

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
        select.className = 'absolute inset-0 w-full h-full opacity-0 pointer-events-none -z-10';
        this.syncOptions();
        if (this.selectedValue && select.value !== this.selectedValue) {
          select.value = this.selectedValue;
          this.syncOptions();
        }
        const observer = new MutationObserver(() => this.syncOptions());
        observer.observe(select, { childList: true, subtree: true });
      }
    });
  },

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
