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
from apps.crm.models import Account, Lead, LeadSource, UnitMember
from apps.crm.tests.base import CRMTestCase
from apps.crm.tests.test_pages import Records
from apps.employees.models import EmployeeProfile
from apps.leave.models import LeaveRequest, LeaveType
from apps.projects.models import Project, ProjectTask, ProjectType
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


class BrowserTests(LiveServerDatabaseMixin, StaticLiveServerTestCase):
    """One company, one browser and ways to sign in. No tests here: tests_phone_browser.py uses it as well."""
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

    def session_for(self, user):
        session = SessionStore()
        session.update({SESSION_KEY: str(user.pk), BACKEND_SESSION_KEY: 'django.contrib.auth.backends.ModelBackend', HASH_SESSION_KEY: user.get_session_auth_hash()})
        session.set_expiry(3600)
        session.save()
        UserSession.objects.filter(user=user).delete()
        UserSession.objects.create(user=user, session_key=session.session_key, device_id='t', is_active=True, last_activity=timezone.now(), last_reauth_at=timezone.now())
        type(user).objects.filter(pk=user.pk).update(active_session_key=session.session_key)
        return session.session_key

    def sign_in(self, user, width=1280, dark=False, **options):
        key = self.session_for(user)
        self.context = self.browser.new_context(**{
            'base_url': self.live_server_url, 'viewport': {'width': width, 'height': 844 if width < 500 else 900}, 'has_touch': width < 500,
            'color_scheme': 'dark' if dark else 'light', 'service_workers': 'block', 'permissions': ['geolocation'],
            'geolocation': {'latitude': 23.8, 'longitude': 90.4, 'accuracy': 10}, **options})
        self.addCleanup(self.context.close)
        self.context.add_cookies([{'name': 'sessionid', 'value': key, 'url': self.live_server_url}])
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


class NavigationTests(BrowserTests):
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

    def test_narrow_sidebar_is_kept_and_opens_menus_beside_it(self):
        page = self.sign_in(self.boss)
        self.open(page, 'employees:employee_list')
        left = "document.querySelector('#ft-main-area').getBoundingClientRect().left"
        page.keyboard.press('Control+b')
        page.wait_for_function(f"{left} === 64 && document.querySelector('#ft-sidebar-aside').offsetWidth === 64")
        page.reload()
        self.assertEqual(page.evaluate(left), 64)
        page.locator('[data-nav-group=finance] > button').click()
        page.locator('#submenu-finance a[href="/payroll/my-payslips/"]').click()
        page.wait_for_url(re.compile('/payroll/my-payslips/$'))
        page.wait_for_function("!document.querySelector('.is-flyout')")
        page.keyboard.press('Control+b')
        page.wait_for_function(f"{left} === 268")
        self.assertEqual(self.problems, [])

    def test_menu_search_opens_the_first_page_it_finds(self):
        page = self.sign_in(self.boss)
        self.open(page, 'employees:employee_list')
        search = page.locator('#ft-sidebar input[type=search]')
        search.fill('trash')
        self.assertEqual(page.locator('#ft-sidebar-nav a:visible').evaluate_all('(links) => links.map((link) => link.pathname)'), [reverse('audit:trash_list')])
        search.fill('no such page')
        page.get_by_text('No page matches').wait_for()
        search.fill('trash')
        search.press('Enter')
        page.wait_for_url(re.compile('/trash/$'))
        self.assertEqual(search.input_value(), '')

    def test_closed_drawer_is_out_of_reach_of_the_keyboard(self):
        page = self.sign_in(self.boss, width=390)
        self.open(page, 'admin_panel:dashboard')
        seen = "getComputedStyle(document.querySelector('#ft-sidebar-aside')).visibility"
        self.assertEqual(page.evaluate(seen), 'hidden')
        page.locator('#ft-mobile-app-header [aria-label=Menu]').click()
        self.assertEqual(page.evaluate(seen), 'visible')
        page.keyboard.press('Escape')
        page.wait_for_function(f"{seen} === 'hidden'")

    def test_dashboard_cards_refresh_more_than_once(self):
        page = self.sign_in(self.boss)
        self.open(page, 'admin_panel:dashboard')
        for _ in range(2):
            with page.expect_response(lambda answer: 'widget=hr_headcount' in answer.url):
                page.locator('#widget-hr-headcount [aria-label=Refresh]').click()
            page.locator('#widget-hr-headcount [aria-label=Refresh] svg').wait_for()
        self.assertEqual(page.locator('#widget-hr-headcount .ft-card').count(), 1)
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

    def test_a_change_in_a_row_shows_at_once_and_goes_back_when_it_is_refused(self):
        page = self.sign_in(self.boss)
        lead = Lead.objects.create(tenant=self.tenant, unit=self.hvac, name='Inline Lead', phone='+8801999999999', owner=self.seller)
        UnitMember.objects.get_or_create(tenant=self.tenant, unit=self.hvac, employee=self.colleague)
        self.open(page, 'crm:lead_list')
        page.evaluate("document.querySelector('#crm-list table').sentinel = 1")
        status = page.locator(f'#lead-status-{lead.pk}')
        status.select_option('contacted')
        page.get_by_role('status').filter(has_text='contacted').first.wait_for()
        lead.refresh_from_db()
        self.assertEqual(lead.status, 'contacted')
        self.assertEqual(page.evaluate("document.querySelector('#crm-list table').sentinel"), 1)  # only the row was swapped
        owner = page.locator(f'#lead-owner-{lead.pk}')
        self.assertEqual(owner.locator('option').count(), 1)  # the people are listed once per page, not once per row
        owner.focus()
        self.assertGreater(owner.locator('option').count(), 1)
        owner.select_option(str(self.colleague.pk))
        page.wait_for_function(f"document.querySelector('#lead-owner-{lead.pk}').selectedOptions[0].defaultSelected && document.querySelector('#lead-owner-{lead.pk}').value === '{self.colleague.pk}'")
        # Somebody else closed it meanwhile: the server refuses.
        Lead.objects.filter(pk=lead.pk).update(status='lost')
        page.wait_for_timeout(100)  # htmx listens to the new row 20 ms after the swap
        status.select_option('qualified')
        page.wait_for_function(f"document.querySelector('#lead-status-{lead.pk}').value === 'contacted'")
        self.assertTrue(any('422' in item for item in self.problems))
        self.problems.clear()
        Lead.objects.filter(pk=lead.pk).update(status='contacted')
        self.context.set_offline(True)
        status.select_option('new')
        page.wait_for_function(f"document.querySelector('#lead-status-{lead.pk}').value === 'contacted'")
        self.context.set_offline(False)
        Lead.objects.filter(pk=lead.pk).update(is_trashed=True)
        self.assertEqual([item for item in self.problems if 'htmx' not in item.lower() and 'sendError' not in item], [])

    def test_the_switch_of_an_employee_asks_first(self):
        page = self.sign_in(self.boss)
        self.open(page, 'employees:employee_list')
        switch = page.locator(f'#employee-row-{self.outsider.pk} [role=switch]')
        switch.click()
        dialog = page.get_by_role('alertdialog').filter(has_text='inactive')
        dialog.wait_for()
        page.keyboard.press('Escape')
        dialog.wait_for(state='hidden')
        self.assertEqual(switch.get_attribute('aria-checked'), 'true')
        switch.click()
        dialog.wait_for()
        dialog.locator('button').last.click()
        page.locator(f'#employee-row-{self.outsider.pk} [role=switch][aria-checked=false]').wait_for()
        switch.click()  # switching on needs no question
        page.locator(f'#employee-row-{self.outsider.pk} [role=switch][aria-checked=true]').wait_for()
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
        page.get_by_text('Delete the attendance of ').wait_for()
        page.wait_for_function("document.activeElement.textContent === 'Cancel'")
        page.keyboard.press('Tab')
        self.assertEqual(page.evaluate('document.activeElement.textContent'), 'Confirm')
        page.keyboard.press('Escape')
        page.get_by_text('Delete the attendance of ').wait_for(state='hidden')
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

    def long_project(self):
        people = list(EmployeeProfile.objects.order_by('pk')[:4])
        today = timezone.localdate()
        project = Project.objects.create(name='Long tower', project_type=ProjectType.objects.get_or_create(name='HVAC nav')[0], start_date=today, created_by=self.boss)
        ProjectTask.objects.bulk_create(ProjectTask(project=project, order=n, activity=f'Step {n}', responsible_person=people[n % 4], planned_start=today,
                                                    planned_finish=today + timezone.timedelta(days=5), status='Completed' if n > 48 else 'Not Started') for n in range(1, 51))
        return project

    def test_tasks_and_dialogs_of_a_project_come_when_they_are_needed(self):
        project = self.long_project()
        page = self.sign_in(self.boss)
        self.open(page, 'projects:project_list')
        page.evaluate(VISIT, reverse('projects:project_detail', args=[project.pk]))
        rows = page.locator('tr[id^=task-row-]:visible')
        self.assertEqual(page.locator('tr[id^=task-row-]').count(), 12)
        page.locator('button', has_text='Add Task').first.click()
        dialog = page.locator('#modal-add-task-modal [role=dialog]')
        dialog.wait_for()
        dialog.locator('.ft-pick').first.click()
        dialog.locator('button:visible', has_text='Sumon').first.wait_for()  # the people were copied from the page
        page.keyboard.press('Escape')
        page.locator('#modal-add-task-modal [x-ref=close], #modal-add-task-modal button[aria-label="Close modal"]').first.click()
        dialog.wait_for(state='hidden')
        # A filter that hides every row shown so far brings the others.
        page.locator('button[\\@click*="statusFilter = \'Completed\'"]').click()
        page.wait_for_function("[...document.querySelectorAll('tr[id^=task-row-]')].filter((row) => row.offsetParent).length === 2")
        self.assertEqual(sorted(rows.locator('b').all_inner_texts()), ['Step 49', 'Step 50'])
        status = rows.first.locator('select[name=status]')
        status.focus()
        self.assertEqual(status.locator('option').count(), 5)
        with page.expect_response(re.compile('/update-status/')) as answer:
            status.select_option('In Progress')
        self.assertTrue(answer.value.ok)
        page.wait_for_function("[...document.querySelectorAll('tr[id^=task-row-]')].filter((row) => row.offsetParent).length === 1")
        rows.first.locator('button[title="View Details"]').click()
        page.locator('#drawer-task-detail-drawer').get_by_text('Step 50').first.wait_for()
        page.keyboard.press('Escape')
        self.assertEqual(self.problems, [])

    def test_the_chart_draws_every_task(self):
        project = self.long_project()
        page = self.sign_in(self.boss)
        self.open(page, 'projects:project_list')
        page.evaluate(VISIT, reverse('projects:project_gantt', args=[project.pk]))
        found = page.evaluate("""() => { const chart = Alpine.$data(document.querySelector('[x-data="ganttChart()"]'));
            return { all: chart.allTasks.length, month: chart.filteredMonthlyTasks[0], plan: { ...chart.plannerTasks[0], cells: chart.plannerTasks[0].cells.slice(0, 7) }, first: chart.allTasks[0] }; }""")
        today = timezone.localdate().isoformat()
        self.assertEqual((found['all'], found['month']['activity'], found['month']['phase'], found['plan']['activity'], found['plan']['plan_start']), (50, 'Step 1', 'Project Schedule', 'Step 1', today))
        self.assertEqual((found['plan']['cells'], found['plan']['actual_start'], found['plan']['progress_percent']), (['plan'] * 6, '—', 0))
        self.assertEqual((found['first']['left_pct'], found['first']['effective_status'], found['first']['dependencies'], found['first']['is_delayed']), (0, 'Not Started', [], False))
        self.assertEqual(self.problems, [])

    def test_the_search_box_and_the_lock_screen(self):
        page = self.sign_in(self.boss)
        self.open(page, 'crm:lead_list')
        page.keyboard.press('Control+k')
        page.locator('#ft-cmd-input').wait_for()
        self.assertEqual(page.evaluate('document.activeElement.id'), 'ft-cmd-input')
        with page.expect_response(re.compile('/search/.*query=payroll')):
            page.locator('#ft-cmd-input').press_sequentially('payroll')
        page.locator('#search-results-list a.search-result-item').first.wait_for()
        page.keyboard.press('Enter')
        page.wait_for_function("location.pathname !== '/crm/leads/'")
        page.keyboard.press('Control+k')
        page.locator('#ft-cmd-input').wait_for()
        page.keyboard.press('Escape')
        page.locator('#ft-cmd-input').wait_for(state='hidden')
        self.assertEqual(self.problems, [])
        page.evaluate("Alpine.$data(document.querySelector('[x-data^=ftLockScreen]')).lockWorkspace()")
        page.get_by_text(self.boss.email or str(self.boss.phone)).last.wait_for()
        page.locator('#ft-unlock').fill('not the password')
        page.get_by_role('button', name='Unlock Workspace').click()
        page.locator('[x-text=errorMessage]').wait_for()
        self.assertTrue(page.locator('#ft-unlock').is_visible())

    def test_the_menu_of_an_employee_and_the_buttons_of_a_request(self):
        kind = LeaveType.objects.create(name='Casual nav', default_days_per_year=10)
        request = LeaveRequest.objects.create(employee=EmployeeProfile.objects.get(user=self.seller.user), leave_type=kind, start_date=timezone.localdate(), end_date=timezone.localdate(),
                                              reason='Family', status='pending', number_of_days=1)
        for width in (1280, 390):
            with self.subTest(width=width):
                page = self.sign_in(self.boss, width=width)
                self.open(page, 'employees:master_list')
                row = page.locator('tr[data-emp]').first
                row.locator('td.acts button').last.click()
                page.locator('#ft-global-context-menu').locator('a:visible, button:visible').first.wait_for()
                self.assertEqual(self.problems, [])
        page.goto(reverse('leave:admin_dashboard'))
        with page.expect_response(re.compile('/approve')):
            page.locator(f'#leave-row-{request.pk} button[title=Approve]').click()
        page.locator(f'#leave-row-{request.pk}').get_by_text('Approved').wait_for()
        request.refresh_from_db()
        self.assertEqual(request.status, 'approved')
        page.wait_for_timeout(100)
        page.locator(f'#leave-row-{request.pk} button[title="View Journey"]').click()
        page.locator(f'#leave-journey-{request.pk}').wait_for()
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
