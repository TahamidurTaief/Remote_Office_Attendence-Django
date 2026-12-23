import os
import json
import shutil
import subprocess
from datetime import date

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.branches.models import Branch
from apps.employees.models import Department, Designation, Employee, EmployeeProfile

User = get_user_model()


class OfflineResilienceAndSettingsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch = Branch.objects.create(name="Offline HQ", latitude=23.81, longitude=90.41, radius_meters=500)
        cls.dept = Department.objects.create(name="Field")
        cls.desig = Designation.objects.create(name="Tech")
        cls.user = User.objects.create_user(email="offline_staff@example.com", password="pass", role="staff")
        cls.master = Employee.objects.create(
            user=cls.user,
            employee_number="OFF-01",
            first_name="Offline",
            last_name="Staff",
            department=cls.dept,
            designation=cls.desig,
            branch=cls.branch,
            joined_date=date(2026, 1, 1),
        )
        cls.profile = EmployeeProfile.objects.create(
            user=cls.user,
            master_employee=cls.master,
            employee_id="OFF-01",
            full_name="Offline Staff",
            department="Field",
            phone="01711112233",
            branch=cls.branch,
            is_active=True,
            joined_date=date(2026, 1, 1),
        )

    def test_1_data_upload_max_memory_size_is_10mb(self):
        self.assertEqual(settings.DATA_UPLOAD_MAX_MEMORY_SIZE, 10 * 1024 * 1024)

    def test_2_sync_engine_chunking_413_retry_and_auth_banner(self):
        sync_path = os.path.join(settings.BASE_DIR, "static", "js", "offline", "sync_engine.js")
        with open(sync_path, encoding="utf-8") as fh:
            src = fh.read()

        self.assertIn("SYNC_CHUNK_SIZE = 5", src)
        self.assertIn("response.status === 413 || response.status === 400", src)
        self.assertIn("sendBatch([singleItem])", src)
        self.assertIn("response.redirected && response.url && response.url.includes('/login')", src)
        self.assertIn("!contentType.includes('application/json')", src)
        self.assertIn("showSyncAuthBanner", src)

    def test_3_sw_caches_staff_shell_network_first_and_never_attendance(self):
        sw_path = os.path.join(settings.BASE_DIR, "static", "js", "sw.js")
        with open(sw_path, encoding="utf-8") as fh:
            src = fh.read()

        self.assertRegex(src, r"const CACHE_NAME = 'fieldtrack-static-v\d+'")
        self.assertIn("'/staff/home/'", src)
        self.assertIn("'/staff/check-in/'", src)
        self.assertIn("url.pathname.startsWith('/attendance/')", src)
        self.assertLess(src.index("OFFLINE_SHELL_PAGES.includes(url.pathname)"), src.index("url.pathname.startsWith('/attendance/')"))

    def test_4_staff_home_renders_cotton_pending_badge_and_sync_auth_banner(self):
        self.client.force_login(self.user)
        resp = self.client.get(reverse("staff:home"))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertIn('id="pending-sync-badge"', html)
        self.assertIn('id="pending-sync-count"', html)
        self.assertIn('id="sync-auth-banner"', html)
        self.assertIn("Please log in again to sync", html)

    def test_5_checkin_and_attendance_card_abort_15s_and_offline_fallback(self):
        self.client.force_login(self.user)
        ci_html = self.client.get(reverse("staff:check_in")).content.decode("utf-8")
        self.assertIn("new AbortController()", ci_html)
        self.assertIn("15000", ci_html)
        self.assertIn("queueCheckInOffline(", ci_html)
        self.assertIn("queueCheckOutOffline(", ci_html)

        card_path = os.path.join(settings.BASE_DIR, "templates", "staff", "partials", "attendance_card.html")
        with open(card_path, encoding="utf-8") as fh:
            card_src = fh.read()
        self.assertIn("new AbortController()", card_src)
        self.assertIn("15000", card_src)
        self.assertIn("queueCardCheckoutOffline(", card_src)
        self.assertNotIn("alert(", card_src)

    def test_6_bulk_sync_accepts_large_payload_over_2_5mb(self):
        self.client.force_login(self.user)
        # >3MB JSON payload containing empty/no-op invalid items rejected gracefully rather than RequestDataTooBig
        pad = "x" * (3 * 1024 * 1024)
        body = json.dumps({"items": [{"uuid": "00000000-0000-0000-0000-000000000001", "action": "unknown", "payload": {"pad": pad}}]})
        self.assertGreater(len(body), 2_500_000)
        resp = self.client.post(reverse("attendance:bulk_sync"), data=body, content_type="application/json")
        self.assertEqual(resp.status_code, 200)

    def test_7_sync_engine_send_batch_status_precedence_and_5xx_backoff(self):
        sync_path = os.path.join(settings.BASE_DIR, "static", "js", "offline", "sync_engine.js")
        with open(sync_path, encoding="utf-8") as fh:
            src = fh.read()

        # Precedence order inside sendBatch: login/401 -> 413/400 -> 5xx -> JSON check
        idx_auth = src.index("isLoginRedirect || response.status === 401")
        idx_rej = src.index("response.status === 413 || response.status === 400")
        idx_5xx = src.index("response.status >= 500")
        idx_json = src.index("!contentType.includes('application/json')")
        self.assertLess(idx_auth, idx_rej)
        self.assertLess(idx_rej, idx_5xx)
        self.assertLess(idx_5xx, idx_json)

        node = shutil.which("node")
        if node:
            js_harness = r"""
const assert = require('assert');
const fs = require('fs');
const vm = require('vm');

const syncSrc = fs.readFileSync(process.argv[1], 'utf8');

function runScenario(responses) {
  const calls = [];
  let authBannerCount = 0;
  let items = [
    { uuid: 'u1', action: 'check_in', module: 'attendance', status: 'pending', retry_count: 0, payload: {} },
    { uuid: 'u2', action: 'check_out', module: 'attendance', status: 'pending', retry_count: 0, payload: {} }
  ];

  const windowObj = {
    addEventListener: () => {},
    dispatchEvent: () => {},
    showSyncAuthBanner: () => { authBannerCount += 1; },
    FieldTrackDB: {
      getPendingSyncItems: async () => items.map(i => ({ ...i })),
      updateSyncItem: async (uuid, patch) => {
        const idx = items.findIndex(i => i.uuid === uuid);
        if (idx >= 0) items[idx] = { ...items[idx], ...patch };
      },
      removeCompletedSyncItems: async () => {
        items = items.filter(i => i.status !== 'synced');
      }
    }
  };
  const sandbox = {
    window: windowObj,
    navigator: { onLine: true },
    localStorage: { getItem: () => null, setItem: () => {} },
    CustomEvent: function (name, opts) { this.name = name; this.detail = opts && opts.detail; },
    document: { querySelector: () => null, addEventListener: () => {} },
    console,
    setInterval: () => 0,
    setTimeout: () => 0,
    fetch: async (url, opts) => {
      calls.push(JSON.parse(opts.body).items.map(x => x.uuid));
      const next = responses.shift();
      if (!next) throw new Error('Unexpected fetch call');
      return {
        ok: next.status >= 200 && next.status < 300,
        status: next.status,
        redirected: Boolean(next.redirected),
        url: next.url || url,
        headers: { get: (k) => (k.toLowerCase() === 'content-type' ? (next.contentType || '') : null) },
        json: async () => {
          if (next.jsonError) throw new Error('invalid json');
          return next.body;
        }
      };
    }
  };
  vm.createContext(sandbox);
  vm.runInContext(syncSrc, sandbox);

  return windowObj.SyncEngine.processQueue().then(() => ({ calls, items, authBannerCount }));
}

(async () => {
  // 1. 413 HTML -> batch_rejected (splits chunk, retries single items, no auth banner)
  const r413 = await runScenario([
    { status: 413, contentType: 'text/html', body: '<html>413 Too Large</html>', jsonError: true },
    { status: 200, contentType: 'application/json', body: { results: [{ uuid: 'u1', status: 'success', data: { session_id: 1 } }] } },
    { status: 413, contentType: 'text/html', body: '<html>413 Too Large</html>', jsonError: true }
  ]);
  assert.strictEqual(r413.authBannerCount, 0);
  assert.deepStrictEqual(r413.calls, [['u1', 'u2'], ['u1'], ['u2']]);
  assert.strictEqual(r413.items.length, 1);
  assert.strictEqual(r413.items[0].uuid, 'u2');
  assert.strictEqual(r413.items[0].retry_count, 1);
  assert.strictEqual(r413.items[0].status, 'pending');

  // 2. 400 HTML -> batch_rejected (splits chunk, no auth banner)
  const r400 = await runScenario([
    { status: 400, contentType: 'text/html', body: '<html>Bad Request</html>', jsonError: true },
    { status: 200, contentType: 'application/json', body: { results: [{ uuid: 'u1', status: 'success', data: { session_id: 2 } }] } },
    { status: 200, contentType: 'application/json', body: { results: [{ uuid: 'u2', status: 'success', data: { session_id: 2 } }] } }
  ]);
  assert.strictEqual(r400.authBannerCount, 0);
  assert.strictEqual(r400.items.length, 0);

  // 3. 502 HTML -> http_error with backoff (retry_count + last_attempt_time set, no auth banner)
  const r502 = await runScenario([
    { status: 502, contentType: 'text/html', body: '<html>Bad Gateway</html>', jsonError: true }
  ]);
  assert.strictEqual(r502.authBannerCount, 0);
  assert.strictEqual(r502.items[0].retry_count, 1);
  assert.strictEqual(r502.items[1].retry_count, 1);
  assert.ok(r502.items[0].last_attempt_time);
  assert.strictEqual(r502.items[0].status, 'pending');

  // 4. 401 JSON -> auth_expired (triggers auth banner, leaves retry_count untouched)
  const r401 = await runScenario([
    { status: 401, contentType: 'application/json', body: { error: 'Unauthorized' } }
  ]);
  assert.strictEqual(r401.authBannerCount, 1);
  assert.strictEqual(r401.items[0].retry_count, 0);

  // 5. Redirect to /login -> auth_expired
  const rRedir = await runScenario([
    { status: 200, redirected: true, url: '/login/?next=/attendance/bulk-sync/', contentType: 'text/html', jsonError: true }
  ]);
  assert.strictEqual(rRedir.authBannerCount, 1);
  assert.strictEqual(rRedir.items[0].retry_count, 0);
})().catch((e) => { console.error(e); process.exit(1); });
"""
            proc = subprocess.run(
                [node, "-e", js_harness, sync_path],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, msg=f"Node JS harness failed:\n{proc.stderr}\n{proc.stdout}")

    def test_8_logout_clears_staff_cache_and_sw_skips_unauthenticated(self):
        self.client.force_login(self.user)
        for url_name in ("staff:home", "staff:check_in"):
            resp = self.client.get(reverse(url_name))
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp["X-FT-Authenticated"], "1")
            html = resp.content.decode("utf-8")
            self.assertIn('<meta name="ft-authenticated" content="1">', html)
            self.assertIn("js/app_shell", html)  # clears the page cache before signing out

        logout_resp = self.client.post(reverse("accounts:logout"))
        self.assertEqual(logout_resp.status_code, 302)
        self.assertEqual(logout_resp["Clear-Site-Data"], '"cache"')
        self.assertEqual(logout_resp.cookies["ft_clear_staff_cache"].value, "1")

        shell_js = os.path.join(settings.BASE_DIR, "static", "js", "app_shell.js")
        with open(shell_js, encoding="utf-8") as script:
            self.assertIn("clearStaffPageCache", script.read())

        login_html = self.client.get(reverse("accounts:login")).content.decode("utf-8")
        self.assertIn("ft_clear_staff_cache", login_html)
        self.assertIn("clearStaffPageCache", login_html)

        sw_path = os.path.join(settings.BASE_DIR, "static", "js", "sw.js")
        db_path = os.path.join(settings.BASE_DIR, "static", "js", "offline", "db.js")
        node = shutil.which("node")
        if node:
            js_harness = r"""
const assert = require('assert');
const fs = require('fs');
const vm = require('vm');

const swSrc = fs.readFileSync(process.argv[1], 'utf8');
const dbSrc = fs.readFileSync(process.argv[2], 'utf8');
// Follow the worker's real cache name so version bumps never invalidate this harness.
const STATIC_CACHE = swSrc.match(/const CACHE_NAME = '([^']+)'/)[1];

function createCacheStorage() {
  const stores = new Map();
  return {
    stores,
    open: async (name) => {
      if (!stores.has(name)) stores.set(name, new Map());
      const m = stores.get(name);
      return {
        put: async (req, res) => {
          const key = typeof req === 'string' ? req : req.url;
          m.set(key, res);
        },
        match: async (req) => {
          const key = typeof req === 'string' ? req : req.url;
          return m.get(key) || (key.startsWith('http') ? m.get(new URL(key).pathname) : undefined);
        },
        delete: async (req) => {
          const key = typeof req === 'string' ? req : req.url;
          let removed = m.delete(key);
          for (const k of Array.from(m.keys())) {
            try {
              if (new URL(k, 'https://example.com').pathname === key) {
                m.delete(k);
                removed = true;
              }
            } catch (e) {}
          }
          return removed;
        }
      };
    },
    delete: async (name) => stores.delete(name),
    keys: async () => Array.from(stores.keys()),
    match: async () => undefined
  };
}

(async () => {
  const cacheStorage = createCacheStorage();
  const listeners = {};
  let nextFetchResponse = null;
  const swSandbox = {
    URL,
    Response: class { constructor(body, init) { this.body = body; this.status = (init && init.status) || 200; } },
    caches: cacheStorage,
    console,
    self: {
      location: { origin: 'https://example.com' },
      skipWaiting: () => {},
      clients: { claim: () => {}, matchAll: async () => [] },
      addEventListener: (evt, fn) => { listeners[evt] = fn; }
    },
    fetch: async () => nextFetchResponse
  };
  vm.createContext(swSandbox);
  vm.runInContext(swSrc, swSandbox);

  async function dispatchFetch(path, resp) {
    nextFetchResponse = resp;
    let responded = null;
    listeners.fetch({
      request: { url: 'https://example.com' + path, method: 'GET' },
      respondWith: (p) => { responded = p; }
    });
    return await responded;
  }

  // 1. Redirected /login response must NOT be cached
  await dispatchFetch('/staff/home/', {
    status: 200, type: 'basic', redirected: true, url: 'https://example.com/login/',
    headers: { get: () => null },
    clone: () => ({ text: async () => '<form id="loginForm"></form>' })
  });
  assert.strictEqual(cacheStorage.stores.has('fieldtrack-staff-shell-v1'), false);

  // 2. 200 response with X-FT-Authenticated: 0 must NOT be cached
  await dispatchFetch('/staff/home/', {
    status: 200, type: 'basic', redirected: false, url: 'https://example.com/staff/home/',
    headers: { get: (k) => (k === 'X-FT-Authenticated' ? '0' : null) },
    clone: () => ({ text: async () => '<meta name="ft-authenticated" content="0">' })
  });
  assert.strictEqual(cacheStorage.stores.has('fieldtrack-staff-shell-v1'), false);

  // 3. 200 response without header and without ft-authenticated meta must NOT be cached
  await dispatchFetch('/staff/check-in/', {
    status: 200, type: 'basic', redirected: false, url: 'https://example.com/staff/check-in/',
    headers: { get: () => null },
    clone: () => ({ text: async () => '<html><body>Guest</body></html>' })
  });
  assert.strictEqual(cacheStorage.stores.has('fieldtrack-staff-shell-v1'), false);

  // 4. Authenticated 200 response IS cached in fieldtrack-staff-shell-v1
  await dispatchFetch('/staff/home/', {
    status: 200, type: 'basic', redirected: false, url: 'https://example.com/staff/home/',
    headers: { get: (k) => (k === 'X-FT-Authenticated' ? '1' : null) },
    clone: () => ({ text: async () => '<meta name="ft-authenticated" content="1">' })
  });
  await dispatchFetch('/staff/check-in/', {
    status: 200, type: 'basic', redirected: false, url: 'https://example.com/staff/check-in/',
    headers: { get: (k) => (k === 'X-FT-Authenticated' ? '1' : null) },
    clone: () => ({ text: async () => '<meta name="ft-authenticated" content="1">' })
  });
  await new Promise((r) => setTimeout(r, 10));
  assert.strictEqual(cacheStorage.stores.get('fieldtrack-staff-shell-v1').size, 2);

  // Also seed legacy static cache entries to verify both caches are cleaned
  const staticCache = await cacheStorage.open(STATIC_CACHE);
  await staticCache.put('https://example.com/staff/home/', { status: 200 });
  await staticCache.put('https://example.com/staff/check-in/', { status: 200 });
  await staticCache.put('https://example.com/static/css/dist/styles.css', { status: 200 });

  // 5. SW CLEAR_STAFF_CACHE message removes staff shell cache and staff URLs from static cache
  let msgWait = null;
  listeners.message({
    data: { type: 'CLEAR_STAFF_CACHE' },
    waitUntil: (p) => { msgWait = p; }
  });
  await msgWait;
  assert.strictEqual(cacheStorage.stores.has('fieldtrack-staff-shell-v1'), false);
  assert.strictEqual(cacheStorage.stores.get(STATIC_CACHE).has('https://example.com/staff/home/'), false);
  assert.strictEqual(cacheStorage.stores.get(STATIC_CACHE).has('https://example.com/staff/check-in/'), false);
  assert.strictEqual(cacheStorage.stores.get(STATIC_CACHE).has('https://example.com/static/css/dist/styles.css'), true);

  // 6. Client clearStaffPageCache() deletes staff cache and posts CLEAR_STAFF_CACHE to SW
  await cacheStorage.open('fieldtrack-staff-shell-v1');
  const posted = [];
  const winObj = { dispatchEvent: () => {} };
  const dbSandbox = {
    window: winObj,
    caches: cacheStorage,
    navigator: {
      serviceWorker: {
        controller: { postMessage: (msg) => posted.push(msg) },
        getRegistration: async () => ({ active: { postMessage: (msg) => posted.push(msg) } })
      }
    },
    document: { addEventListener: () => {} },
    console
  };
  vm.createContext(dbSandbox);
  vm.runInContext(dbSrc, dbSandbox);
  await winObj.clearStaffPageCache();
  assert.strictEqual(cacheStorage.stores.has('fieldtrack-staff-shell-v1'), false);
  assert.strictEqual(JSON.stringify(posted), JSON.stringify([{ type: 'CLEAR_STAFF_CACHE' }, { type: 'CLEAR_STAFF_CACHE' }]));
})().catch((e) => { console.error(e); process.exit(1); });
"""
            proc = subprocess.run(
                [node, "-e", js_harness, sw_path, db_path],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(proc.returncode, 0, msg=f"Node SW harness failed:\n{proc.stderr}\n{proc.stdout}")

    def test_9_test_media_root_isolated_from_repo_media_dir(self):
        import io
        from pathlib import Path
        from unittest.mock import patch
        from django.core.files.uploadedfile import SimpleUploadedFile
        from PIL import Image as PILImage
        from apps.attendance.models import Attendance
        from apps.attendance.transaction_service import AttendanceTransactionService

        repo_media = Path(settings.BASE_DIR, "media").resolve()
        active_media = Path(settings.MEDIA_ROOT).resolve()
        self.assertNotEqual(active_media, repo_media)
        self.assertFalse(active_media.is_relative_to(repo_media))

        buf = io.BytesIO()
        PILImage.new("RGB", (8, 8), color=(0, 128, 255)).save(buf, format="JPEG")
        photo = SimpleUploadedFile("probe.jpg", buf.getvalue(), content_type="image/jpeg")

        with patch("apps.attendance.transaction_service.notify_admins"):
            res = AttendanceTransactionService.check_in(
                self.user,
                {"latitude": 23.81, "longitude": 90.41, "accuracy": 15},
                photo=photo,
                validate_photo=True,
            )
        att = Attendance.objects.get(pk=res["session_id"])
        stored_path = Path(att.photo.path).resolve()
        self.assertTrue(stored_path.is_relative_to(active_media))
        self.assertFalse(stored_path.is_relative_to(repo_media))
        self.assertTrue(stored_path.exists())
