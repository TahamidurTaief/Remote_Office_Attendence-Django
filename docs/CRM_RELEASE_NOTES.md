# CRM release notes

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
