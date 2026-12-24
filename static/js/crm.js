/* Behaviour of the CRM pages, loaded with the first of them. */
ftPage.alpine(() => {
  const token = () => document.querySelector('meta[name="csrf-token"]')?.content || '';
  const toast = (message, type = 'info') => window.dispatchEvent(new CustomEvent('new-toast', { detail: { message, type } }));
  const post = (url, data) => fetch(url, {
    method: 'POST', body: data, credentials: 'same-origin', headers: { 'X-CSRFToken': token(), Accept: 'application/json' },
  });
  const answer = async (response) => {
    try { return await response.json(); } catch (error) { return { error: 'The server did not answer as expected. Reload the page.' }; }
  };

  // Lists: which columns show (kept in a cookie, because the server draws them) and which rows are ticked.
  Alpine.data('crmList', (page, columns) => ({
    columns, chosen: [], onSwap: null,
    init() {
      this.onSwap = (event) => { if (event.detail.target.id === 'crm-list') this.chosen = []; };
      document.body.addEventListener('htmx:afterSwap', this.onSwap);
      this.$root.addEventListener('change', (event) => { if (event.target.name === 'ids') this.tick(); });
    },
    destroy() { document.body.removeEventListener('htmx:afterSwap', this.onSwap); },
    toggle(column) {
      column.on = !column.on;
      const keys = this.columns.filter((item) => item.on).map((item) => item.key).join('.');
      document.cookie = `crm_columns_${page}=${keys || '-'}; path=/crm/; max-age=31536000; samesite=lax`;
      htmx.ajax('GET', window.location.href, { target: '#crm-list', swap: 'innerHTML' });
    },
    boxes() { return [...document.querySelectorAll('#crm-list input[name="ids"]')]; },
    tick() { this.chosen = this.boxes().filter((box) => box.checked).map((box) => box.value); },
    tickAll(on) { this.boxes().forEach((box) => { box.checked = on; }); this.tick(); },
  }));

  // Type-to-search field. The hidden input holds the id.
  Alpine.data('crmPicker', (url, id, text) => ({
    url, id, text, query: text, items: [], open: false, index: -1, busy: false, failed: false, form: null, wanted: '',
    init() {
      // A chosen customer narrows contacts and deals of the same form.
      this.form = this.$root.closest('form');
    },
    async load() {
      const account = this.form?.querySelector('[data-picker="account"]')?.value || '';
      this.busy = true; this.failed = false;
      const query = this.query === this.text ? '' : this.query;
      const wanted = `${this.url}?q=${encodeURIComponent(query)}&account=${account}`;
      this.wanted = wanted;
      try {
        const data = await (await fetch(wanted, { headers: { Accept: 'application/json' } })).json();
        if (this.wanted === wanted) this.items = data.items;
      } catch (error) { this.items = []; this.failed = true; }
      this.busy = false; this.index = -1; this.open = true;
    },
    choose(item) {
      this.id = item ? item.id : ''; this.text = this.query = item ? item.text : '';
      this.open = false;
      this.$nextTick(() => this.$refs.value.dispatchEvent(new Event('change', { bubbles: true })));
    },
    leave() {
      this.open = false;
      if (!this.query) this.choose(null); else this.query = this.text;
    },
    move(step) {
      if (!this.open) { this.load(); return; }
      if (this.items.length) this.index = (this.index + step + this.items.length) % this.items.length;
    },
  }));

  // Editable list posted as one JSON field.
  Alpine.data('crmRows', (rows, blank) => ({
    rows: rows.map((row, index) => ({ required: [], ...row, _key: index })), next: rows.length,
    add() { this.rows.push({ ...JSON.parse(JSON.stringify(blank)), _key: this.next++ }); this.changed(); },
    remove(index) { this.rows.splice(index, 1); this.changed(); },
    shift(index, step) {
      const target = index + step;
      if (target < 0 || target >= this.rows.length) return;
      this.rows.splice(target, 0, this.rows.splice(index, 1)[0]);
      this.changed();
    },
    changed() { this.$nextTick(() => this.$root.dispatchEvent(new Event('change', { bubbles: true }))); },
    get json() { return JSON.stringify(this.rows.map(({ _key, ...row }) => row)); },
  }));

  // Pipeline board. The card moves at once and goes back when the server says no.
  Alpine.data('crmBoard', () => ({
    card: null, over: null, stage: null, pending: null, reason: '', note: '', phone: '',
    init() { this.phone = this.$root.dataset.first; },
    grab(event) {
      this.card = event.target.closest('[data-deal]');
      event.dataTransfer.effectAllowed = 'move';
      event.dataTransfer.setData('text/plain', this.card.dataset.deal);
    },
    column(id) { return this.$root.querySelector(`[data-stage="${id}"]`); },
    drop(id) {
      this.over = null;
      if (this.card) this.request(this.card, id);
      this.card = null;
    },
    pick(card) { this.card = card; this.$dispatch('open-modal', { id: 'move-deal' }); },
    request(card, id) {
      const target = this.column(id);
      if (!target || card.closest('[data-stage]') === target) return;
      this.pending = { card, id };
      if (target.dataset.outcome === 'lost') {
        this.reason = ''; this.note = '';
        this.$dispatch('open-modal', { id: 'lost-deal' });
      } else this.send();
    },
    async send() {
      const { card, id } = this.pending;
      const from = card.parentElement, after = card.nextElementSibling;
      this.pending = null;
      this.column(id).querySelector('[data-cards]').prepend(card);
      card.setAttribute('aria-busy', 'true');
      const data = new FormData();
      data.append('stage', id); data.append('reason', this.reason); data.append('note', this.note);
      let result;
      try { result = await answer(await post(card.dataset.move, data)); } catch (error) { result = { error: 'No connection. The deal was not moved.' }; }
      card.removeAttribute('aria-busy');
      if (!result.ok) {
        from.insertBefore(card, after);
        toast(result.error, 'error');
        return;
      }
      this.$root.querySelectorAll('[data-stage]').forEach((column) => {
        const total = result.columns[column.dataset.stage] || { count: 0, amount: '' };
        column.querySelector('[data-count]').textContent = total.count;
        column.querySelector('[data-amount]').textContent = total.amount;
      });
      if (result.offer_project) ftPage.visit(`${result.url}#project`);
      else toast(result.won ? 'Won. Well done!' : 'Deal moved.', 'success');
    },
  }));

  // Quotation lines with live totals. The server calculates again; this is only the preview.
  Alpine.data('crmQuote', (lines, limit) => ({
    lines: lines.map((line, index) => ({ ...line, _key: index, items: [], open: false })), next: lines.length, limit, discount: 0, discountInput: null,
    init() {
      this.discountInput = this.$root.querySelector('[name="discount_percent"]');
      const read = () => { this.discount = this.number(this.discountInput.value); };
      this.discountInput.addEventListener('input', read);
      read();
    },
    number(text) { const value = parseFloat(String(text).replace(/,/g, '')); return Number.isFinite(value) ? value : 0; },
    round(value) { return Math.round((value + Number.EPSILON) * 100) / 100; },
    net(line) { return this.round(this.number(line.quantity) * this.number(line.unit_price) * (1 - this.number(line.discount_percent) / 100)); },
    get subtotal() { return this.lines.reduce((sum, line) => sum + this.net(line), 0); },
    get extra() { return this.round(this.subtotal * this.discount / 100); },
    get tax() { return this.lines.reduce((sum, line) => sum + this.round(this.net(line) * (1 - this.discount / 100) * this.number(line.tax_percent) / 100), 0); },
    get total() { return this.round(this.subtotal - this.extra + this.tax); },
    get top() { return Math.max(this.discount, ...this.lines.map((line) => 100 - (100 - this.number(line.discount_percent)) * (100 - this.discount) / 100)); },
    money(value) { return `\u09f3 ${new Intl.NumberFormat('en-IN', { maximumFractionDigits: 2 }).format(this.round(value))}`; },
    add() {
      const root = this.$root;  // looked up now: the button that was clicked may be gone with its line in a moment
      this.lines.push({ product: '', description: '', details: '', quantity: '1', unit_label: 'pcs', unit_price: '', discount_percent: '', tax_percent: '', errors: '', items: [], open: false, _key: this.next++ });
      Alpine.nextTick(() => root.querySelector('[data-line]:last-of-type input[data-name]')?.focus());
    },
    remove(index) { this.lines.splice(index, 1); if (!this.lines.length) this.add(); },
    async suggest(line) {
      line.product = '';
      if (line.description.trim().length < 2) { line.open = false; return; }
      const unit = this.$root.querySelector('[name="unit"]')?.value || '';
      const wanted = line.description;
      try {
        const data = await (await fetch(`${this.$root.dataset.products}?q=${encodeURIComponent(wanted)}&unit=${unit}`)).json();
        if (line.description !== wanted) return;
        line.items = data.items; line.open = data.items.length > 0;
      } catch (error) { line.open = false; }
    },
    use(line, item) {
      Object.assign(line, { product: item.id, description: item.text, unit_label: item.unit_label, tax_percent: item.tax, open: false });
      if (item.price !== '') line.unit_price = item.price;
    },
  }));

  // Reports from the field: kept on the phone while typing, sent as soon as there is a connection.
  Alpine.data('crmFieldForm', (key) => ({
    state: '', error: '', key: '', onOnline: null,
    init() {
      this.key = `crm-form:${key}`;
      this.restore();
      this.$root.addEventListener('input', () => this.keep(false));
      this.$root.addEventListener('change', () => this.keep(false));
      this.$root.addEventListener('submit', (event) => { event.preventDefault(); this.send(); });
      this.onOnline = () => { if (this.stored()?.waiting) this.send(); };
      window.addEventListener('online', this.onOnline);
      if (this.stored()?.waiting && navigator.onLine) this.send();
    },
    destroy() { window.removeEventListener('online', this.onOnline); },
    stored() { try { return JSON.parse(localStorage.getItem(this.key) || 'null'); } catch (error) { return null; } },
    keep(waiting) {
      const values = [...new FormData(this.$root)].filter(([name, value]) => typeof value === 'string' && name !== 'csrfmiddlewaretoken');
      try { localStorage.setItem(this.key, JSON.stringify({ waiting, values })); return true; } catch (error) { return false; }
    },
    restore() {
      const saved = this.stored();
      if (!saved) return;
      saved.values.forEach(([name, value]) => {
        const input = this.$root.elements[name];
        if (!input) return;
        if (input.type === 'checkbox') input.checked = true; else input.value = value;
      });
      this.state = saved.waiting ? 'waiting' : 'draft';
      this.$nextTick(() => window.dispatchEvent(new Event('crm-restored')));
    },
    async send() {
      this.error = '';
      const kept = this.keep(true);
      this.state = 'sending';
      try {
        const response = await post(this.$root.action, new FormData(this.$root));
        if (response.status >= 500) throw new Error('server');
        const result = await answer(response);
        if (result.ok) {
          localStorage.removeItem(this.key);
          ftPage.visit(result.url, { force: true });
          return;
        }
        this.keep(false);
        this.state = 'draft'; this.error = result.error || 'Not saved. Sign in again and retry.';
      } catch (error) {
        this.state = kept ? 'waiting' : 'draft';
        if (!kept) this.error = 'No connection, and this browser cannot keep the text. Leave the page open and try again.';
      }
    },
  }));

  Alpine.data('crmSignature', () => ({
    empty: true, drawing: false, pen: null, onRestored: null,
    init() {
      this.pen = this.$refs.pad.getContext('2d');
      this.clear();
      this.show();
      this.onRestored = () => this.show();
      window.addEventListener('crm-restored', this.onRestored);
    },
    destroy() { window.removeEventListener('crm-restored', this.onRestored); },
    show() {
      if (!this.$refs.value.value) return;
      const image = new Image();
      image.onload = () => { this.pen.drawImage(image, 0, 0); this.empty = false; };
      image.src = this.$refs.value.value;
    },
    point(event) {
      const box = this.$refs.pad.getBoundingClientRect();
      return [(event.clientX - box.left) * this.$refs.pad.width / box.width, (event.clientY - box.top) * this.$refs.pad.height / box.height];
    },
    start(event) {
      this.drawing = true;
      this.$refs.pad.setPointerCapture(event.pointerId);
      this.pen.beginPath(); this.pen.moveTo(...this.point(event));
    },
    draw(event) {
      if (!this.drawing) return;
      this.pen.lineTo(...this.point(event)); this.pen.stroke(); this.empty = false;
    },
    stop() {
      if (!this.drawing) return;
      this.drawing = false;
      if (this.empty) return;
      this.$refs.value.value = this.$refs.pad.toDataURL('image/png');
      this.$refs.value.dispatchEvent(new Event('change', { bubbles: true }));
    },
    clear() {
      this.pen.fillStyle = '#fff'; this.pen.fillRect(0, 0, this.$refs.pad.width, this.$refs.pad.height);
      this.pen.strokeStyle = '#0F172A'; this.pen.lineWidth = 2.5; this.pen.lineCap = this.pen.lineJoin = 'round';
      this.empty = true;
    },
    wipe() { this.clear(); this.$refs.value.value = ''; this.$refs.value.dispatchEvent(new Event('change', { bubbles: true })); },
  }));

  Alpine.data('crmCopy', () => ({
    done: false,
    async copy(text) {
      try { await navigator.clipboard.writeText(text); } catch (error) {
        const area = Object.assign(document.createElement('textarea'), { value: text });
        document.body.append(area); area.select(); document.execCommand('copy'); area.remove();
      }
      this.done = true; setTimeout(() => { this.done = false; }, 2000);
    },
  }));
});
