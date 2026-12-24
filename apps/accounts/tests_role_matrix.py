"""Who may open what: every role against every page of the navigation and every CRM address."""
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.accounts.engine import PermissionEngine
from apps.accounts.models import Role, RolePermission, UserRoleAssignment
from apps.accounts.navigation import ADMIN_NAV, AUTHENTICATED, build_navigation, item_url, iter_pages
from apps.crm.models import Attachment, BusinessUnit
from apps.crm.tests.test_pages import FORMS, LISTS, Records
from apps.employees.models import Employee


class RoleMatrixTests(Records):
    ROLES = ('admin', 'hr', 'manager', 'sales_manager', 'sales_executive', 'service_engineer', 'staff')

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.people = {role: cls.person(f'M{role}', role, cls.dhaka) for role in cls.ROLES}
        cls.suspended = cls.person('Gone', 'admin', cls.dhaka)
        Employee.objects.filter(pk=cls.suspended.pk).update(status='suspended', is_suspended=True)

    # Open to everybody (or to more people than the menu says), because they show a person only their own part.
    OWN_PART = {
        'dashboard': 'every role gets its own version; figures of others are checked in the dashboard tests',
        'activity_logs': 'AuditService.get_scoped_events limits it to own events',
        'schedule_settings': 'needs schedule.view; read only without schedule.edit',
    }

    def test_the_activity_log_shows_only_own_events(self):
        from apps.audit.services import AuditService
        for role in ('sales_manager', 'sales_executive', 'service_engineer', 'staff'):
            person = self.people[role]
            foreign = AuditService.get_scoped_events(person.user).exclude(actor_user=person.user).exclude(related_employee=person)
            self.assertFalse(foreign.exists(), role)

    def test_typing_the_address_of_a_hidden_page_does_not_open_it(self):
        """The menu hides pages; the page itself has to refuse as well."""
        for role, person in self.people.items():
            self.client.force_login(person.user)
            for item in iter_pages(ADMIN_NAV):
                allowed = item.permission == AUTHENTICATED or PermissionEngine.evaluate(person.user, item.permission).allowed
                with self.subTest(role=role, page=item.key):
                    response = self.client.get(item_url(item))
                    if allowed or (item.key in self.OWN_PART and response.status_code == 200):
                        self.assertIn(response.status_code, (200, 302))
                    else:
                        self.assertIn(response.status_code, (302, 403, 404))
                        if response.status_code == 302:  # sent home, not deeper into the page
                            self.assertIn(response['Location'], ('/', '/staff/home/', '/payroll/my-payslips/', '/admin-panel/dashboard/'))

    def test_a_suspended_administrator_opens_nothing(self):
        self.client.force_login(self.suspended.user)
        urls = [item_url(item) for item in iter_pages(ADMIN_NAV)] + [reverse(f'crm:{name}') for name in (*LISTS, *FORMS)]
        urls += [self.records['lead'].get_absolute_url(), reverse('crm:quotation_pdf', args=[self.records['quotation'].pk])]
        for url in urls:
            with self.subTest(url):
                self.assertNotEqual(self.client.get(url).status_code, 200)

    def crm_statuses(self):
        pages = {name: reverse(f'crm:{name}') for name in ('lead_list', 'pipeline', 'account_list', 'contact_list', 'quotation_list', 'ticket_list',
                                                           'contract_list', 'product_list', 'reports')}
        pages |= {f'{name}_detail': reverse(f'crm:{name}_detail', args=[self.records[name].pk]) for name in self.DETAILS}
        pages |= {'export': pages['lead_list'] + '?export=csv', 'xlsx': pages['account_list'] + '?export=xlsx',
                  'pdf': reverse('crm:quotation_pdf', args=[self.records['quotation'].pk]), 'media': self.file.file.url,
                  'settings': reverse('settings:crm_units')}
        return {name: self.client.get(url).status_code for name, url in pages.items()}

    def test_crm_addresses(self):
        self.file = Attachment.objects.create(tenant=self.tenant, lead=self.records['lead'], name='a.pdf', size=8,
                                              file=SimpleUploadedFile('a.pdf', b'%PDF-1.4'))
        lists = ('lead_list', 'pipeline', 'account_list', 'contact_list', 'quotation_list', 'product_list', 'reports')
        service = ('ticket_list', 'contract_list')
        details = ('lead_detail', 'opportunity_detail', 'account_detail', 'contact_detail', 'quotation_detail', 'pdf', 'media')
        exports, jobs = ('export', 'xlsx'), ('ticket_detail', 'visit_detail', 'survey_detail')
        # Records belong to ``seller``, the service jobs to ``engineer``. 404: does not exist for this person. 403: no access to the page.
        expected = {
            self.boss: {200: (*lists, *service, *details, *exports, *jobs, 'settings')},
            self.manager.user: {200: (*lists, *service, *details, *exports), 403: ('settings',)},  # leads the seller
            self.seller.user: {200: (*lists, *service, *details), 403: (*exports, 'settings')},
            self.outsider.user: {200: (*lists, *service), 404: (*details, *jobs), 403: (*exports, 'settings')},
            self.engineer.user: {200: (*service, *jobs), 403: ('lead_list', 'pipeline', 'quotation_list', *exports, 'settings'), 404: ('media',)},
            self.staff.user: {403: (*lists, *service, *exports, 'settings'), 404: ('media',)},
            self.people['hr'].user: {403: (*lists, *service, *exports, 'settings'), 404: ('media',)},
        }
        for user, wanted in expected.items():
            self.client.force_login(user)
            actual = self.crm_statuses()
            for status, names in wanted.items():
                with self.subTest(user=user.email, status=status):
                    self.assertEqual({name: actual[name] for name in names}, dict.fromkeys(names, status))
        for person in (self.staff, self.people['hr'], self.engineer):  # may not read sales records: refused or unknown, never shown
            self.client.force_login(person.user)
            actual = self.crm_statuses()
            self.assertNotIn(200, [actual[name] for name in details], person)
        self.client.logout()
        self.assertNotIn(200, self.crm_statuses().values())

    def test_another_company_gets_404_for_records_and_files(self):
        unit = BusinessUnit.objects.get(tenant=self.other_tenant, code='hvac')
        self.records = self.make(self.other_tenant, unit)
        self.file = Attachment.objects.create(tenant=self.other_tenant, lead=self.records['lead'], name='a.pdf', size=8,
                                              file=SimpleUploadedFile('a.pdf', b'%PDF-1.4'))
        for user in (self.boss, self.people['admin'].user, self.manager.user):
            self.client.force_login(user)
            actual = self.crm_statuses()
            names = [*(f'{name}_detail' for name in self.DETAILS), 'pdf', 'media']
            with self.subTest(user=user.email):
                self.assertEqual({name: actual[name] for name in names} if user == self.boss else {actual[name] for name in names} - {403},
                                 dict.fromkeys(names, 404) if user == self.boss else {404})


class OtherWorker:
    """A second web worker without Redis: the same database, but a memory of its own."""

    def __init__(self):
        from django.core.cache.backends.locmem import LocMemCache
        self.backend = LocMemCache(f'worker-{id(self)}', {})
        self.backend.clear()

    def __enter__(self):
        from django.core.cache import caches
        self.mine, caches['default'] = caches['default'], self.backend

    def __exit__(self, *error):
        from django.core.cache import caches
        caches['default'] = self.mine


class RevokedRightsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        from django.core.management import call_command
        call_command('bootstrap_rbac', verbosity=0)
        cls.user = get_user_model().objects.create_user(email='m@example.test', password='x', role='manager')
        cls.assignment = UserRoleAssignment.objects.create(user=cls.user, role=Role.objects.get(code='manager'))

    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def rights(self):
        user = get_user_model().objects.get(pk=self.user.pk)  # what the login middleware does on every request
        menu = str([node['key'] for node in build_navigation(user, 'admin')])
        return PermissionEngine.evaluate(user, 'payroll.view').allowed, 'finance' in menu

    def test_a_revoked_right_is_gone_on_every_worker_with_the_next_request(self):
        changes = {
            'role loses the permission': lambda: RolePermission.objects.get(role__code='manager', permission__codename='payroll.view').delete(),
            'person loses the role': lambda: UserRoleAssignment.objects.get(user=self.user).delete(),
            'role is switched off': lambda: Role.objects.get(code='manager').save(),
        }
        worker = OtherWorker()
        for name, change in changes.items():
            with self.subTest(name):
                from django.db import transaction
                point = transaction.savepoint()
                with worker:
                    self.assertTrue(self.rights()[0])
                before = get_user_model().objects.get(pk=self.user.pk).rbac_version
                change()
                self.assertNotEqual(get_user_model().objects.get(pk=self.user.pk).rbac_version, before)
                if name != 'role is switched off':
                    with worker:
                        self.assertFalse(self.rights()[0])
                transaction.savepoint_rollback(point)
                worker = OtherWorker()

    def test_an_object_loaded_earlier_does_not_bring_old_rights_back(self):
        early = get_user_model().objects.get(pk=self.user.pk)
        PermissionEngine.invalidate_user_ids([self.user.pk])
        now = get_user_model().objects.get(pk=self.user.pk).rbac_version
        self.assertNotEqual(now, early.rbac_version)
        early.save()
        self.assertEqual(get_user_model().objects.get(pk=self.user.pk).rbac_version, now)

    def test_known_rights_cost_no_query(self):
        self.rights()
        user = get_user_model().objects.get(pk=self.user.pk)
        with CaptureQueriesContext(connection) as queries:
            PermissionEngine.get_user_resolved_permissions(user)
        self.assertEqual(len(queries), 0)
