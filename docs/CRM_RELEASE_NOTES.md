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
