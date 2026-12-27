"""The sidebar, pins and RBAC registry must all describe the same pages."""
import re

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from apps.accounts.engine import PermissionEngine
from apps.accounts.navigation import (
    ADMIN_NAV, AUTHENTICATED, MAX_CHILDREN, MAX_TOP_LEVEL, SHORTCUTS, STAFF_NAV, active_key, build_navigation, iter_pages,
    pinnable_items,
)
from apps.accounts.models import Permission, Role, RolePermission, UserRoleAssignment
from apps.accounts.rbac_registry import RBACRegistryService


def rbac_menus():
    for module in RBACRegistryService.HIERARCHY_DEFINITION:
        for submodule in module.get('submodules', []):
            yield from submodule.get('menus', [])


# RBAC menus reached from inside another page rather than from the sidebar.
IN_PAGE_MENUS = {
    'admin_audit_logs', 'ai_payroll_config', 'bank_report', 'cash_report', 'delegations', 'login_activity',
    'permission_matrix', 'recent_activity', 'security_dashboard', 'user_sessions',
}


class RegistryShapeTests(SimpleTestCase):
    def test_every_page_resolves_and_appears_once(self):
        for nav in (ADMIN_NAV, STAFF_NAV):
            keys, urls = [], []
            for item in iter_pages(nav):
                urls.append(reverse(item.url_name) + item.query)
                keys.append(item.key)
            self.assertEqual(len(keys), len(set(keys)))
            self.assertEqual(len(urls), len(set(urls)))
        for item in SHORTCUTS:
            reverse(item.url_name)

    def test_size_limits(self):
        self.assertLessEqual(len(ADMIN_NAV), MAX_TOP_LEVEL)

        def check(items):
            for item in items:
                self.assertLessEqual(len(item.children), max(MAX_CHILDREN, 10 if item.key == 'crm' else 0), item.key)
                check(item.children)
        check(ADMIN_NAV)

    def test_detail_pages_highlight_their_parent(self):
        for view_name, expected in {
            'employees:department_edit': 'departments', 'employees:master_detail': 'employee_directory',
            'projects:project_detail': 'all_projects', 'projects:template_edit': 'task_templates',
            'payroll:payroll_run_detail': 'payroll_runs', 'admin_panel:role_edit': 'role_list', 'nowhere:at_all': None,
        }.items():
            self.assertEqual(active_key(ADMIN_NAV, view_name), expected, view_name)


class NavigationMatchesRBACTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('bootstrap_rbac', verbosity=0)

    def test_every_nav_page_has_an_rbac_menu_and_a_real_permission(self):
        menus = {menu['code'] for menu in rbac_menus()}
        codenames = set(Permission.objects.values_list('codename', flat=True))
        for item in (*iter_pages(ADMIN_NAV), *SHORTCUTS):
            if item.permission != AUTHENTICATED:
                self.assertIn(item.rbac_key, menus, item.key)
                self.assertIn(item.permission, codenames, item.key)

    def test_every_rbac_menu_is_in_the_navigation_and_resolves(self):
        known = {item.rbac_key for item in (*iter_pages(ADMIN_NAV), *iter_pages(STAFF_NAV), *SHORTCUTS)} | IN_PAGE_MENUS
        self.assertEqual({menu['code'] for menu in rbac_menus()} - known, set())
        for menu in rbac_menus():
            reverse(menu['route'])


class SidebarPerRoleTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('bootstrap_rbac', verbosity=0)
        User = get_user_model()
        cls.users = {role: User.objects.create_user(email=f'{role}@example.com', password='x-Unit-7788', role=role)
                     for role in ('admin', 'hr', 'manager', 'staff')}
        for role, user in cls.users.items():
            UserRoleAssignment.objects.get_or_create(user=user, role=Role.objects.get(code=role))

    def keys(self, role, shell='admin'):
        def walk(nodes):
            for node in nodes:
                yield node['key']
                yield from walk(node['children'])
        return set(walk(build_navigation(self.users[role], shell)))

    def test_admin_sees_everything_and_staff_sees_no_administration(self):
        self.assertLessEqual({'people', 'attendance', 'projects', 'finance', 'settings', 'backup_list'}, self.keys('admin'))
        self.assertFalse({'settings', 'payroll_runs', 'employee_directory', 'reports_hub'} & self.keys('staff'))

    def test_visible_pages_are_exactly_the_permitted_ones(self):
        from apps.accounts.engine import PermissionEngine
        for role, user in self.users.items():
            visible = self.keys(role)
            for item in iter_pages(ADMIN_NAV):
                result = PermissionEngine.evaluate(user, item.permission)
                allowed = item.permission == AUTHENTICATED or (result.allowed and not (item.manage and result.data_scope == 'own'))
                self.assertEqual(item.key in visible, allowed, f'{role}: {item.key}')

    def test_every_visible_link_opens(self):
        """A link the sidebar shows must never lead to a 403 or an error page."""
        def walk(nodes):
            for node in nodes:
                if node['url']:
                    yield node['key'], node['url']
                yield from walk(node['children'])
        for role, shell in (('admin', 'admin'), ('hr', 'admin'), ('manager', 'admin'), ('staff', 'staff')):
            self.client.force_login(self.users[role])
            for key, url in walk(build_navigation(self.users[role], shell)):
                with self.subTest(role=role, page=key):
                    self.assertIn(self.client.get(url).status_code, (200, 302))


class DashboardHeaderTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('bootstrap_rbac', verbosity=0)
        User = get_user_model()
        cls.owner = User.objects.create_superuser(email='owner@example.com', password='x-Unit-7788')
        cls.manager = User.objects.create_user(email='manager@example.com', password='x-Unit-7788', role='manager')
        UserRoleAssignment.objects.get_or_create(user=cls.manager, role=Role.objects.get(code='manager'))

    def test_only_those_who_can_switch_the_view_see_the_switch(self):
        self.client.force_login(self.owner)
        for view in ('admin', 'hr', 'manager', 'employee'):
            self.assertContains(self.client.get(reverse('dashboard'), {'role_view': view}), 'aria-label="View the dashboard as"')
        self.client.force_login(self.manager)
        self.assertNotContains(self.client.get(reverse('dashboard')), 'aria-label="View the dashboard as"')

    def test_shortcuts_are_pages_the_user_may_open(self):
        self.client.force_login(self.manager)
        html = self.client.get(reverse('dashboard')).content.decode()
        shortcuts = html.split('aria-label="Shortcuts"')[1].split('</nav>')[0]
        links = re.findall(r'href="([^"]+)"', shortcuts)
        self.assertTrue(links)
        for url in links:
            self.assertIn(self.client.get(url).status_code, (200, 302), url)


class PinTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('bootstrap_rbac', verbosity=0)
        User = get_user_model()
        cls.admin = User.objects.create_user(email='admin@example.com', password='x-Unit-7788', role='admin')
        cls.staff = User.objects.create_user(email='staff@example.com', password='x-Unit-7788', role='staff')
        call_command('bootstrap_rbac', verbosity=0)  # assigns the roles

    def test_pin_and_unpin_return_the_updated_sidebar(self):
        self.client.force_login(self.admin)
        headers = {'HTTP_HX_REQUEST': 'true', 'HTTP_REFERER': 'http://testserver' + reverse('employees:department_list')}
        html = self.client.post(reverse('audit:pin_menu'), {'menu_key': 'departments'}, **headers).content.decode()
        self.assertIn('Pinned', html)
        self.assertIn('aria-current="page"', html)
        html = self.client.post(reverse('audit:unpin_menu'), {'menu_key': 'departments'}, **headers).content.decode()
        self.assertNotIn('Pinned', html)

    def test_pins_need_a_known_key_and_permission(self):
        self.client.force_login(self.staff)
        self.assertEqual(self.client.post(reverse('audit:pin_menu'), {'menu_key': 'payroll_runs'}).status_code, 403)
        self.assertEqual(self.client.post(reverse('audit:pin_menu'), {'menu_key': 'nope'}).status_code, 400)

    def test_pins_saved_before_the_registry_still_exist(self):
        legacy = {'employee_directory', 'new_employee', 'departments', 'designations', 'live_attendance', 'attendance_logs',
                  'manual_attendance', 'leave_requests', 'leave_types', 'leave_balance', 'calendar', 'shift_schedule',
                  'all_projects', 'payroll_runs', 'salary_components', 'expenses', 'trash', 'reports_hub', 'daily_report',
                  'monthly_report', 'employee_report', 'absence_report', 'active_projects', 'completed_projects', 'my_tasks',
                  'team_tasks', 'task_board', 'project_types', 'task_templates', 'salary_structures',
                  'employee_salary_setup', 'payroll_reports', 'my_payslips'}
        self.assertEqual(legacy - set(pinnable_items()), set())


class BootstrapTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('bootstrap_rbac', verbosity=0)

    def has(self, role, codename):
        return RolePermission.objects.filter(role__code=role, permission__codename=codename).exists()

    def test_administrators_can_reach_reports_settings_and_audit(self):
        for codename in ('reports.view', 'settings.edit', 'audit.view', 'notifications.view'):
            self.assertTrue(self.has('admin', codename), codename)
            self.assertFalse(self.has('staff', codename), codename)
            if codename != 'reports.view':
                self.assertFalse(self.has('manager', codename), codename)

    def test_special_permissions_are_reserved_for_owner_roles(self):
        for codename, _ in RBACRegistryService.SPECIAL_PERMISSIONS:
            self.assertTrue(self.has('system_owner', codename), codename)
            for role in ('admin', 'manager', 'hr', 'finance', 'staff'):
                self.assertFalse(self.has(role, codename), f'{role} {codename}')

    def test_a_revoked_permission_stays_revoked_after_the_next_deploy(self):
        RolePermission.objects.filter(role__code='manager', permission__codename='payroll.view').delete()
        RolePermission.objects.filter(role__code='admin', permission__codename='payroll.delete').delete()
        call_command('bootstrap_rbac', verbosity=0)
        self.assertFalse(self.has('manager', 'payroll.view'))
        self.assertFalse(self.has('admin', 'payroll.delete'))
        self.assertTrue(self.has('admin', 'payroll.view'))

    def test_a_newly_introduced_permission_reaches_existing_administrators(self):
        Permission.objects.filter(codename='reports.view').delete()
        call_command('bootstrap_rbac', verbosity=0)
        self.assertTrue(self.has('admin', 'reports.view'))


class PermissionCacheTests(TestCase):
    def test_a_new_account_never_inherits_the_cached_rights_of_a_deleted_one(self):
        call_command('bootstrap_rbac', verbosity=0)
        User = get_user_model()
        old = User.objects.create_user(email='old@example.com', password='x-Unit-7788', role='admin')
        UserRoleAssignment.objects.create(user=old, role=Role.objects.get(code='admin'))
        self.assertTrue(PermissionEngine.evaluate(User.objects.get(pk=old.pk), 'payroll.view').allowed)
        pk = old.pk
        User.objects.filter(pk=pk).delete()
        new = User.objects.create_user(id=pk, email='new@example.com', password='x-Unit-7788', role='staff')
        self.assertFalse(PermissionEngine.evaluate(new, 'payroll.view').allowed)

    def test_removing_a_permission_from_a_role_takes_effect_at_once(self):
        call_command('bootstrap_rbac', verbosity=0)
        User = get_user_model()
        user = User.objects.create_user(email='m@example.com', password='x-Unit-7788', role='manager')
        UserRoleAssignment.objects.create(user=user, role=Role.objects.get(code='manager'))
        self.assertTrue(PermissionEngine.evaluate(User.objects.get(pk=user.pk), 'payroll.view').allowed)
        RolePermission.objects.get(role__code='manager', permission__codename='payroll.view').delete()
        self.assertFalse(PermissionEngine.evaluate(User.objects.get(pk=user.pk), 'payroll.view').allowed)
