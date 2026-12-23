# MASTER PROMPT — Signtech CRM Module + UX/Sidebar/Settings/Security/Performance overhaul
(Target: Claude Code, Opus 5.6. One run, fully complete, production ready. Do not ask questions; decide, document the decision in the final summary, continue.)

---

## 0. Your role and the rules of this run

You are the lead engineer finishing this Django project end to end in ONE run. Nothing is "phase 2". Nothing is left as TODO, placeholder, fake data, dead button, or "coming soon". If something is genuinely out of scope (Android app, Play Store), it is listed in section 15 and you must not touch it.

Hard rules:
1. Stack is fixed: Django 5, django-cotton, Tailwind (django-tailwind-cli), Alpine.js, HTMX, lucide icons, Postgres in production / SQLite locally. Do not add a SPA framework or a new CSS framework.
2. ALL UI is built from django-cotton components in `templates/cotton/`. Read `templates/cotton/README.md` first. NEVER write self-closing cotton tags (`<c-x />`); always `<c-x></c-x>`. Reuse existing components (card, table, filter-bar, kanban-card/kanban-column, kpi-widget, badge, status-pill, empty-state, tabs, stepper, datepicker, select, employee-picker, branch-picker, toast, skeleton...). Create a new cotton component only when no existing one fits, and register its props in `<c-vars>`.
3. Multi-tenant: every new model inherits `TenantBaseModel` (or `TenantSoftDeleteModel` for things users can delete) from `apps/tenants/models.py`, and every query goes through the tenant-aware helpers (`apps/tenants/query.py`, `apps/tenants/context.py`). A query that forgets the tenant filter is a data-leak bug.
4. Permissions: use the existing RBAC (`apps/accounts/rbac_registry.py` HIERARCHY_DEFINITION, `rbac_models.py`, `mixins.py`, `decorators.py`, `permissions.py`). Do not invent a parallel permission system.
5. Audit: every create/update/delete/status change of CRM data is logged through `apps/audit` (AuditService). Deletes are soft deletes (trash) like the rest of the app.
6. Timezone: Asia/Dhaka (see `static/js/dhaka_time.js` and existing helpers). Currency BDT, show amounts like `৳ 12,45,000` (lakh/crore grouping) via one shared template filter.
7. Before every commit run: `python scripts/verify_ui.py` and the Django test suite. A failing gate blocks the commit.
8. Commit in small logical commits (one per phase below), push after each phase to the working branch. Commit message ends with the attribution lines the harness gives you. Do not wait for confirmation.
9. Work test-first for logic that touches money, permissions, tenant isolation, or public endpoints.
10. Language of UI: English labels. Bangla-friendly: all text fields must accept Bangla (UTF-8), PDF output must render Bangla correctly (the repo already has `uharfbuzz` + reportlab; reuse the existing PDF font setup in `apps/attendance/pdf_export.py`).

---

## 1. Know the company first (this drives every design decision)

Signtech is a Bangladesh group with offices in Dhaka (Gulshan–Tejgaon Link Road) and Chittagong. Four business units, three public websites:

| Unit | Site | What it sells | How customers buy |
|---|---|---|---|
| Signtech Technology Ltd (HVAC) | signtechlimited.com | Samsung VRF (slim duct, cassette, 360° cassette), air-cooled inverter chillers, outdoor air processing units, WindFree splits, ducted AC, clean-room / cold-storage / precision cooling, consultancy, installation, AMC (annual maintenance). Also Daikin distribution, Ebara partner. Sectors: residential, office, restaurant/cafe, retail, hotel, hospital, gym, university, government (BPSC), mosque/convention hall. | Long B2B sales cycle: enquiry → site survey → load calculation → BOQ/quotation → negotiation → work order → installation (a PROJECT) → handover → AMC. |
| Signtech Display Solutions | display.signtechlimited.com | Samsung digital signage, interactive flip boards, video walls, outdoor/window displays, kiosks, e-paper. 28 models. **No prices on the site: quote-request model** (venue, screen size, quantity, location). | Lead from quote form / phone / WhatsApp → model suggestion → quote → delivery + install → warranty. |
| Signtech Emart | signtechemart.com | B2C/B2B lighting e-commerce (~280 products, BDT, own brand + LEDVANCE + OSRAM, warranty labels). | Mostly online orders, but big project/bulk enquiries (architects, contractors, interior designers) must become CRM leads. |
| Signtech Electronics | (smart-home) | Smart-home electronics. | Showroom/phone enquiries. |

Consequences for the CRM design:
- One CRM, but a **Business Unit** dimension on leads, opportunities, quotations, products and reports (HVAC / Display / Emart / Electronics). Each unit has its OWN pipeline stages and its OWN required fields (see section 5).
- Two sales motions must both work: (a) long project sales (HVAC), (b) fast quote-and-deliver (Display, Emart, Electronics).
- Leads arrive from the three websites + phone + WhatsApp + walk-in + referral + architect/consultant + tender. The website forms are built by the same team (TaiefLab), so provide a clean authenticated inbound API (section 7).
- Won HVAC/Display deals become PROJECTS in the existing `apps/projects` module (the company already tracks installation projects with Gantt, tasks, manpower). Do not rebuild projects; link to them.
- After handover, HVAC creates recurring revenue: AMC contracts with renewal reminders and service visits. This is a first-class CRM feature.

---

## 2. Step 0 — Audit what exists (do this before writing anything)

Read, do not assume. Findings below were observed on the repo at commit `c180257`; verify each one and fix it as part of this run.

Repo map: `apps/` = accounts, admin_panel, attendance, audit, backups, branches, employees, expense, leave, notifications, payroll, projects, schedule, staff, tenants, workflow. Project settings in `fieldtrack/settings.py`, root urls in `fieldtrack/urls.py`. Sidebar is `templates/cotton/sidebar.html` (1094 lines). Pinnable menu registry: `apps/audit/menu_registry.py`. RBAC tree: `apps/accounts/rbac_registry.py`.

Known problems you must resolve:

**Sidebar / navigation**
- `sidebar.html` is a 1094-line hand-written template. Menu items are duplicated in 3 places (sidebar.html, `menu_registry.py` PINNABLE_MENUS, `rbac_registry.py`). The same link (Reports Hub, Daily Report, Payroll Reports...) is repeated in several groups (lines ~490, 632, 900; ~835, 906). Active-state is computed by fragile string checks like `'/templates/' in path`.
- Valid `activeModule` values are hard-coded in an Alpine string array (`all, overview, people, work, finance, reports, administration, main, account`). `sidebar-dropdown.html`, `sidebar-submenu.html`, `sidebar-section.html`, `sidebar-link.html` already exist but the structure is flat and long; admins see ~60 links.

**Settings**
- Settings is NOT a module. The sidebar "Settings" link goes only to the office schedule page. Real settings are scattered: `/admin-panel/settings/schedule/`, `/admin-panel/settings/company/` (and a duplicate `apps/tenants` company view), AI settings under `/admin-panel/ai/settings/`, security policies, roles, backups, trash, audit logs, sessions.
- `CompanyConfiguration` (apps/tenants/models.py) holds company_name, timezone, date/time format, currency, contact_email, and `api_secret` stored as a plain CharField. Date/time format and currency are saved but are they actually used anywhere? Check: if not, they are fake settings and must be wired in (template filters + context processor) or removed.
- Many settings appear to exist only as env vars.

**Security (verify and fix)**
- `fieldtrack/settings.py`: `SESSION_COOKIE_SECURE`, `CSRF_COOKIE_SECURE`, `SECURE_SSL_REDIRECT` default to False and `SECURE_HSTS_SECONDS` defaults to 0 — production must be secure by default (key off `DEBUG`), not opt-in. `SESSION_COOKIE_AGE` is 30 days — make configurable in Settings with a sane default and idle timeout. No `CACHES`, no `LOGGING` config found, no rate limiting beyond `apps/accounts/login_protection.py`. No Content-Security-Policy. `X_FRAME_OPTIONS='DENY'` is fine. Confirm `SECRET_KEY` has no insecure fallback in prod, `ALLOWED_HOSTS` is not `*` in prod, `CSRF_TRUSTED_ORIGINS` is set.
- `CompanyConfiguration.api_secret` is plain text: encrypt at rest (reuse `apps/employees/bank_crypto.py` / `apps/backups/encryption.py` approach), mask on read, show only once on creation.
- Same for the AI provider keys (`AISetting.primary_api_key`, `fallback_configs`) and any Google Drive / push (VAPID) secrets: encrypted at rest, masked in UI, never logged, never in backups unencrypted.
- Media access: `fieldtrack/media_access.py` — confirm every media file (attendance photos, CRM attachments, quotation PDFs) is served only to authorised, tenant-scoped users.
- Run `python manage.py check --deploy` and clear every warning. Run `pip-audit` (or `uv pip audit`) on requirements and bump vulnerable pins. `django-debug-toolbar`, `django-browser-reload` must be impossible to enable in production.
- Repo hygiene: root contains `scratch_audit.py`, `scratch_audit_full.py`, `scratch_audit_results.json`, `before_seed.sqlite3`, `tmp/`, `backups/`, `PROJECT_ISSUES_AUDIT_REPORT.md`. Remove scratch/db files from git (and add to `.gitignore`); make sure no secret or real data is committed (`git log -p` search for keys; if found, report it in the final summary).

**Performance (verify with measurements, from earlier audit of `templates/cotton/app-shell.html`)**
- Infinite shimmer/ping animations on a hidden loader; four huge `blur-[110px]` background blobs; `backdrop-filter` topbar. These burn CPU on mid-range phones/WebView. Replace with static gradients or `prefers-reduced-motion`-aware light effects.
- Sound effect on every click plus an ~80 ms delay before link navigation, sound on by default. Remove the artificial delay; sound default OFF and a user preference.
- Three separate pollers per tab (topbar notification count 30 s, `notification_poller.js` 25 s, lock-screen heartbeat 30 s). Merge into ONE visibility-aware poller (pause when tab hidden, back-off on error) — or SSE if simple; keep it one request.
- 8 blocking `<head>` scripts including the full lucide bundle (~430 KB). Defer scripts, self-host, use a lucide subset/sprite of icons actually used, `defer`/`async`, preload fonts, set long cache + hashed filenames for static (WhiteNoise `CompressedManifestStaticFilesStorage`, `max-age` 1 year for hashed files; currently 60 s).
- HTML 250–430 KB per page, GZip already in MIDDLEWARE but check the large inline JSON/templates; move big inline scripts to cached static files.
- `GlobalTaskListView` (`apps/projects/views.py`) is unpaginated. Audit EVERY list view for pagination, `select_related/prefetch_related`, N+1 queries (use `assertNumQueries` tests on the top 15 pages), and missing DB indexes on filter/sort columns (tenant, status, owner, dates).
- Attendance photo thumbnails load the full image and `media_access.py` sends `no-store`: generate thumbnails (imagekit is installed), serve with private caching + ETag.
- Add Redis-or-LocMem `CACHES` (configurable by env, LocMem default) and cache permission/menu resolution per user for a few minutes with invalidation on role change.
- Targets (measure before/after with the local recipe: fresh SQLite via `SQLITE_PATH`, `migrate`, `seed_data`, seed operational data): dashboard and CRM list pages ≤ 25 DB queries, server time < 300 ms on seeded data, HTML < 120 KB gzipped-friendly, no layout shift, Lighthouse performance ≥ 85 on mobile emulation for dashboard + CRM leads list.

**Known test state**: `python manage.py test apps.payroll apps.employees` — 5 payroll period-sync tests were failing; payroll sync depends on `AttendanceCoverageRecord` rows created by `reconcile_coverage` and there is no scheduler config in the repo. Fix the failures (do not skip/disable tests). Add a documented scheduler entry (management command + cron/systemd/Docker example in `docs/`) for `reconcile_coverage`, `mark_daily_absences`, and the new CRM jobs (section 9).

Record everything you measured and fixed in `docs/CRM_RELEASE_NOTES.md` (short, factual) — this is the only document you create besides the in-app help.

---

## 3. Pillar A — "Make the UI easy to use"

Goal: a new salesperson or HR clerk understands every screen in 10 seconds. Concrete practices, apply them everywhere, not only CRM:

1. **One page pattern**: page header (title, one-line purpose, primary action button on the right) → filter bar → content (table/kanban/cards) → pagination. Use the same `c-page-header`, `c-filter-bar`, `c-table` everywhere. Primary action is always ONE solid button; secondary actions go in a "⋯" menu.
2. **Task-first dashboards**: the first screen answers "what should I do now?" (my follow-ups due today, overdue leads, pending approvals), not a wall of charts.
3. **Real empty states** (icon + one sentence + the action that fixes it), **skeleton loaders** (existing `c-skeleton`) for HTMX partials, **toasts** for results, **inline validation** (field-level errors next to the field, plus `c-form-error-summary`), **confirm dialogs** only for destructive actions with the object's name in the text, **Undo toast** for soft delete.
4. **Forms**: group in `c-form-section`, ≤ 7 fields visible by default, "More details" accordion for the rest, sensible defaults (owner = me, branch = my branch, currency BDT, date = today), autofocus first field, Enter submits, unsaved-changes warning, Bangla input works.
5. **Search everywhere**: the existing command palette / search modal (`c-command-palette`, `c-search-modal`, `apps/accounts/search_service.py`) must also search CRM (leads, contacts, accounts, quotations by number/phone/name). Phone search must normalise `+8801…`, `01…`, `8801…`.
6. **Keyboard + touch**: visible focus ring, `/` focuses search, `g l` → leads (optional), 44 px min touch targets, tables become cards on mobile (existing `gantt-mobile-card` pattern shows the idea), bottom nav (`c-bottom-nav`) for staff.
7. **Accessibility**: labels on all inputs, `aria-expanded` on dropdowns, contrast ≥ 4.5:1 in light AND dark mode, no information by colour only (status pills always have text).
8. **Consistency sweep**: one date format, one money format, one status-colour mapping (single `status-pill` map), one wording for the same thing (don't have "Leads" and "Enquiries" together).
9. **Contextual help**: a small "?" on complex pages (quotation builder, pipeline settings) opening a short tooltip/slide-over — text lives in the template, no external docs.
10. **Speed feel**: remove artificial delays, optimistic UI for drag-drop on kanban, HTMX partial swaps for filters (no full reload), `hx-boost` where already safe.

---

## 4. Pillar B — Sidebar: organised, dropdown based, data-driven

Replace the 1094-line hand-written sidebar with a **single navigation registry** and a thin renderer.

Design:
- ONE source of truth: a Python registry (e.g. `apps/accounts/navigation.py`) defining groups → items → optional sub-items, each with: `key`, `label`, `icon`, `url_name`, `permission` (RBAC codename), `match` (list of URL-name prefixes used for active detection — NOT string-contains on paths), `badge` (name of a count provider), `roles/shell` (admin | staff), `search_keys`. `menu_registry.PINNABLE_MENUS` and the sidebar must be derived from this registry; the RBAC `HIERARCHY_DEFINITION` must reference the same keys (add a test that fails if a nav key has no permission or a permission has no nav key).
- Filtering by permission happens in Python (cached per user, invalidated on role change); the template only renders what the user may see. Hidden-by-Alpine-only is not security.
- Render with the existing `c-sidebar-dropdown` + `c-sidebar-submenu` + `c-sidebar-link` components. Use `<c-sidebar-section>` for small uppercase group titles.

Information architecture (admin shell). Max 9 top-level entries, each a dropdown, at most 7 children each, each page appears in exactly ONE place (pinned/favourites may duplicate on purpose):

1. **Home** — Dashboard (single link, no dropdown), Notifications
2. **CRM** (new) — Overview · Leads · Pipeline (Kanban) · Accounts · Contacts · Quotations · AMC & Service · Activities & Follow-ups · Products · CRM Reports
3. **People** — Employees (directory, new, departments, designations), Branches, Org chart/hierarchy
4. **Attendance & Leave** — Live attendance, Logs, Manual entry, Reports (daily/monthly/employee/absence), Leave requests/types/balances, Shifts & calendar
5. **Projects & Tasks** — Projects, Tasks, Templates, Gantt/planner, Project reports
6. **Finance** — Payroll (runs, components, structures, salary setup, payslips), Expenses, Payroll reports
7. **Reports & Analytics** — hub only; other modules link their reports from their own dropdowns plus appear here once
8. **AI Workspace** — Assistant, Insights, Smart reports
9. **Settings** (new real module, section 7)

Staff shell keeps the bottom nav; do not show admin dropdowns to staff.

Behaviour:
- Accordion: opening one dropdown closes others (unless user pins), the group containing the active page auto-opens on load, state remembered in `localStorage`, ARIA correct (`aria-expanded`, `aria-controls`, roving focus with arrow keys).
- Collapsed (icon-only) mode with flyout submenu on hover/focus; mobile = off-canvas drawer with scrim, closes on navigation, trap focus.
- Sidebar search box filters items AND shows which dropdown they belong to.
- Badges (pending leave, pending expense, my follow-ups due) come from ONE cached context provider, not per-item queries.
- Pinned/favourite items (existing feature) keep working and use registry keys.
- Active state must be right for detail pages (e.g. a lead detail highlights CRM → Leads).
- Server-render the sidebar once; no layout jump on load; remove the hard-coded `valid` module array.
- Tests: a test per role (admin, hr, manager, sales, staff) that renders the sidebar and asserts exactly the expected links; a test that every `url_name` in the registry reverses.

---

## 5. Pillar C — The CRM module (`apps/crm`)

Create a new Django app `apps/crm`, register in INSTALLED_APPS, urls under `/crm/`, RBAC module `crm`, nav group CRM. Keep views thin: business logic in `apps/crm/services/` (lead_service, pipeline_service, quotation_service, amc_service, assignment_service, import_service, report_service), same pattern as `apps/projects/services`.

### 5.1 Data model (all tenant-scoped, audited, indexed)

Design the exact fields yourself but cover at least:

- **BusinessUnit** (hvac, display, emart, electronics; configurable) — name, code, colour, default pipeline, quote prefix (e.g. `HV-2026-0001`, `DS-…`, `EM-…`).
- **Pipeline** + **PipelineStage** per business unit: ordered stages, `probability %`, `is_won`, `is_lost`, `required_fields` (JSON list), `sla_days`. Seed defaults:
  - HVAC: New Enquiry → Contacted → Site Survey Scheduled → Survey Done → Proposal/BOQ Sent → Negotiation → Won → Lost.
  - Display: New Quote Request → Model Suggested → Quote Sent → Negotiation → Won → Lost.
  - Emart/Electronics: New → Quoted → Won → Lost.
  Stage moves enforce required fields (e.g. cannot move to "Proposal Sent" without an approved quotation; cannot mark Lost without a lost-reason).
- **LeadSource** (Website–HVAC, Website–Display, Website–Emart, Phone, WhatsApp, Walk-in, Referral, Architect/Consultant, Tender, Exhibition, Facebook/LinkedIn) and **LostReason** lists (configurable).
- **Account** (company/individual): name, type (end customer, contractor, architect/consultant, interior designer, dealer, government), industry/sector (restaurant, hotel, hospital, retail, office, education, residential…), address + city/district, Dhaka/Chittagong region, website, TIN/BIN optional, owner (Employee), parent account, tags, credit status. Duplicate detection on normalised phone/email/name.
- **Contact**: belongs to Account(s), name (Bangla ok), designation, phones (multiple, normalised E.164 `+8801…`), WhatsApp flag, email, preferred channel, do-not-contact flag.
- **Lead**: business unit, source, status, owner, branch, contact/account (or raw name/phone for web leads), requirement summary, **requirement details** (HVAC: building type, area sqft, floors, tonnage estimate, brand preference, new/retrofit; Display: venue, screen size, quantity, model of interest, indoor/outdoor; Emart: product list, quantity), budget range, expected close date, score (0–100, rule-based: source quality, budget given, response speed, sector), UTM/page URL of the website form, consent flag. Lead → **convert** to Account + Contact + Opportunity in one atomic action (reuse existing records when duplicates are found, with a merge-preview screen).
- **Opportunity**: lead origin, account, contact, business unit, pipeline stage, amount (BDT), probability (stage default, overridable), expected close, owner, products (lines), competitor, next step + next-step date, won/lost info, linked Project (FK to `apps.projects.Project`, nullable), linked quotation(s).
- **Product / ProductCategory** (CRM catalogue, not the Emart shop): SKU/model code (e.g. `AG070KSVANH`), brand (Samsung, Daikin, LEDVANCE, OSRAM, Signtech), business unit, category, specs JSON (capacity kW/tonnage, size, brightness nits…), unit price list (BDT, effective dates, tax %), warranty months, active flag. Provide CSV import. Seed a small realistic catalogue (a few Samsung VRF/chiller/signage models named on the websites) so the UI is not empty — mark seed data as demo and create it only through `seed_crm_demo` management command, never in migrations.
- **Quotation** (+ **QuotationLine**, **QuotationVersion**): number from per-unit sequence (race-safe, DB-level uniqueness, `select_for_update`), versions (revising creates v2 and keeps v1 read-only), lines (product or free text, qty, unit, unit price, discount %, tax %), totals computed in ONE service using `Decimal` (never float), rounding rule documented, terms & conditions template, validity date, payment terms, delivery/installation terms, warranty text, status (draft → pending approval → approved → sent → accepted/rejected/expired), **approval rule**: discount above a configurable % (default 10) needs manager approval via the existing `apps/workflow` engine (read it and reuse; if it does not fit, extend it rather than duplicating). **PDF** with company letterhead from Settings, Bangla-safe font, line table, totals in words (English + optional Bangla), signature block; **Send** by email (and a "copy WhatsApp message" button with a pre-filled text + PDF link; no WhatsApp API required).
- **Activity**: type (call, meeting, site visit, email, WhatsApp, note, task), subject, outcome, due date/time, done flag, owner, linked to lead/opportunity/account/contact (generic relation or explicit nullable FKs — pick one and justify), duration, location (optional GPS using existing `location_*` JS rules). Logging a call can take ≤ 3 taps on mobile.
- **FollowUp/Reminder**: derived from Activities with due date; "Next step" on Opportunity creates one automatically.
- **SiteSurvey** (HVAC): scheduled date, assigned engineer (Employee), address/GPS, checklist (rooms, ceiling height, power availability, outdoor-unit location, pipe route), photos (reuse upload + thumbnail pipeline), measurements, outcome → feeds the BOQ.
- **AMCContract** (+ **AMCVisit**, **ServiceTicket**): account, covered equipment list (model, serial, install date, warranty end), start/end, visit frequency (quarterly…), price, status; auto-generate visit schedule; ticket (breakdown complaint) with priority/SLA, assigned technician (Employee), parts used, closure note, customer signature (canvas). Renewal pipeline: contracts ending in 60/30/7 days appear in a "Renewals" tab and create follow-ups automatically.
- **Attachment** (files on any CRM object) with type/size/extension allow-list, virus-safe handling (no execution, `Content-Disposition: attachment` for non-images), served through the authorised media path.
- **Tag**, **SavedView/Filter** (per user), **CRMSettings** (per tenant: lead auto-assign mode, SLA hours, discount-approval threshold, quote validity days, number formats, default T&C, working hours for SLA).

### 5.2 Screens (all responsive, cotton-based, HTMX partials)

1. **CRM Overview**: my day (follow-ups due/overdue, new unassigned leads, quotes expiring), funnel by stage, pipeline value by business unit, won/lost this month, response-time SLA, top sources. Role-aware: salesperson sees own data, manager sees team, admin sees all (use existing scoping helpers in `apps/*/scoping.py` as the pattern: add `apps/crm/scoping.py`).
2. **Leads list**: filters (unit, source, status, owner, date, score, city, tag), quick search, saved views ("My new leads", "Unassigned", "Overdue follow-up"), bulk actions (assign, change status, tag, export), column chooser, inline owner change. Lead detail: summary header with big phone/WhatsApp/email action buttons (`tel:`, `https://wa.me/…`, `mailto:`), timeline (activities, status changes, emails, quotes), requirement details, files, duplicates warning, "Convert" and "Mark lost" actions.
3. **Pipeline (Kanban)**: columns = stages of the selected business unit, cards show account, amount, owner avatar, next-step date (red when overdue), drag & drop with server validation of required fields and optimistic UI + rollback on error, column totals, filters, WIP-friendly mobile view (stage tabs, not horizontal scroll). Reuse `kanban-card` / `kanban-column`.
4. **Accounts / Contacts**: 360° view — contacts, opportunities, quotations, projects, AMC, tickets, files, timeline, lifetime value.
5. **Quotation builder**: product picker with search, repeat-last-quote clone, live totals (Alpine) that are ALWAYS re-validated on the server, version history diff, approval status banner, PDF preview, send.
6. **Site survey**: mobile-first checklist with camera upload; works offline-tolerant (queue draft locally using the existing `static/js/offline` + `punch_draft.js` pattern; if too heavy, at least do not lose the form on connection drop).
7. **AMC & Service**: contract list, renewals, visit calendar (also pushed into `apps/schedule` calendar as events), ticket board, technician workload.
8. **Activities**: my tasks/calls list, calendar view, quick-add; "log call" bottom sheet (existing `forgot-checkout-sheet` shows the sheet pattern).
9. **CRM Reports**: funnel & conversion by stage and unit, win/loss with reasons, lead source ROI (leads → won value), sales rep leaderboard, forecast (weighted pipeline by month), aging of stuck deals, quotation turnaround time, AMC renewal rate, first-response time. Every report: date range, unit/branch/owner filters, CSV + XLSX (openpyxl) + PDF export gated by `export` permission, numbers identical across screen/CSV/PDF (one service, three renderers — the attendance module had parity bugs; add parity tests like `apps/admin_panel/tests_*_parity.py`).
10. **Import/Export**: CSV/XLSX import for leads/accounts/contacts/products with a column-mapping step, dry-run preview with row errors, duplicate policy (skip / update / create), batch size limits, background-safe (chunked transactions), downloadable error file. Export respects permissions and scoping.

### 5.3 Business rules & logic (implement exactly, with tests)

- **Assignment**: new web lead → auto-assign by configurable mode: round-robin within the unit's sales team and branch (Dhaka/Chittagong by city), skip employees on leave today (use `apps/leave`) or absent/not checked in (optional toggle). Unassigned after SLA → escalate notification to manager.
- **SLA**: first response target (default 30 min in working hours); breach flag + notification; report on average first-response time.
- **Duplicates**: same normalised phone OR email within 90 days on an open lead → attach as new "enquiry" to existing lead rather than creating a second lead; show badge "repeat enquiry".
- **Stage rules**: forward/backward moves allowed per pipeline config; Won requires amount + (for HVAC) an accepted quotation; Lost requires reason; reopening requires permission and writes an audit entry.
- **Won → Project**: "Create project" button copies account, name, value, expected dates and creates a `projects.Project` (and optional task template from `projects` templates), links both ways, and notifies the project manager. Idempotent (cannot create twice).
- **Won → AMC**: at project handover offer to create an AMC contract prefilled with the equipment list.
- **Quote money math**: line total = qty × unit price − discount; tax per line or per quote (config); all `Decimal`, quantised to 2 places, totals are sum of rounded lines; tests with awkward numbers (e.g. 3 × 33.333, 7.5 % tax, 100 % discount, zero qty rejected).
- **Number sequences**: unique per tenant+unit+year, gap-tolerant, concurrency-tested.
- **Expiry**: quotations past validity date → `expired` by nightly job; open leads with no activity for N days → "stale" flag + follow-up task.
- **Privacy**: do-not-contact respected by bulk actions; consent recorded for web-form leads; export logs written to audit.

### 5.4 Real-time examples to design against (use as acceptance tests)

1. *HVAC*: Rahim from "Lalon University" submits the contact form on signtechlimited.com choosing "Chiller / 65 kW". Lead is created in HVAC pipeline, source "Website–HVAC", city Dhaka → auto-assigned to the next sales engineer who is present; manager gets nothing unless 30 min pass. Engineer calls (logs call, outcome "site visit agreed"), schedules a site survey → survey engineer gets a notification and a calendar event. After survey, BOQ built from catalogue with 12 % discount → needs manager approval → approved → PDF sent by email → stage "Proposal Sent" → follow-up in 3 days auto-created → customer accepts → opportunity Won → "Create project" → installation project appears in Projects with the account and value → on handover an AMC contract (quarterly visits) is created → 30 days before expiry a renewal follow-up appears for the owner.
2. *Display*: Walk-in message on WhatsApp: "75 inch outdoor display for a restaurant in Chittagong". Staff creates a lead in 20 seconds from mobile (name, phone, requirement; unit Display; source WhatsApp). System suggests the same phone exists as a contact (repeat customer) and links it. Quote with model OH75A generated from the catalogue in 3 taps, WhatsApp text copied, sent. Customer silent for 5 days → lead appears in "Overdue follow-up", rep logs "no answer" → next follow-up auto +2 days; after 3 attempts the system suggests marking Lost with reason "No response".
3. *Emart bulk*: an architect enquires for 400 LED panel lights through the Emart site → lead in Emart pipeline, tagged "Bulk"; quote approved because discount 18 % > threshold; won; no project created (option off for Emart).
4. *Duplicate*: same phone submits the Display form twice within an hour → single lead, timeline shows "Repeat enquiry ×2", no double assignment.

---

## 6. Pillar D — Integration with the existing system

- **Employees/Branches**: owners, engineers, technicians are `employees.Employee` records (master model; remember legacy `EmployeeProfile` exists — do not couple CRM to it). Scoping follows branch/hierarchy rules already in `apps/employees/scoping.py` + `hierarchy_services.py` (a manager sees their reports' leads).
- **RBAC**: add module `crm` to `HIERARCHY_DEFINITION` with submodules/menus (leads, pipeline, accounts, contacts, quotations, amc_service, activities, products, reports, crm_settings) and actions (view/add/edit/delete/approve/export/execute). Seed role presets: `sales_executive`, `sales_manager`, `service_engineer`, `crm_admin`. Run the registry sync command and make sure existing roles (`admin`, `system_owner`, `hr`, `manager`) keep their access and `staff/employee` get none by default.
- **Notifications**: use `apps/notifications` (in-app + web push already exist): new lead assigned, SLA breach, quote approved/rejected, follow-up due (morning digest at 09:00 Dhaka + 15-min before timed activity), AMC renewal, ticket assigned. Respect per-user notification preferences; no duplicate pushes; deep-link to the object.
- **Schedule/Calendar**: surveys, meetings, AMC visits show in `apps/schedule` calendar with permission filtering.
- **Projects**: Opportunity ↔ Project link (section 5.3). Project detail shows the originating opportunity/quote.
- **Workflow**: discount approval through `apps/workflow`.
- **Audit/Trash**: all CRM models in audit signals and trash UI; restore works.
- **Backups**: add CRM models to `apps/backups` export/import (portable export tests exist — extend them so a CRM round-trip passes).
- **Search/Command palette**: section 3.5.
- **AI Workspace** (`apps/admin_panel/ai_service.py`): add CRM context (pipeline summary, stale deals) behind the existing "include operational context" setting; AI never sees contact phone/email unless setting allows (mask by default).
- **Dashboard**: add one CRM widget row to the admin dashboard for users with crm.view.

---

## 7. Pillar E — Public/inbound lead API (for the 3 websites)

- Endpoint `POST /api/crm/inbound/leads/` (JSON). Authenticated by per-source API key + HMAC-SHA256 signature of body with timestamp header (reject > 5 min skew, replay-protected by nonce cache). Keys created and rotated in Settings → Integrations; stored hashed/encrypted; shown once.
- Strict schema validation, max body 32 KB, field length caps, strip HTML, phone normalisation, honeypot field, per-key and per-IP rate limit (e.g. 20/min), CORS limited to the three site origins (configurable), CSRF-exempt ONLY for this endpoint, returns generic errors (no stack traces/enum of internals), idempotency key header to avoid double submits.
- Maps `unit` and `source` from the key, so the Display site only ever creates Display leads. Writes an audit event, triggers assignment + notification.
- Provide a documented JSON contract in `docs/crm_inbound_api.md` with curl examples and the exact snippet the websites' developer (TaiefLab) should paste. Include a health endpoint and a "send test lead" button in Settings.
- Also: email-to-lead is OUT of scope; WhatsApp Business API is OUT of scope (only deep links).

---

## 8. Pillar F — Make Settings a fully functional module

Create **Settings** as a real top-level module with a left sub-nav (tabs on mobile). Every setting must be persisted, validated, permission-gated (`settings.view` / `settings.edit`), audited (who changed what: before/after, secrets masked), cached with invalidation, and actually USED by the app. No decorative settings.

Sections:
1. **Company profile**: legal name, display name, logo (upload → resized, used in PDF letterhead + login + emails), address, phones, email, website, TIN/BIN, business units list. Timezone, date format, time format, currency & symbol, number grouping (lakh/crore), week start day, language (English default). Wire to a context processor + template filters so every page/PDF/export honours them.
2. **Branches & working schedule**: absorb the existing office schedule/attendance-policy page (`OfficeScheduleView`) — keep URLs working with redirects.
3. **Attendance rules**: late grace, geofence, photo/GPS requirements, holidays/weekends (existing AttendancePolicy models) in one place.
4. **Leave, Payroll, Expense defaults**: leave year start, carry-forward, payroll cut-off day, rounding, expense categories/limits.
5. **CRM settings**: pipelines & stages editor (drag reorder, probability, required fields), lead sources, lost reasons, assignment mode, SLA, quote numbering, discount threshold, T&C templates, tax rates, product categories, tags.
6. **Roles & Access**: link to existing role manager (move it under Settings); permission matrix with module → action grid, search, "copy role", effective-permission preview for a user ("why can/can't this user see X").
7. **Security**: password policy, MFA enforcement (per role), session timeout (idle + absolute), trusted devices, login-protection thresholds, IP allow-list (optional), security policies (existing page absorbed), active sessions, login activity.
8. **Notifications**: global toggles per event type and channel (in-app, push, email), quiet hours, email sender settings (SMTP host/port/user/password encrypted, "send test email" button), push (VAPID) status.
9. **Integrations**: inbound lead API keys (section 7), Google Drive backup connection, AI providers (move the existing AI settings here, keys masked), webhooks (optional outbound on lead.created / quotation.accepted with HMAC signing and retry — only if time allows; otherwise omit the UI, never show a dead tab).
10. **Data & Backup**: backups (existing), trash retention, audit-log retention, data export, "danger zone" with typed-confirmation.
11. **Audit & Logs**: audit logs, activity logs, trash (moved under Settings → but keep a shortcut for users with only audit permission).
12. **Appearance & personal**: per-user theme (light/dark/system), sound effects (default OFF), compact mode, default landing page. Personal settings are under the avatar menu, not under admin Settings.

Implementation rules: a single `SettingsRegistry`/service reads and writes settings with typed validation and a per-tenant cache; settings pages use ONE shared layout (cotton `c-settings-layout`, `c-settings-card`), a sticky "Save changes" bar that shows dirty state, success toast, and error summary; never save secrets in plain text; destructive settings need re-auth (existing `accounts/reauth.html`). Add a "Settings health" card on the overview: red/amber items such as "SMTP not configured", "No backup in 7 days", "MFA not enforced for admins", "DEBUG on".

---

## 9. Background jobs

Add management commands (idempotent, safe to re-run, log counts) plus documented scheduling (cron/systemd/Docker): `crm_assign_unassigned`, `crm_sla_check`, `crm_followup_digest`, `crm_expire_quotations`, `crm_amc_renewals`, `crm_stale_leads`, and keep `reconcile_coverage`, `mark_daily_absences`. Provide `docs/scheduling.md` with exact crontab lines for Asia/Dhaka. Add a health "last run" record visible in Settings health.

---

## 10. Security checklist for the whole run (each item gets a test or a documented check)

- Tenant isolation: tests that user of tenant A gets 404 (not 403, not data) for tenant B's lead/quote/attachment ids on every CRM view and on the PDF/media endpoints.
- IDOR: object-level permission + scoping on every detail/edit/delete/PDF/attachment view; list endpoints cannot be widened by query params.
- Mass assignment: use explicit form/serializer fields, never `**request.POST`.
- XSS: no `|safe` on user content; rich text (T&C, notes) sanitised on save with an allow-list; CSP header (report-only first, then enforce with nonces; Alpine/HTMX must keep working — pick the Alpine CSP build or nonce inline scripts).
- CSRF on every state-changing request including HTMX (`hx-headers` with token; existing `csrf_provider.js`).
- File uploads: extension + MIME + size allow-list, random file names, stored outside static, images re-encoded.
- Rate-limit login, password reset, inbound API, search, export.
- Logs never contain secrets, phone numbers in bulk, or full request bodies.
- Secure defaults in prod (section 2), `check --deploy` clean, dependency audit clean, `DEBUG` false assertion in prod settings, error pages (`404.html`, `500.html`) leak nothing.
- Exports (CSV/XLSX): prevent CSV/Excel formula injection (prefix cells beginning with `= + - @` with `'`).
- Soft-deleted data never appears in lists, search, reports or API.

---

## 11. Performance checklist for the CRM and the whole app

- Index design written per model (tenant+status+owner, tenant+created_at, phone normalised, quotation number unique).
- List pages: server-side pagination (25/page default, max 100), `only()`/`defer()` for heavy columns, `select_related` for FKs, `prefetch_related` for lines/tags, counts via one annotated query; no per-row queries (assert with `assertNumQueries`).
- Kanban: load only first 30 cards per column, "load more" per column via HTMX.
- Reports: aggregate in the DB (`annotate`, `Sum`, `Count` with `filter=`), never in Python loops over all rows; cache heavy report results 60–300 s keyed by filters+tenant.
- Static: hashed + compressed + far-future cache; fonts preloaded; lucide trimmed; images lazy; critical CSS not blocked.
- Pollers merged (section 2). Web push preferred over polling for instant events.
- Run a load smoke (e.g. `locust` or a simple `ab`/script) against seeded data with 20k leads, 5k accounts to prove list/kanban/report speed; record numbers in `docs/CRM_RELEASE_NOTES.md`.

---

## 12. Testing — "0 bugs" means proven, not claimed

- Unit/service tests for every business rule in 5.3 (money math, sequences with concurrency, assignment, SLA, duplicates, stage rules, conversion atomicity — a failure mid-convert leaves NO partial records).
- View tests per role (admin, sales manager, sales exec, service engineer, hr, plain staff) for list/detail/create/edit/delete/export, plus 404 on other tenants.
- Parity tests: report numbers equal across HTML, CSV, XLSX, PDF.
- API tests: signature, replay, skew, rate limit, oversized body, bad JSON, wrong unit mapping, idempotency.
- Migration tests: `makemigrations --check --dry-run` clean; migrate from the current schema on a copy of seeded data; reverse migration works where reasonable.
- UI: `python scripts/verify_ui.py` passes; add a test that no template under `templates/` contains a self-closing `<c-…/>`; browser smoke with the preinstalled Playwright (Chromium at `/opt/pw-browsers`) for: login → sidebar dropdowns open/close and keyboard nav → create lead → drag a card → create quotation → download PDF → change a setting and see it applied. Capture and fix every console error and failed network request. Test at 360 px, 768 px, 1280 px widths and in dark mode.
- Fix the 5 known failing payroll tests; the FULL suite (`python manage.py test`) must be green. No skipped/disabled tests added.
- `python manage.py check --deploy`, `makemigrations --check`, `collectstatic --noinput`, `pip-audit`, and (if configured) ruff/flake8 all clean.

---

## 13. Execution order (commit + push after each step)

1. Audit + baseline: run the full tests, `check --deploy`, record query counts/timings of top pages (baseline numbers into release notes). Clean repo hygiene. Fix the failing payroll tests.
2. Security + performance foundation (settings hardening, CACHES, LOGGING, static caching, loader/animation/sound/poller fixes, encrypted secrets, pagination/N+1 fixes).
3. Navigation registry + new sidebar + RBAC sync + tests.
4. Settings module (shell, company profile, wiring of formats/currency, security, notifications, integrations skeleton, migration of old pages with redirects).
5. CRM data model + migrations + services + RBAC + audit/trash/backup hooks.
6. CRM screens (leads → pipeline → accounts/contacts → activities → quotations/PDF → surveys → AMC/service → reports → import/export → overview).
7. Inbound API + docs + jobs + notifications + calendar/projects/workflow/AI integrations.
8. UI consistency sweep across old modules (page pattern, empty states, forms).
9. Full test/QA pass (section 12), measure after-numbers, fix everything found, write `docs/CRM_RELEASE_NOTES.md`, final push.

Use the current working branch given by the harness; open a PR at the end only if one is not already open for that branch.

---

## 14. Definition of Done (verify each line yourself before finishing)

- [ ] Sidebar is registry-driven, ≤ 9 dropdowns, each page in one place, correct active states, keyboard accessible, tested per role.
- [ ] CRM covers: leads → opportunities → quotations (versions, approval, PDF) → won → project → AMC/service; reports; import/export; inbound API; jobs; notifications; calendar; audit/trash/backup.
- [ ] Settings module complete; every setting is persisted, validated, audited, and observably used; secrets encrypted and masked.
- [ ] No dead buttons, fake numbers, placeholder text, console errors, 4xx/5xx on page loads, or untranslated/garbled Bangla in PDFs.
- [ ] Tenant isolation + IDOR + XSS + CSRF + upload + rate-limit tests present and green; `check --deploy` clean; dependency audit clean.
- [ ] Performance targets in section 2 met and the numbers recorded.
- [ ] Full test suite green, `verify_ui.py` green, migrations consistent, `collectstatic` OK.
- [ ] Repo clean of scratch files/DBs/secrets; `.gitignore` updated; docs: `docs/CRM_RELEASE_NOTES.md`, `docs/crm_inbound_api.md`, `docs/scheduling.md`.
- [ ] Everything committed and pushed.

## 15. Out of scope (do NOT touch)
Android app / Play Store / WebView code (`app/`, `twa-manifest.json`, gradle files) — it comes in a later phase; just keep all new pages responsive, touch-friendly, and free of features that break inside a WebView (no popups/`window.open` dependence, no hover-only actions). Public e-commerce checkout for Emart, WhatsApp Business API, email-to-lead parsing, accounting/invoicing ledger.

## 16. Final message you must produce
A short summary (≤ 200 words): what was built, the before/after measurements, test counts, decisions you made where the spec was open, and anything genuinely not done with the reason. Do not claim anything you did not verify by running it.
