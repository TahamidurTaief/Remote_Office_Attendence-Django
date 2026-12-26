"""Kept figures belong to one person with one set of rights, and disappear when either changes."""
from datetime import date
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse

from apps.accounts.engine import PermissionEngine
from apps.accounts.nav_badges import get_badges
from apps.accounts.rbac_models import DataScope, Role, RolePermission, UserRoleAssignment
from apps.accounts.rbac_registry import RBACRegistryService
from apps.accounts.viewer import viewer_key
from apps.admin_panel.dashboard_cache import cached_dashboard_data
from apps.audit.context import clear_current_request, set_current_request
from apps.branches.models import Branch
from apps.employees.models import EmployeeProfile
from apps.tenants.app_settings import company_profile, forget_company_profile
from apps.tenants.models import CompanyConfiguration, Tenant


@override_settings(DASHBOARD_CACHE_SECONDS=30)
class ViewerTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.permission = RBACRegistryService.ensure_permission('attendance.view')
        self.role = Role.objects.create(name='Watcher', code='watcher')
        self.right = RolePermission.objects.create(role=self.role, permission=self.permission, data_scope=DataScope.GLOBAL)
        self.user, self.other = (get_user_model().objects.create_user(email=f'{name}@example.com', password='x-Unit-7788') for name in 'ab')
        for user in (self.user, self.other):
            UserRoleAssignment.objects.create(user=user, role=self.role)

    def fresh(self, user=None):
        return get_user_model().objects.get(pk=(user or self.user).pk)  # as every request does

    def figures(self, value, user=None):
        return cached_dashboard_data(self.fresh(user), 'hr', lambda: {'n': value})['n']

    def test_two_people_never_share(self):
        self.assertEqual([self.figures(1), self.figures(2, self.other), self.figures(3)], [1, 2, 1])

    def test_a_narrower_scope_counts_anew(self):
        self.figures('everybody')
        self.right.data_scope = DataScope.OWN
        self.right.save()
        self.assertEqual(self.figures('only me'), 'only me')

    def test_a_role_that_is_taken_away_counts_anew(self):
        self.figures('everybody')
        UserRoleAssignment.objects.get(user=self.user).delete()
        self.assertEqual(self.figures('nothing'), 'nothing')

    def test_a_person_who_changes_branch_counts_anew(self):
        branch = Branch.objects.create(name='HQ', latitude=23.8, longitude=90.4)
        profile = EmployeeProfile.objects.create(user=self.other, employee_id='E1', full_name='B', phone='+8801700000001', joined_date=date(2026, 1, 1))
        self.figures('old team')
        with self.captureOnCommitCallbacks(execute=True):
            profile.branch = branch
            profile.save()
        self.assertEqual(self.figures('new team'), 'new team')

    def test_menu_counters_follow_the_rights(self):
        with patch.dict('apps.accounts.nav_badges.PROVIDERS', admin={'pending_leave': lambda user: PermissionEngine.evaluate(user, 'attendance.view').data_scope}):
            self.assertEqual(get_badges(self.fresh(), 'admin'), {'pending_leave': DataScope.GLOBAL})
            self.right.data_scope = DataScope.OWN
            self.right.save()
            self.assertEqual(get_badges(self.fresh(), 'admin'), {'pending_leave': DataScope.OWN})

    def test_kept_rights_are_the_same_as_fresh_ones(self):
        fresh = PermissionEngine.get_user_resolved_permissions(self.fresh())
        with self.assertNumQueries(1):  # the user
            kept = PermissionEngine.get_user_resolved_permissions(self.fresh())
        self.assertEqual(kept, fresh)
        self.assertEqual(kept['attendance.view'], {'permission': self.permission, 'scope': DataScope.GLOBAL, 'granted': True})

    def test_the_key_names_person_and_superuser(self):
        before = viewer_key(self.user)
        self.user.is_superuser = True
        self.assertNotEqual(viewer_key(self.user), before)
        self.assertNotEqual(viewer_key(self.user), viewer_key(self.other))


class AnalyticsWidgetTests(TestCase):
    @override_settings(DASHBOARD_CACHE_SECONDS=30)
    def test_every_widget_renders_the_same_from_the_cache(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.client.force_login(get_user_model().objects.create_superuser(email='boss@example.com', password='x-Unit-7788'))
        for widget in ('attendance_analytics', 'analytics_people_leave', 'analytics_work', 'analytics_finance'):
            pages = [self.client.get(reverse('admin_panel:dashboard'), {'widget': widget}, headers={'HX-Request': 'true'}) for _ in range(2)]
            self.assertEqual([page.status_code for page in pages], [200, 200], widget)
            self.assertEqual(pages[0].content, pages[1].content, widget)


class RequestMemoTests(TestCase):
    def test_a_page_asks_for_the_company_once_and_sees_its_own_change(self):
        cache.clear()
        self.addCleanup(cache.clear)
        tenant = Tenant.objects.filter(status='active').first() or Tenant.objects.create(name='T', slug='t', status='active')
        set_current_request(RequestFactory().get('/'))
        self.addCleanup(clear_current_request)
        company_profile(tenant)
        with patch('apps.tenants.app_settings.cache.get') as asked:
            company_profile(tenant)
        asked.assert_not_called()
        CompanyConfiguration.objects.update_or_create(tenant=tenant, defaults={'company_name': 'New name'})
        forget_company_profile(tenant.pk)
        self.assertEqual(company_profile(tenant)['name'], 'New name')
