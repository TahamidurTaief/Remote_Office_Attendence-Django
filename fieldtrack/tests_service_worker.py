"""What the browser may keep on a shared phone: static files, and the two offline pages until logout."""
import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase

HARNESS = r'''
const fs = require('fs'), vm = require('vm');
const listeners = {}, stores = {};
const open = async (name) => {
  const store = stores[name] = stores[name] || new Map();
  const key = (r) => new URL(typeof r === 'string' ? r : r.url, 'https://erp.test').pathname;
  return { put: async (r, v) => store.set(key(r), v), addAll: async () => {}, match: async (r) => store.get(key(r)), delete: async (r) => store.delete(key(r)) };
};
const caches = { open, keys: async () => Object.keys(stores), delete: async (n) => delete stores[n],
  match: async (r) => { for (const n of Object.keys(stores)) { const v = await (await open(n)).match(r); if (v) return v; } } };
const answer = (url) => ({ status: 200, type: 'basic', redirected: false, url, headers: { get: (h) => h === 'X-FT-Authenticated' ? '1' : null },
  clone() { return this; }, text: async () => '' });
const self = { addEventListener: (n, f) => listeners[n] = f, skipWaiting() {}, location: { origin: 'https://erp.test' }, registration: {},
  clients: { claim: async () => {} } };
vm.runInNewContext(fs.readFileSync(process.argv[2], 'utf8'), { self, caches, URL, console, Promise, Set, Response: class {}, fetch: async (r) => answer(r.url) });
const cached = () => Object.values(stores).flatMap((s) => [...s.keys()]).sort();
(async () => {
  for (const path of JSON.parse(process.argv[3])) for (const mode of ['navigate', 'cors']) {
    const part = path.endsWith('#part');  // asked for by navigation inside the open application
    let result; const request = { url: 'https://erp.test' + path.replace('#part', ''), method: 'GET', mode, headers: new Map(part ? [['HX-Request', 'true']] : []) };
    listeners.fetch({ request, respondWith: (p) => { result = p; }, waitUntil() {} });
    await result; await new Promise((r) => setTimeout(r, 1));
  }
  const before = cached(); let done;
  listeners.message({ data: { type: 'CLEAR_STAFF_CACHE' }, waitUntil: (p) => { done = p; } }); await done;
  console.log(JSON.stringify([before, cached()]));
})();
'''
BUSINESS = ['/', '/crm/', '/crm/leads/', '/crm/leads/?export=csv', '/crm/quotations/3/pdf/', '/payroll/runs/', '/payroll/my-payslips/', '/settings/',
            '/settings/integrations/', '/audit/activity/', '/employees/master/4/', '/media/crm/1/files/a.png', '/media/attendance/photos/a.webp',
            '/media/employees/photos/a.jpg', '/backups/', '/staff/profile/', '/staff/my-tasks/', '/accounts/security/', '/notifications/',
            '/api/crm/inbound/leads/', '/crm/files/1.png', '/admin-panel/dashboard/']


class ServiceWorkerTests(SimpleTestCase):
    @unittest.skipUnless(shutil.which('node'), 'node is not installed')
    def test_a_page_without_its_shell_is_never_kept_for_offline_use(self):
        self.assertEqual(self.kept(['/staff/home/#part', '/staff/check-in/#part', '/crm/#part']), [[], []])

    @unittest.skipUnless(shutil.which('node'), 'node is not installed')
    def test_no_business_page_is_kept_and_logout_removes_the_offline_pages(self):
        before, after = self.kept([*BUSINESS, '/static/js/crm.js', '/staff/home/', '/staff/check-in/'])
        # The two staff pages are kept on purpose: check-in has to open without a network.
        self.assertEqual(before, ['/staff/check-in/', '/staff/home/', '/static/js/crm.js'])
        self.assertEqual(after, ['/static/js/crm.js'])

    def kept(self, paths):
        """What the worker holds after these pages were opened, and what is left after signing out."""
        with tempfile.TemporaryDirectory() as folder:
            script = Path(folder, 'harness.cjs')
            script.write_text(HARNESS, encoding='utf-8')
            done = subprocess.run([shutil.which('node'), str(script), str(Path(settings.BASE_DIR, 'static/js/sw.js')), json.dumps(paths)],
                                  capture_output=True, text=True, encoding='utf-8', timeout=60, stdin=subprocess.DEVNULL)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)


class LogoutTests(TestCase):
    def test_logout_clears_what_the_browser_kept(self):
        self.client.force_login(get_user_model().objects.create_user(email='o@example.test', password='x'))
        response = self.client.post('/logout/')
        self.assertIn('"cache"', response['Clear-Site-Data'])
        self.assertEqual(response.cookies['ft_clear_staff_cache'].value, '1')
        self.assertIn('clearStaffPageCache', self.client.get('/login/').content.decode())

    def test_personal_pages_are_not_stored_by_the_browser_or_a_proxy(self):
        self.client.force_login(get_user_model().objects.create_superuser(email='b@example.test', password='x'))
        for url in ('/crm/', '/crm/leads/', '/settings/', '/payroll/runs/', '/audit/activity/', '/employees/master/', '/admin-panel/dashboard/'):
            with self.subTest(url):
                self.assertIn('private', self.client.get(url).headers.get('Cache-Control', ''))
