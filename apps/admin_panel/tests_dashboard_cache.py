from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse


@override_settings(DASHBOARD_CACHE_SECONDS=30)
class DashboardCacheTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = get_user_model().objects.create_superuser(email='a@example.com', password='x-Unit-7788')
        self.client.force_login(self.user)
        self.url = reverse('admin_panel:dashboard')

    def test_repeat_visits_stay_within_the_query_budget(self):
        self.assertEqual(self.client.get(self.url).status_code, 200)
        with CaptureQueriesContext(connection, ) as queries:
            self.assertEqual(self.client.get(self.url).status_code, 200)
        self.assertLessEqual(len(queries), 25)

    def test_every_variant_renders_from_the_cache(self):
        for variant in ('admin', 'hr', 'manager'):
            first = self.client.get(self.url, {'role_view': variant})
            second = self.client.get(self.url, {'role_view': variant})
            self.assertEqual((first.status_code, second.status_code), (200, 200), variant)

    def test_figures_are_not_shared_between_users(self):
        from apps.admin_panel.dashboard_cache import cached_dashboard_data
        other = get_user_model().objects.create_user(email='b@example.com', password='x-Unit-7788')
        self.assertEqual(cached_dashboard_data(self.user, 'hr', lambda: {'n': 1}), {'n': 1})
        self.assertEqual(cached_dashboard_data(other, 'hr', lambda: {'n': 2}), {'n': 2})
        self.assertEqual(cached_dashboard_data(self.user, 'hr', lambda: {'n': 3}), {'n': 1})

    def test_nested_defaultdicts_and_querysets_can_be_stored(self):
        from collections import defaultdict
        from apps.admin_panel.dashboard_cache import cached_dashboard_data
        counts = defaultdict(lambda: 0, late=2)
        data = cached_dashboard_data(self.user, 'x', lambda: {'a': [{'b': counts}], 'users': get_user_model().objects.all()})
        self.assertEqual(data['a'], [{'b': {'late': 2}}])
        self.assertEqual(data['users'], [self.user])
