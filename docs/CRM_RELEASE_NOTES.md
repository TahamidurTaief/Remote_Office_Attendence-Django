# CRM release notes

> ## ⚠ DO FIRST
>
> **This repository is public, and its history contains staff databases, 931 attendance photos, an old `SECRET_KEY` and the Android
> signing key.** Anyone may have copied them already. Merging this branch does not remove them.
>
> 1. **Make the repository private** (GitHub → Settings → General → Danger Zone). The second repository named in `docs/SECURITY_ROTATION.md` too.
> 2. **Replace every key and password** as described in [`docs/SECURITY_ROTATION.md`](SECURITY_ROTATION.md).
> 3. Afterwards, if wanted, clean the history with `git filter-repo`. This also makes cloning about 865 MB smaller. Everyone has to clone again.
>
> Only the owner can do these steps. None of them has been done.


## Part 1: tests on PostgreSQL and security (24 December 2026)

Branch `feat/crm-settings-navigation`, continued from `fb1693c` (the branch had already been merged into `main` by then).

### Test results

| | Passed | Failed | Errors | Skipped |
|---|---|---|---|---|
| PostgreSQL 16.13, before | 909 | 3 | 6 | 2 |
| PostgreSQL 16.13, after | 1003 | 0 | 0 | 3 |
| SQLite, before | 906 | 0 | 3 | 11 |
| SQLite, after | 982 | 0 | 0 | 24 |

Skips: on PostgreSQL two tests of the SQLite backup path and the PHP example (PHP was not installed). On SQLite 23 tests that need
PostgreSQL (row locks, `pg_dump`) and the PHP example.

Gates: `verify_ui.py`, `scripts/check_secrets.py`, `makemigrations --check` pass. `check --deploy` has 0 warnings; W021 (HSTS preload)
stays silenced because the app runs on a subdomain. `pip-audit`: one finding, Pillow 13.0.0 / CVE-2026-137940, no fixed release exists.

### Defects found and fixed

- **Double click on "Won" (PostgreSQL only).** `select_for_update()` together with `select_related()` answered "does not exist" to the
  second request, because PostgreSQL checks the joins again after waiting. Use `apps.tenants.query.locked(record)`. The same pattern was
  replaced in convert, approve, create project and renew.
- **Website enquiries were lost under load (PostgreSQL only).** Requests with and without an `Idempotency-Key` locked the same two rows in
  opposite order. With 16 at once, 8 to 15 were answered with 503 because of deadlocks. Now there is one order and all are stored.
- **Adding an employee crashed on PostgreSQL**, and `seed_operational_data` needed fixed ids.
- **Absence report, Excel and PDF:** every request ended in an error (`NameError`), on any database.
- **Check-in page showed "2" notifications** when there were none.
- **Backups:** the `.sql` copy was never deleted; a failed backup left staff data on disk unencrypted.
- **CRM overview** loaded the person of every follow-up with a query of its own.
- **Payroll rules** are read from the database each time. The cached copy saved no query.
- **Tests that disturbed others:** two migration tests left the tables of other modules deleted, the browser suites (which never started
  before, because the path to Chrome was fixed) left requests running, and two tests failed only right after midnight. Live-server tests
  use `LiveServerDatabaseMixin`, and tests that go back to an old migration use `migrate_to_latest`, both in `fieldtrack/testing.py`.
- `tests_mobile_web_ui`: "connection already closed" was the test calling `response.close()`, which ends the connection that holds the
  test's transaction. The code was right: a real download from a server on PostgreSQL works and the log is clean.

### Security

| Item | State |
|---|---|
| Secrets in history | `docs/SECURITY_ROTATION.md`; guard script in the UI gate, pre-commit hook and CI; `manage.py rotate_secret_key` re-encrypts stored secrets |
| Uploads | `fieldtrack/uploads.py`: only JPEG, PNG and WebP can be decoded in the whole process, 50 megapixel limit, photos are encoded anew when saved (drops GPS data). Employee documents accepted any file type before |
| XSS | Payloads on 40 pages, 18 searches and 8 forms, plus a scan of every template. No new hole found |
| CSP | Enforced policy as before. The stricter one, without inline scripts, is now sent as report-only (`CSP_REPORT_ONLY=False` turns it off) |
| Visitor address | One helper; new `TRUSTED_PROXY_NETWORKS`. 13 audit entries used the address of the proxy |
| Exports | One sanitiser, every export tested, and a test that fails when a new export bypasses it |
| Redirects | Only a path on this site, for re-authentication and all "back to the page before" redirects |
| Revoked rights | Gone on every worker with the next request, also without Redis: `CustomUser.rbac_version` is part of the cache key |
| Roles | 7 roles against every menu page and CRM address, suspended user, other company (404) |
| Inbound API | Shell and Node examples of the docs run as printed. Audit entry tested; deadlock fixed, see above |
| Pages of signed-in people | `Cache-Control: private, no-cache`; service worker test keeps business pages out of the cache |

### For whoever deploys this

- Migration `accounts.0021`.
- If staff reach the app from a private network without a proxy, set `TRUSTED_PROXY_NETWORKS` to the address of the proxy alone.
- `pg_dump` has to be installed where backups run.

### Open

- **Both GitHub repositories are public.** The steps in `docs/SECURITY_ROTATION.md` are the owner's and have not been done.
- Pillow: upgrade when a fixed release appears.
- The PHP example in `docs/crm_inbound_api.md` was not run (no PHP on the test machine). Its test runs where PHP is installed.
- The strict CSP cannot be enforced until inline scripts and handlers have moved to files. Alpine still needs `unsafe-eval`.
- The service worker keeps `/staff/home/` and `/staff/check-in/` for offline check-in, and deletes them at logout.
- Page sizes and speed were not touched (Part 3).

## Part 2: pages change without a reload (24 December 2026)

Links, forms, back and forward replace only the content area. Sidebar, top bar, bottom tabs, dialogs, toasts and the notification poller
stay. HTMX and Alpine only; no framework was added. Without JavaScript every link and form works as before.

### How it works

- **Server:** the same view and the same template answer both ways. `PartialPageMiddleware` (`fieldtrack/partials.py`) sees that the
  content area is asked for, and `c-app-shell` leaves the shell out. No view has to know. These answers are `private, no-store` and
  vary on the HTMX headers. Errors come back as a panel in place; signing in, files and pages with another shell are loaded in full.
- **Browser:** `static/js/navigation.js` is the one path for links, forms and history. It uses HTMX to send and swap, but **not `hx-boost`
  itself**: HTMX 1.9 sends a boosted form even when the page has cancelled it, and it would have sent every `@submit.prevent` form twice.
- **Memory:** visited pages are kept for 30 seconds in memory (12 at most) and dropped by anything that is not a GET. Nothing is written
  to browser storage, and HTMX's own history cache is off. Menu links are fetched after 200 ms of hovering, two at a time, never reports.
- **HTMX settings:** `selfRequestsOnly` on, `allowEval` and `allowScriptTags` off. Only scripts marked `data-ft-page` run in swapped content.
- **Tabs** of an employee and a project load when they are opened and are part of the address (`?tab=`).
- **Answers of views:** `hx()` in `fieldtrack/hx.py` sends a toast, closes a dialog or refreshes a list. It replaced `<script>reload</script>`.

### What still loads in full

`/logout/`, `/login/`, `/admin/`, `/media/`, `/static/`, `/oauth/`; addresses with `/export/`, `/download/` or `/pdf/` or ending in a file
type; `?export=`; links with `download` or `target`; other sites, `tel:`, `mailto:`; anything inside `hx-boost="false"` (creating a backup).

### Writing a page from now on

1. Put scripts in `<script data-ft-page>`. Top level: `var` or `function`, never `let` or `const`, because it runs on every visit.
2. Start with `ftPage.ready(fn)`, not `DOMContentLoaded`. Use `ftPage.on(target, event, fn)`, `ftPage.every(ms, fn)`,
   `ftPage.after(ms, fn)` and `ftPage.leave(fn)`: they are undone when the page is left. For a part with a name of its own:
   `ftPage.register(name, init, destroy)`.
3. Go somewhere with `ftPage.visit(url)`, load again with `ftPage.reload()`. Never `location.href` or `location.reload()`.
4. After an `await`, the person may be on another page. Read the form before it, and check `element.isConnected` after it.
5. An Alpine component declares every property it assigns, and removes in `destroy()` what `init()` added by hand.
6. A list: `<div id="..." data-ft-results>` around the results. Filters, sorting and page numbers then change only that, and the
   address. `data-ft-results="submit"` waits for the button. Lists without the mark swap the whole content area.
7. Ask with `data-confirm="..."` on a form or `hx-confirm`: both open the shared dialog.

`fieldtrack/tests_page_scripts.py` fails when a page breaks rules 1 to 3 or 5.

### Defects found and fixed

- **Two dialogs on one page shared their handlers** (undeclared Alpine properties), so on the CRM lists and the pipeline closing one could
  affect the other, and each visit left listeners behind.
- **A check-in could have been lost** when another page was opened while the connection was failing. The data is now read when the button
  is pressed. If the page is left before the position is known, nothing is sent and the person is told so.
- `my_project_detail.html` ended in the middle of a script: approving a task there never worked.
- The export links of the attendance list ignored the filter just chosen. The CSRF token was put into the address of GET filters.
- The role editor lost changes without asking. The confirm dialog could not be used with the keyboard; dialogs now return the focus.
- "Add Daily Log", "Add Requirement" and the button for material on the project page did nothing.
- 53 pages carried a second command palette; details in the leave table did not open.

### Numbers

Seeded data, development server, median of 5. Full page → content only. Limits: 150 ms and 60 KB.

| Page | KB | KB sent (gzip) | Server ms |
|---|---|---|---|
| `/admin-panel/dashboard/` | 110 → 36 | 21.1 → 6.8 | 43 → 24 |
| `/employees/` | 120 → 46 | 20.2 → 6.5 | 50 → 42 |
| `/admin-panel/attendance/` | 177 → 103 | 23.2 → 9.2 | 80 → 61 |
| `/leave/admin/` | 88 → 14 | 17.3 → 3.4 | 43 → 25 |
| `/payroll/` | 103 → 29 | 18.6 → 4.7 | 41 → 33 |
| `/projects/` | 98 → 24 | 18.2 → 4.3 | 47 → 38 |
| `/projects/tasks/` | 182 → 109 | 26.9 → 13.0 | 75 → 62 |
| `/crm/leads/` | 114 → 40 | 20.5 → 6.3 | 77 → 50 |
| `/crm/pipeline/` | 93 → 19 | 17.6 → 3.6 | 58 → 42 |
| `/audit/trash/` | 86 → 12 | 17.5 → 3.8 | 38 → 33 |
| `/settings/company/` | 87 → 13 | 16.8 → 2.8 | 42 → 34 |
| `/staff/home/` | 68 → 24 | 15.7 → 6.0 | 33 → 27 |
| `/staff/check-in/` | 113 → 69 | 23.8 → 13.6 | 36 → 27 |
| `/staff/my-tasks/` | 65 → 21 | 15.3 → 5.4 | 26 → 19 |

Fifty moves leave the number of listeners and timers unchanged.

### Tests

| | Passed | Skipped | Failed |
|---|---|---|---|
| PostgreSQL 16 | 1054 | 3 | 0 |
| SQLite | 1031 | 24 | 0 |

The full suites ran once, on commit `d782f7d`. The project page was fixed after that; its tests, the navigation and the page script
tests were run again on both databases, together with one new test. The PostgreSQL runs used a second local server of the
same version (16.13) with the same migrations, from another worktree; the server described below was checked afterwards with the
navigation and concurrency tests.

New: `tests_partials`, `tests_page_scripts`, `tests_navigation_browser` (Chromium, 1280 and 390 pixels, light and dark: 24 pages
visited twice, history, scroll, lists, tabs, forms, dialogs, pipeline, quotation, role editor, offline, slow network, no JavaScript).

### Environment

Everything is in the worktree and ignored by git: `.venv/`, and `.devenv/` with PostgreSQL 16 (port 5546), its data, a migrated and a
seeded SQLite file, the Tailwind program and the logs. In Git Bash, from the worktree:

```
. .devenv/env.sh                                       # paths, settings, a random SECRET_KEY kept in .devenv/secret
pg_up                                                  # start PostgreSQL
$PY .devenv/tools/quick.py sqlite 2 fieldtrack.tests_partials    # chosen tests, in 2 processes
$PY .devenv/tools/suite.py pg 3                        # everything on PostgreSQL
$PY .devenv/tools/suite.py sqlite 2                    # everything on SQLite
SQLITE_PATH=$S_WIN/ui.sqlite3 $PY scripts/verify_ui.py # gate before a commit
.devenv/tailwindcss-windows-x64-3.4.13.exe -i static/css/source.css -o static/css/dist/styles.css --minify
pg_ctl -D $S_WIN/pgdata stop                              # only the server; keep the files
```

### Open

- Reports, leave balances and expired data swap the whole content area, because their export links or dialogs belong to the results.
- Status and owner changes outside the pipeline still go through their form or dialog, not through editing in the row.
- Browsers tested: Chromium only. Not tried on a real phone or inside the Android app.
- `scripts/verify_staff_responsive_dashboard.js` failed before this work and still does. Nothing runs it.
- `main` has uncommitted edits by the owner in the sidebar, top bar and project list. Expect conflicts there when merging.

## Part 3: page weight, speed, browser QA (24 December 2026)

### Numbers

Large seeded database on PostgreSQL. `scripts/measure_pages.py` opens every menu page, page 2 of each list and one record of each kind.

| | Before | After | Limit |
|---|---|---|---|
| Pages over a limit (size, queries or time) | 51 of 115 | 2 of 119 | 120 KB, 30 queries, 300 ms (reports 500 ms) |
| Monthly report | 182 KB, 4248 ms | 100 KB, 28 queries, about 500 to 600 ms alone | 500 ms |
| CRM lists, pipeline, CRM reports, time in the database | | 3–35 ms, 30 ms, up to 7 ms | 300 ms |
| Import: check 5,000 rows | about 24 s | about 1 s | |
| Import: save 5,000 leads | one request of about 75 s | about 13 requests of at most 5 s; can be continued for a day | |
| CSV of 50,000 leads | all in memory | first byte after 0.34 s, 8 MB of memory | |

The two pages over the limit are the two views of the monthly report. They are drawn from the whole month of every employee.

Phone (Pixel 7 profile, slow 4G, processor slowed 4 times). **Not Lighthouse**: it is not installed here; the score is worked out from its published curves.

| Page | Largest paint | Blocking time | Score, estimated |
|---|---|---|---|
| Dashboard | 2.3 s | 276 ms | 90 |
| Employees | 2.2 s | 283 ms | 90 |
| Leads | 2.1 s | 181 ms | 95 |
| Sign-in | 1.9 s | | 98 |

### What is new

- **Editing in the row:** owner and status of a lead, owner and next step of a deal, "done" of an activity, status and person of a task,
  approve and reject of leave and expenses, active switch of an employee. Checked for permission, audited, put back when refused.
- **Dashboards** answer from a short cache (`DASHBOARD_CACHE_SECONDS`, 30 by default); long project lists load in parts; charts are drawn when they are scrolled to.
- **Import** goes on by itself in short requests and can be continued after a break. **CSV** exports are streamed, up to 100,000 rows; Excel up to 20,000.
- **Settings → Scheduled Jobs** shows the last run of every job in `docs/scheduling.md`, not only those of the CRM.
- Marking a lead contacted or qualified counts as the first response.

### Defects found and fixed

Most have a test that failed before the fix. Colours, sizes and the calendar were checked in the browser.

- **Chosen filters looked empty.** The shared select forgot its value: the list was filtered but the field said "All", and the next change
  dropped the first filter. The same component is used in edit forms, where the wrong option would have been saved.
- **A failed nightly backup was reported as a success** (exit status 0). It now fails visibly, and there is one daily backup a day.
- **The document expiry job stopped at the first document of an employee without a sign-in,** and repeated its notices and emails.
- **Back after signing out could show a page of the person before.** Pages of signed-in people are now `no-store`. Logout also cleared a cache by an outdated name.
- Text typed by users could end up inside a click handler (script injection). Handlers get their text from the page now.
- Buttons that raised an error or did nothing: suspend and delete dialog of an employee (no protection against a second click), last line
  of a quotation, empty part of a day in the month calendar, row menu on phones, payroll steps that looked like buttons.
- Remove buttons of trusted devices appeared under a mouse only, so never on a phone. Questions before a deletion now name what goes.
- Working days of a branch were lost in reports; the timeline of an employee and a picture without a name crashed; the alert for late projects was wrong.
- `scripts/purge_media_sqlite_history.sh`: its check that the backup lies outside the repository never matched on Windows.
- Phones: controls are at least 44 px to touch. Pale badges, grey text and cards without a dark theme are readable. The assistant's button no longer covers "Save".

### Browser QA

- All 116 pages at 360, 390, 768, 1024 and 1280 px, light and dark at two of them: no script errors, failed requests, sideways scrolling or cut text left.
- Every kind of button on every page pressed at 390 and 1280 px, and every link opened. What was found is in the list above.
- Pixel 7 and iPhone 14 profiles, rotation, an Android web view (no pop-ups, camera and file input, downloads, back), a slow line that breaks, and a second person signing in on the same phone.
- These stay as tests: `tests_quality_browser`, `tests_phone_browser`, `tests_navigation_browser`, `tests_filters` and
  `tests_crm_browser` (lead to deal, lost, refused pipeline move, undo, approval and PDF, copying a role, visible focus).

### Tests and gates

| | Passed | Skipped | Failed |
|---|---|---|---|
| PostgreSQL 16.13 | 1132 | 2 | 0 |
| SQLite | 1113 | 23 | 0 |

PostgreSQL: one run on the last code commit, `242ee59`. SQLite: one run on `63848b6` (1106 passed), plus the 7 new CRM browser tests; after
the last template changes the browser and template tests were run again on SQLite. Skipped tests need the other database.

Also passed: `check --deploy` (0 warnings), `makemigrations --check`, `migrate` from an empty PostgreSQL database and from a seeded older
one, back to the old migrations and forward again without loss, `collectstatic`, `verify_ui.py`, `check_secrets.py`. `pip-audit`: one
finding, Pillow 13.0.0 / CVE-2026-137940; no fixed release existed on 24 December 2026.

### Deploying

1. Do the steps in the box at the top of this file.
2. Back up the database.
3. Environment: nothing new is required. Optional: `TRUSTED_PROXY_NETWORKS`, `CSP_REPORT_ONLY`, `DASHBOARD_CACHE_SECONDS`.
4. `python manage.py migrate`: `accounts.0021` (one column) and `crm.0002` (indexes; writes to leads, contacts, accounts and products wait while they are built).
5. `python manage.py collectstatic --noinput`, then restart all web workers. On cPanel (`passenger_wsgi.py`):
   `mkdir -p tmp && touch tmp/restart.txt`. That file is no longer in git, so deploying the code alone does not restart the app.
6. Scheduler: compare with the crontab in `docs/scheduling.md`. New there: `check_workflow_sla`.
7. Browsers fetch the new files by themselves (service worker cache `fieldtrack-static-v14`).
8. Check: sign in, Settings → Scheduled Jobs, one check-in, one quotation as PDF.

**Going back:** `python manage.py migrate crm 0001`, `python manage.py migrate accounts 0020`, deploy the previous version, `collectstatic`,
restart. No data is lost: the first removes indexes, the second a counter. Do this before the old code is deployed, which does not know the migrations.

### Merging with the owner's local edits

`main` (`fb1693c`) is part of this branch, so the pull request merges without conflicts. The uncommitted edits in the owner's folder were
tried on a copy (committed on `main`, then this branch merged): `source.css`, `sidebar.js`, `sidebar.html`, `sidebar-dropdown.html`,
`sidebar-submenu.html`, `topbar.html` and `project_list.html` merge by themselves. **Only `static/css/dist/styles.css` conflicts.** Take
either version and build it again:

```
tailwindcss -i static/css/source.css -o static/css/dist/styles.css --minify
```

Commit the local edits before pulling. Look at the sidebar and the project list afterwards: both sides changed their spacing.

### Tools and examples

- Ten old check scripts were removed. They compared the exact text of replaced files, and tests cover what they were for. The others run as part of the suite.
- The PHP example in `docs/crm_inbound_api.md` could not be run without PHP. It was replaced by Python; Python, curl and Node examples are run by tests.
- Environment as described under Part 2. In addition: `DATABASE_URL=… python scripts/measure_pages.py --all`.

### Known limits

- Tested in Chromium only. Firefox and WebKit are not installed on the test machine, the iPhone was a profile in Chromium, and the Android app itself was not run.
- The Inter font is 344 KB. Making it smaller needs tools that were not available.
- Holidays are shared by all companies in one installation. That is how it was; it matters only with more than one company.
- Open from Part 1: enforcing the strict CSP, and Pillow. Closed since: editing in the row, page sizes, PHP example, phone checks.
