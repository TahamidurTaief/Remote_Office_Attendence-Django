# PART 1 of 3 — Make the test suite green on PostgreSQL + close all security problems
(Target: Claude Code, Opus 5.6. Short, single-run part of a 3-part plan. Do not ask questions; decide, record the decision, continue. Never claim what you did not run.)

## Common rules (same in all 3 parts)
- Work on branch `feat/crm-settings-navigation` (check it out; HEAD was `3f8cdb0`; if earlier parts already added commits, continue from the tip). Read `docs/prompts/crm-module-master-prompt.md` (original product spec, branch `claude/project-thread-2rb2ou`) and, if present, `docs/CRM_RELEASE_NOTES.md` (what earlier parts did).
- Stack fixed: Django 5, django-cotton (never self-closing `<c-x />`), Tailwind, Alpine.js, HTMX, lucide. Tenant isolation + RBAC + audit for any new code.
- Environment: fresh venv outside repo; PostgreSQL 16 on a local port (initdb in /tmp) with `DATABASE_URL`, long random `SECRET_KEY`, `DEBUG=True` for tests, `REQUIRE_POSTGRES_TESTS=1`. Run tests on PostgreSQL AND SQLite. Playwright + Chromium preinstalled (`/opt/pw-browsers/chromium`, `--no-sandbox`). Stop every server/DB you start.
- Before each commit: `python scripts/verify_ui.py` + the tests of what you touched; full suite once at the end of the part. Test-first for defects. Never skip/disable a test to get green (only `skipUnless` for a truly backend-specific test, with a reason). Re-run only failing tests while fixing.
- Small commits, push after each. Commit trailers as given by the harness. Do not rewrite git history. No images/scratch files committed.
- At the end of the part, append a short section to `docs/CRM_RELEASE_NOTES.md` (what changed, numbers, test counts, open items) so the next part can start from it, then push. Final message to user ≤ 150 words.

## Goal of this part
Zero failures/errors on PostgreSQL 16 and SQLite, and every known security problem closed with a test. No UI redesign, no performance work (Part 3), no SPA work (Part 2).

## 1. Baseline
Cherry-pick `claude/pg-test-fixes` (stale PG tests). Run the full suite on both backends (backup tests in their own process; use parallel workers). List every failure/error before changing anything.

## 2. Test failures to resolve at the root
- 4 attendance concurrency tests (`apps/attendance/tests/test_pg_concurrency.py`): payloads lacked `accuracy` while the service now requires positive GPS accuracy → add `"accuracy": 15`. Service locking is correct (verified 5/5 on PG16).
- Attendance PDF test: `employee_id` of 52 chars into varchar(50) (SQLite ignores length). Shorten value; grep all tests/fixtures/seeders for over-length values and other SQLite-only assumptions (case-insensitive LIKE, loose types, GROUP BY leniency, JSON lookups, boolean-as-int).
- Backups: two SQLite-only tests → `skipUnless(connection.vendor == "sqlite")`; add PostgreSQL counterparts for the `pg_dump` path (round trip into scratch DB; clear error + no partial file when pg_dump is missing; no secret in logs).
- `apps/backups/tests_mobile_web_ui.py` 3 tests: `InterfaceError: connection already closed` on PG, also on base `c180257`. Find the real cause (suspect streaming FileResponse close → `request_finished` → connection closed inside TestCase transaction, or code closing the connection). Fix test or code; prove with a real backup download on PG with clean logs.
- Also check: lead→customer conversion, pipeline load-more, and other CRM views on PG (`.distinct()`+`order_by`, Cast/Extract on text, backend-specific lookups).

## 3. Security items (each needs a test or recorded manual check)
1. **Secrets in git history**: committed `.env` (DB URL), `android.keystore`, ~25+ DB copies with probable real staff data (`backups/files/*.sqlite3`, `backups/pre_seed/*`, `db.sqlite3`, `db_old.sqlite3`, `before_seed.sqlite3`). Tree must be clean: untrack `tmp/restart.txt`; `.gitignore` add `tmp/`, `*.sqlite3`, `*.keystore`, `backups/files/`, `backups/pre_seed/`, `.env*` (keep `.env.example`). Do NOT rewrite history. Write `docs/SECURITY_ROTATION.md`: exact exposed items (from `git log --all --diff-filter=A --name-only`), what each exposes, rotation order (DB password, SECRET_KEY + session invalidation, VAPID, AI/Google keys, SMTP, Drive creds, MFA/backup codes review, Android signing keystore: new upload key, re-sign, update assetlinks/fingerprint env), a `git filter-repo` recipe for the owner, re-clone instructions, post-rotation checklist. Add a guard script in `scripts/` (fails on tracked secret/db patterns or high-entropy keys) wired into the gates. Grep the new CRM/Settings code, seeders, docs, logs for secrets.
2. **Pillow CVE-2026-137940** (Pillow 13.0.0): re-check for a fixed release; upgrade + run image tests, or if none: restrict uploads to JPEG/PNG/WebP, set `MAX_IMAGE_PIXELS`, verify + re-encode, size caps, test. Run `pip-audit`, record result.
3. **XSS**: two holes were found (`?tab=` on employee detail; record names on trash page) + five form-value echoes into script. Verify the template-scan test covers `|safe`, `mark_safe`, values inside `<script>`/event attributes/`x-data`/`@click` without `escapejs`/`json_script`. Payload tests (`"><svg onload=…>`, `</script><script>`, `'-alert(1)-'`) on the top 20 echo points. Add CSP in report-only; if Alpine needs unsafe-eval consider the Alpine CSP build — do not silently weaken (note: Part 2 changes how Alpine/HTMX run, keep CSP compatible).
4. **Client IP spoofing**: one shared helper decides client IP; trusts `X-Forwarded-For` only per a trusted-proxy setting; login throttle, password reset, MFA, inbound API, search/export limits all use it. Tests.
5. **Formula injection**: every CSV/XLSX export uses the one sanitiser (leading `= + - @`, tab, CR). Test every export endpoint.
6. **Open redirect** on the re-auth form: only same-host relative `next`. Test.
7. **Permissions matrix**: roles (admin, hr, manager, sales_manager, sales_executive, service_engineer, staff, suspended, other-tenant) × every nav item and every CRM list/detail/export/PDF/media URL; other tenant → 404. Revoked permission takes effect immediately across gunicorn workers (shared cache version key or short TTL; test). 12 formerly unregistered permissions granted only to the right roles; permission bootstrap must not re-grant revoked defaults on deploy.
8. **Inbound API**: replay, skew, bad signature, oversize, wrong content-type, rate limit, CORS only for configured origins, idempotency key, no stack traces, audit entry; docs examples executed verbatim.
9. **Concurrency on PG**: quotation number sequence (50 parallel → unique), parallel inbound leads (no double assignment/deadlock), double-click convert/won/create-project idempotent, double approve.
10. **Backup/restore**: portable round trip incl. CRM on both backends; keep the guard test that fails when a model is neither included nor excluded with reason.
11. **Misc**: notification bell badge not shown for `0`/`"0"`; `check --deploy` 0 warnings; secrets (AI keys, Google service account, SMTP, API keys) encrypted at rest, masked in UI, absent from logs/backups; media access denies unauthenticated and cross-tenant; service worker never caches personal/CRM/payroll/settings pages and logout clears caches.

## Environment note
Write an "Environment" section in the release notes with the exact commands to start the venv and PostgreSQL (persistent folder, not %TEMP%), so Parts 2 and 3 reuse them.

## 4. Done when
Full suite 0 failures/0 errors on PG and SQLite (skips justified); `check --deploy` clean; `makemigrations --check`; `pip-audit` result recorded; guard script green; `docs/SECURITY_ROTATION.md` delivered; release notes section "Part 1" appended; pushed.
