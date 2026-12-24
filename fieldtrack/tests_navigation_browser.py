"""Moving through the application in a real browser: the shell stays, everything else is right."""
import os
os.environ['DJANGO_ALLOW_ASYNC_UNSAFE'] = 'true'

import re
import shutil
import tempfile

from django.contrib.auth import BACKEND_SESSION_KEY, HASH_SESSION_KEY, SESSION_KEY
from django.contrib.sessions.backends.db import SessionStore
from django.contrib.staticfiles.testing import StaticLiveServerTestCase
from django.core.cache import cache
from django.core.management import call_command
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import Role, UserSession
from apps.attendance.models import Attendance
from apps.crm.models import Account, Lead, LeadSource
from apps.crm.tests.base import CRMTestCase
from apps.crm.tests.test_pages import Records
from apps.employees.models import EmployeeProfile
from apps.projects.models import Project, ProjectType
from fieldtrack.testing import LiveServerDatabaseMixin, wait_for_server_threads

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None

# Counts what pages leave behind on window and document, and running intervals.
WATCH = """(() => {
  window.__kept = 0; window.__timers = 0;
  for (const target of [window, document]) {
    const add = target.addEventListener.bind(target), remove = target.removeEventListener.bind(target), known = new WeakMap();  // weak: the instrument must not keep pages alive
    target.addEventListener = (name, fn, options) => {
      if (fn && !options?.once) { const key = known.get(fn) || new Set(); if (!key.has(name)) { key.add(name); window.__kept++; } known.set(fn, key); }
      return add(name, fn, options);
    };
    target.removeEventListener = (name, fn, options) => { if (known.get(fn)?.delete(name)) window.__kept--; return remove(name, fn, options); };
  }
  const start = window.setInterval, stop = window.clearInterval, running = new Set();
  window.setInterval = (...all) => { const id = start(...all); running.add(id); window.__timers = running.size; return id; };
  window.clearInterval = (id) => { running.delete(id); window.__timers = running.size; return stop(id); };
})()"""
VISIT = """(url) => new Promise((done) => {
  const seen = (event) => { if (event.target.id === 'ft-main-content') { document.removeEventListener('htmx:afterSettle', seen); setTimeout(done, 60); } };
  document.addEventListener('htmx:afterSettle', seen); ftPage.visit(url); })"""

ADMIN_WALK = ('admin_panel:dashboard', 'employees:employee_list', 'admin_panel:attendance_list', 'admin_panel:reports_daily', 'settings:company', 'settings:security',
              'leave:admin_dashboard', 'payroll:payroll_run_list', 'projects:project_list', 'projects:global_task_list', 'expense:admin_expense_list',
              'crm:lead_list', 'crm:pipeline', 'audit:trash_list', 'admin_panel:role_list')
STAFF_WALK = ('staff:home', 'staff:check_in', 'staff:attendance', 'leave:staff_dashboard', 'staff:my_tasks', 'payroll:my_payslips',
              'staff:field_visit', 'staff:profile', 'accounts:security_settings')


class NavigationTests(LiveServerDatabaseMixin, StaticLiveServerTestCase):
    person = CRMTestCase.__dict__['person']
    line, product, make = CRMTestCase.__dict__['line'], CRMTestCase.product, Records.make

    @classmethod
    def setUpClass(cls):
        if sync_playwright is None:
            raise cls.skipTest(cls(), 'playwright is not installed')
        super().setUpClass()
        cls.media = tempfile.TemporaryDirectory()
        cls.enterClassContext(override_settings(MEDIA_ROOT=cls.media.name, ALLOWED_HOSTS=['*']))
        CRMTestCase.__dict__['setUpTestData'].__func__(cls)
        cls.records = cls.make(cls(), cls.tenant, cls.hvac, cls.seller, cls.engineer)
        source = LeadSource.objects.filter(tenant=cls.tenant).first()
        for number in range(60):
            Lead.objects.create(tenant=cls.tenant, unit=cls.hvac, name=f'Lead {number:02d}', phone=f'+88017000{number:05d}', source=source, owner=cls.seller)
            Account.objects.create(tenant=cls.tenant, name=f'Account {number:02d}')
        cls.playwright = sync_playwright().start()
        cls.browser = cls.playwright.chromium.launch(executable_path=os.getenv('PLAYWRIGHT_CHROME') or shutil.which('google-chrome'), args=['--no-sandbox', '--disable-gpu'])

    def _fixture_teardown(self):
        """One company for the whole class; tearDownClass empties the database."""

    @classmethod
    def tearDownClass(cls):
        try:
            cls.browser.close()
        finally:
            cls.playwright.stop()
        super().tearDownClass()
        wait_for_server_threads()
        call_command('flush', verbosity=0, interactive=False)
        cls.media.cleanup()

    def setUp(self):
        cache.clear()

    def sign_in(self, user, width=1280, dark=False, **options):
        session = SessionStore()
        session.update({SESSION_KEY: str(user.pk), BACKEND_SESSION_KEY: 'django.contrib.auth.backends.ModelBackend', HASH_SESSION_KEY: user.get_session_auth_hash()})
        session.set_expiry(3600)
        session.save()
        UserSession.objects.filter(user=user).delete()
        UserSession.objects.create(user=user, session_key=session.session_key, device_id='t', is_active=True, last_activity=timezone.now(), last_reauth_at=timezone.now())
        type(user).objects.filter(pk=user.pk).update(active_session_key=session.session_key)
        self.context = self.browser.new_context(base_url=self.live_server_url, viewport={'width': width, 'height': 844 if width < 500 else 900}, has_touch=width < 500,
                                                color_scheme='dark' if dark else 'light', service_workers='block', permissions=['geolocation'],
                                                geolocation={'latitude': 23.8, 'longitude': 90.4, 'accuracy': 10}, **options)
        self.addCleanup(self.context.close)
        self.context.add_cookies([{'name': 'sessionid', 'value': session.session_key, 'url': self.live_server_url}])
        self.context.add_init_script(WATCH)
        page = self.context.new_page()
        page.set_default_timeout(20000)
        self.problems = []
        page.on('pageerror', lambda error: self.problems.append(f'script: {error}'))
        page.on('console', lambda note: self.problems.append(f'console: {note.text}') if note.type == 'error' and 'Content Security Policy' not in note.text
                and 'ERR_INTERNET_DISCONNECTED' not in note.text else None)
        page.on('response', lambda answer: self.problems.append(f'{answer.status} {answer.url}') if answer.status >= 400 else None)
        return page

    def open(self, page, name):
        page.goto(reverse(name))
        page.wait_for_function('window.ftNavigation && window.Alpine?.version')
        page.evaluate("document.querySelector('#ft-sidebar').sentinel = document.querySelector('header.ft-topbar').sentinel = 'kept'")

    def assert_kept(self, page, where=''):
        self.assertEqual(page.evaluate("[document.querySelector('#ft-sidebar').sentinel, document.querySelector('header.ft-topbar').sentinel, performance.getEntriesByType('navigation').length]"),
                         ['kept', 'kept', 1], where)

    def walk(self, page, names, bar):
        """Visit all pages twice. The second round must leave nothing behind that the first did not."""
        rounds = []
        for turn in range(2):
            for name in names:
                url = reverse(name)
                with self.subTest(page=name, turn=turn):
                    page.evaluate(VISIT, url)
                    self.assert_kept(page, name)
                    self.assertEqual(page.evaluate('location.pathname'), url)
                    state = page.evaluate('ftNavigation.state')
                    self.assertEqual(page.title(), state['title'])
                    self.assertIn('FieldTrack', page.title())
                    self.assertEqual(page.evaluate("[...document.querySelectorAll('#ft-sidebar-nav [data-key]:has([aria-current=page])')].map((row) => row.dataset.key)"),
                                     [state['nav']['key']] if state['nav']['key'] else [])
                    if bar and state['tab']:
                        self.assertEqual(page.evaluate("document.querySelector('#ft-mobile-bottom-nav [aria-current=page]').dataset.tab"), state['tab'])
                    problems, self.problems[:] = list(self.problems), []
                    self.assertEqual(problems, [])
            page.evaluate(VISIT, reverse(names[0]) + '?round=end')
            page.wait_for_timeout(300)
            rounds.append(page.evaluate('[window.__kept, window.__timers, ftPage.open]'))
        self.assertEqual(rounds[0], rounds[1], 'listeners, intervals or page scopes were left behind')

    def test_admin_walk_wide_and_dark(self):
        page = self.sign_in(self.boss, dark=True)
        self.open(page, ADMIN_WALK[0])
        self.walk(page, ADMIN_WALK, bar=False)

    def test_admin_walk_on_a_phone(self):
        page = self.sign_in(self.boss, width=390)
        self.open(page, ADMIN_WALK[0])
        self.walk(page, ADMIN_WALK, bar=False)

    def test_staff_walk_on_a_phone(self):
        page = self.sign_in(self.staff.user, width=390, dark=True)
        self.open(page, STAFF_WALK[0])
        self.walk(page, STAFF_WALK, bar=True)

    def test_staff_walk_wide(self):
        page = self.sign_in(self.staff.user)
        self.open(page, STAFF_WALK[0])
        self.walk(page, STAFF_WALK, bar=True)

    def test_clicks_back_forward_and_scroll(self):
        page = self.sign_in(self.boss)
        self.open(page, 'crm:lead_list')
        page.evaluate('window.scrollTo(0, 400)')
        page.locator('#crm-list a[href*="/crm/leads/"]').nth(8).click()
        page.wait_for_url(re.compile(r'/crm/leads/\d+/'))
        detail = page.url
        self.assertIn('Leads', page.locator('#ft-sidebar-nav [aria-current=page]').inner_text())
        self.assertEqual(page.evaluate('[scrollY, document.activeElement.id]'), [0, 'ft-main-content'])
        self.assertEqual(page.locator('#ft-announcer').text_content(), page.evaluate('ftNavigation.state.heading'))
        page.go_back()
        page.wait_for_function('document.querySelector("#crm-list") && scrollY > 390')
        page.go_forward()
        page.wait_for_url(detail)
        page.wait_for_function('!document.querySelector("#crm-list")')
        self.assert_kept(page)
        page.reload()
        self.assertEqual(page.url, detail)
        self.assertEqual(page.locator('#ft-sidebar').count(), 1)
        self.assertEqual(self.problems, [])

    def test_double_click_moves_once(self):
        page = self.sign_in(self.boss)
        self.open(page, 'crm:overview')
        before = page.evaluate('history.length')
        sent = []
        page.on('request', lambda request: sent.append(request.url) if request.url.endswith('/crm/accounts/') else None)
        page.locator('#ft-sidebar-nav a[href="/crm/accounts/"]').dblclick()
        page.wait_for_url(re.compile('/crm/accounts/$'))
        page.wait_for_timeout(300)
        self.assertEqual(page.evaluate('history.length'), before + 1)
        self.assertLessEqual(len(sent), 1)

    def test_lists_change_in_place(self):
        page = self.sign_in(self.boss)
        self.open(page, 'projects:project_list')
        field = page.locator('#ft-main-content input[name=search]')
        field.evaluate('(item) => { item.sentinel = 1; }')
        field.press_sequentially('nothing like this', delay=15)
        page.wait_for_url(re.compile('search=nothing'))
        page.get_by_text('No Projects Found').wait_for()
        self.assertEqual(page.evaluate('[document.activeElement.sentinel, document.activeElement.value, history.state.index]'), [1, 'nothing like this', 0])
        self.assertNotIn('csrf', page.url)
        page.reload()
        self.assertEqual(page.locator('#ft-main-content input[name=search]').input_value(), 'nothing like this')
        page.evaluate(VISIT, '/crm/leads/')
        page.locator('#crm-list a[href*="page=2"]').first.click()
        page.wait_for_url(re.compile('page=2'))
        page.go_back()
        page.wait_for_url(re.compile('/crm/leads/$'))
        self.assertEqual(self.problems, [])

    def test_tabs_load_when_opened_and_are_part_of_the_address(self):
        page = self.sign_in(self.boss)
        self.open(page, 'employees:employee_list')
        url = reverse('employees:master_detail', args=[self.seller.pk])
        page.evaluate(VISIT, url)
        self.assertEqual(page.locator('#tab-documents .ft-skeleton, #tab-documents [class*=skeleton]').count() > 0, True)
        with page.expect_response(re.compile('tab=documents')):
            page.get_by_role('button', name='Documents').first.click()
        page.wait_for_function("!document.querySelector('#tab-documents [class*=skeleton]')")
        self.assertTrue(page.url.endswith('?tab=documents'))
        page.reload()
        self.assertTrue(page.locator('#tab-documents').is_visible())
        self.assertEqual(self.problems, [])

    def test_a_deal_is_dragged_to_another_stage_after_navigation(self):
        page = self.sign_in(self.boss)
        self.open(page, 'crm:lead_list')
        deal = self.records['opportunity']
        for _ in range(2):  # the second visit must not send twice
            page.evaluate(VISIT, reverse('crm:pipeline'))
            page.evaluate(VISIT, reverse('crm:lead_list'))
        page.evaluate(VISIT, reverse('crm:pipeline'))
        sent = []
        page.on('request', lambda request: sent.append(request.url) if request.method == 'POST' else None)
        goal = deal.unit.stages.exclude(pk=deal.stage_id).filter(is_won=False, is_lost=False).first()
        with page.expect_response(lambda answer: answer.request.method == 'POST'):
            page.locator(f'[data-deal="{deal.pk}"]').drag_to(page.locator(f'[data-stage="{goal.pk}"]'))
        page.get_by_text('Deal moved.').first.wait_for()
        self.assertEqual(page.locator(f'[data-stage="{goal.pk}"] [data-deal="{deal.pk}"]').count(), 1)
        self.assertEqual(len(sent), 1)
        deal.refresh_from_db()
        self.assertEqual(deal.stage_id, goal.pk)
        self.assert_kept(page)
        self.assertEqual(self.problems, [])

    def test_quotation_lines_work_after_navigation(self):
        page = self.sign_in(self.boss)
        self.open(page, 'crm:lead_list')
        page.evaluate(VISIT, reverse('crm:quotation_edit', args=[self.records['quotation'].pk]))
        lines = page.locator('input[name$="-description"]')
        count = lines.count()
        page.get_by_role('button', name='Add line').click()
        self.assertEqual(lines.count(), count + 1)
        self.assertEqual(page.locator('input[name="lines-TOTAL_FORMS"]').input_value(), str(count + 1))
        page.locator(f'button[aria-label="Remove line {count + 1}"]').click()
        self.assertEqual(lines.count(), count)
        self.assert_kept(page)
        self.assertEqual(self.problems, [])

    def test_role_editor_asks_before_changes_are_lost(self):
        role = Role.objects.create(name="Shift lead", code="shift_lead_nav")
        page = self.sign_in(self.boss)
        self.open(page, 'admin_panel:role_list')
        page.evaluate(VISIT, reverse('admin_panel:role_matrix', args=[role.pk]))
        page.locator('#ft-main-content input[type=checkbox]:enabled').first.dispatch_event('click')
        page.wait_for_function("document.getElementById('matrix-status-announcer').textContent.includes('unsaved')")
        page.evaluate("ftNavigation.visit('/crm/leads/')")
        page.get_by_text('The permissions you changed are not saved.').wait_for()
        page.keyboard.press('Escape')
        self.assertIn('/matrix/', page.url)
        page.evaluate("ftNavigation.visit('/crm/leads/')")
        page.get_by_role('button', name='Confirm').click()
        page.wait_for_url(re.compile('/crm/leads/$'))
        self.assert_kept(page)
        self.assertEqual(self.problems, [])

    def test_attendance_filter_keeps_the_export_links_right_and_delete_asks_first(self):
        record = Attendance.objects.create(employee=EmployeeProfile.objects.get(user=self.staff.user), date=timezone.localdate(), check_in_time=timezone.now(), status='on_time')
        page = self.sign_in(self.boss)
        self.open(page, 'admin_panel:attendance_list')
        page.on('dialog', lambda dialog: self.problems.append('browser dialog') or dialog.dismiss())
        select = page.locator('#ft-main-content form select').first
        name, value = select.evaluate("(item) => { const other = [...item.options].find((option) => option.value); item.value = other.value; item.dispatchEvent(new Event('change', { bubbles: true })); return [item.name, other.value]; }")
        page.wait_for_url(lambda url: f'{name}=' in url)
        page.wait_for_function("(name) => document.querySelector('#attendance-export a').href.includes(name + '=')", arg=name)
        self.assertTrue(value)
        page.evaluate(VISIT, reverse('admin_panel:attendance_list'))
        page.locator(f'[hx-post="{reverse("admin_panel:attendance_delete", args=[record.pk])}"]').first.click()
        page.get_by_text('delete this attendance record?').wait_for()
        page.wait_for_function("document.activeElement.textContent === 'Cancel'")
        page.keyboard.press('Tab')
        self.assertEqual(page.evaluate('document.activeElement.textContent'), 'Confirm')
        page.keyboard.press('Escape')
        page.get_by_text('delete this attendance record?').wait_for(state='hidden')
        self.assertIn('attendance', page.evaluate("document.activeElement.getAttribute('hx-post')"))
        page.locator(f'[hx-post="{reverse("admin_panel:attendance_delete", args=[record.pk])}"]').first.click()
        self.assertTrue(Attendance.objects.filter(pk=record.pk).exists())
        with page.expect_response(re.compile('delete')):
            page.get_by_role('button', name='Confirm').click()
        page.wait_for_function("(url) => !document.querySelector(`[hx-post='${url}']`)", arg=reverse('admin_panel:attendance_delete', args=[record.pk]))
        self.assertEqual(self.problems, [])

    def test_a_punch_is_kept_when_another_page_is_opened_on_a_weak_connection(self):
        page = self.sign_in(self.staff.user, width=390)
        self.open(page, 'staff:home')
        held = []
        page.route('**/attendance/check-in/', lambda route: held.append(route))
        page.route('https://nominatim.openstreetmap.org/**', lambda route: route.fulfill(json={'display_name': 'Mirpur Road'}))
        page.evaluate(VISIT, reverse('staff:check_in'))
        page.wait_for_function("document.getElementById('id_address').value === 'Mirpur Road'")
        page.evaluate("photoRequired = false; checkEligibility(); window.stored = []; window.queueOfflineAction = async (item) => { stored.push(item); }; void submitCheckIn()")
        page.wait_for_function("document.getElementById('submit-action-btn').textContent.includes('Checking in')")
        page.evaluate(VISIT, reverse('staff:attendance'))
        held[0].abort()
        page.wait_for_function('stored.length === 1')
        self.assertEqual(page.evaluate('[stored[0].action, stored[0].address]'), ['check_in', 'Mirpur Road'])
        page.wait_for_timeout(1300)
        self.assertEqual(page.evaluate('location.pathname'), reverse('staff:attendance'))
        self.assertEqual([item for item in self.problems if item.startswith('script')], [])

    def test_project_tabs_are_in_the_address_and_their_buttons_work(self):
        project = Project.objects.create(name='Tower', project_type=ProjectType.objects.create(name='HVAC nav'), start_date=timezone.localdate(), created_by=self.boss, **({'tenant': self.tenant} if hasattr(Project, 'tenant') else {}))
        page = self.sign_in(self.boss)
        self.open(page, 'projects:project_list')
        page.evaluate(VISIT, reverse('projects:project_detail', args=[project.pk]))
        for tab, dialog in (('logs', 'add-log-modal'), ('manpower', 'add-manpower-modal'), ('materials', 'add-material-modal')):
            with self.subTest(tab=tab):
                with page.expect_response(re.compile(f'/{tab}/')):
                    page.locator(f'button[hx-target="#tab-{tab}-content"]').click()
                page.wait_for_url(re.compile(f'tab={tab}'))
                page.locator(f"""button[\\@click*="{dialog}"]""").first.click()
                page.locator(f'#modal-{dialog} [role=dialog]').wait_for(timeout=5000)
                page.keyboard.press('Escape')
                page.locator(f'#modal-{dialog} [role=dialog]').wait_for(state='hidden')
        with page.expect_response(re.compile('/materials/')):
            page.reload()
        self.assertTrue(page.locator('#tab-materials-content').is_visible())
        self.assertEqual(self.problems, [])

    def test_forms_errors_unsaved_text_and_dialogs(self):
        page = self.sign_in(self.boss)
        self.open(page, 'crm:account_add')
        name, phone = (page.locator(f'#ft-main-content input[name={field}]') for field in ('name', 'phone'))
        phone.fill('123')
        page.locator('#ft-main-content form button[type=submit]').last.click()
        page.wait_for_function('document.activeElement.getAttribute("aria-invalid") === "true"')
        self.assertEqual(phone.input_value(), '123')
        self.problems.clear()  # the answer with the errors is a 422
        name.fill('Typed and not saved')
        page.locator('#ft-sidebar-nav a[href="/crm/"]').click()
        page.get_by_text('What you typed is not saved').wait_for()
        self.assertTrue(page.url.endswith('/crm/accounts/new/'))
        page.get_by_role('button', name='Cancel').first.click()
        phone.fill('01711223344')
        page.locator('#ft-main-content form button[type=submit]').last.click()
        page.wait_for_url(re.compile(r'/crm/accounts/\d+/'))
        page.wait_for_function('document.title.includes("Typed and not saved")')
        page.evaluate("window.dispatchEvent(new CustomEvent('open-modal', { detail: { id: 'delete' } }))")
        page.locator('#modal-delete button[type=submit]').click()
        page.wait_for_url(re.compile('/crm/accounts/$'))
        page.get_by_text('is in the trash').first.wait_for()
        page.evaluate(VISIT, reverse('audit:trash_list'))
        page.get_by_role('button', name='Empty').click()  # a form with data-confirm: asked in our own dialog
        page.get_by_text('Empty the whole trash for good?').wait_for()
        page.get_by_role('button', name='Confirm').click()
        page.wait_for_function("!document.querySelector('#ft-main-content').innerText.includes('Typed and not saved')")
        self.assert_kept(page)
        self.assertEqual(self.problems, [])

    def test_errors_offline_and_an_ended_session(self):
        page = self.sign_in(self.boss)
        self.open(page, 'crm:lead_list')
        page.evaluate(VISIT, '/crm/leads/999999/')
        page.locator('#ft-main-content').get_by_text('Not found').wait_for()
        self.assert_kept(page)
        page.locator('#ft-main-content').get_by_role('link', name='Home').click()
        page.wait_for_function("document.title.includes('Dashboard')")
        self.assert_kept(page)
        self.context.set_offline(True)
        address = page.url
        page.locator('#ft-sidebar-nav a[href="/crm/contacts/"]').dispatch_event('click')
        page.get_by_text('You are offline. This page stays open.').wait_for()
        self.assertEqual(page.url, address)
        self.context.set_offline(False)
        page.route('**/notifications/feed/**', lambda route: route.abort())  # it would notice first and sign out in its own way
        page.evaluate(VISIT, reverse('crm:lead_list'))  # nothing on this page asks the server by itself
        self.context.clear_cookies()
        page.evaluate("ftPage.visit('/crm/contacts/')")
        page.wait_for_url(re.compile(r'/login/\?next=/crm/contacts/'))
        self.assertEqual(page.locator('#ft-sidebar').count(), 0)

    def test_a_slow_page_shows_progress_and_never_a_blank_screen(self):
        page = self.sign_in(self.boss, width=390)
        self.open(page, 'crm:overview')
        page.route('**/crm/products/', lambda route: (page.wait_for_timeout(900), route.continue_()))
        page.evaluate("ftPage.visit('/crm/products/')")
        page.wait_for_selector('#ft-progress.is-on', state='attached')
        page.wait_for_selector('#ft-nav-skeleton:not(.hidden)')
        self.assertGreater(page.evaluate("document.querySelector('#ft-main-content').innerText.length"), 50)
        page.wait_for_url(re.compile('/crm/products/$'))
        page.wait_for_selector('#ft-nav-skeleton', state='hidden')
        page.wait_for_selector('#ft-progress:not(.is-on)', state='attached')

    def test_phone_drawer_tab_bar_and_back_button(self):
        page = self.sign_in(self.staff.user, width=390)
        self.open(page, 'staff:home')
        entries = page.evaluate('history.length')
        for tab in ('attendance', 'tasks', 'profile', 'home'):
            page.locator(f'#ft-mobile-bottom-nav [data-tab={tab}]').click()
            page.wait_for_function('(tab) => ftNavigation.state.tab === tab', arg=tab)
        self.assertEqual(page.evaluate('history.length'), entries, 'tabs replace, they do not pile up')
        page.locator('#ft-mobile-app-header [aria-label=Menu]').click()
        page.locator('#ft-sidebar-aside.mobile-open a[href="/staff/check-in/"]').click()
        page.wait_for_url(re.compile('/staff/check-in/'))
        page.wait_for_function("!document.querySelector('#ft-sidebar-aside').classList.contains('mobile-open')")
        page.locator('#ft-mobile-app-header [aria-label=Back]').click()
        page.wait_for_url(re.compile('/staff/home/'))
        self.assert_kept(page)

    def test_fifty_moves_do_not_grow_the_page(self):
        page = self.sign_in(self.boss)
        self.open(page, 'crm:overview')
        measure = self.context.new_cdp_session(page)

        def nodes():
            measure.send('HeapProfiler.collectGarbage')
            return measure.send('Memory.getDOMCounters')
        for url in ('/crm/leads/', '/crm/pipeline/', '/crm/accounts/', '/projects/', '/crm/'):
            page.evaluate(VISIT, url)
        before = nodes()
        for _ in range(10):
            for url in ('/crm/leads/', '/crm/pipeline/', '/crm/accounts/', '/projects/', '/crm/'):
                page.evaluate(VISIT, url)
        after = nodes()
        self.assertEqual(after['documents'], before['documents'])
        # The page left last may still be held. Fifty kept pages would be 65,000 nodes more.
        self.assertLess(after['nodes'], before['nodes'] + 6000, (before, after))
        self.assertLess(after['jsEventListeners'], before['jsEventListeners'] * 1.25 + 50, (before, after))

    def test_works_without_javascript(self):
        page = self.sign_in(self.boss, java_script_enabled=False)
        page.goto('/crm/leads/')
        page.locator('#crm-list a[href*="page=2"]').first.click()
        self.assertIn('page=2', page.url)
        page.locator('#crm-list a[href*="/crm/leads/"]').first.click()
        self.assertRegex(page.url, r'/crm/leads/\d+/')
        self.assertEqual(page.locator('#ft-main-content').count(), 1)
