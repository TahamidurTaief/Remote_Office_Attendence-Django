"""Open pages ask every ten seconds. Without news that costs no notification query, and nobody is told about their own work."""
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.accounts.engine import PermissionEngine
from apps.accounts.models import UserSession
from apps.notifications.models import Notification


@override_settings(CACHE_IS_SHARED=True)
class FeedTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user, self.other = (get_user_model().objects.create_user(email=f'{name}@example.com', password='x-Unit-7788') for name in 'ab')
        self.client.force_login(self.user)
        self.first = self.ask()

    def ask(self, **params):
        return self.client.get(reverse('notifications:feed'), params).json()

    def again(self, answer):
        return self.ask(after=answer['next_cursor'], version=answer['version'])

    def tell(self, **values):
        with self.captureOnCommitCallbacks(execute=True):
            return Notification.objects.create(**{'recipient': self.user, 'notif_type': 'task_updated', 'title': 'T', 'message': 'M', **values})

    def test_no_notification_query_while_nothing_changed(self):
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(self.again(self.first), {'unchanged': True, 'version': self.first['version']})
        self.assertFalse([query['sql'] for query in queries if 'notifications_' in query['sql']])

    def test_news_arrives_with_the_next_question(self):
        self.tell()
        answer = self.again(self.first)
        self.assertEqual([item['message'] for item in answer['notifications']], ['M'])
        self.assertEqual(answer['unread_count'], 1)
        self.assertTrue(self.again(answer)['unchanged'])

    def test_several_at_once_arrive(self):
        with self.captureOnCommitCallbacks(execute=True):
            Notification.objects.bulk_create([Notification(recipient=user, notif_type='task_updated', title='T', message='M') for user in (self.user, self.other)])
        self.assertEqual(len(self.again(self.first)['notifications']), 1)

    def test_the_news_of_others_changes_nothing(self):
        self.tell(recipient=self.other)
        self.assertTrue(self.again(self.first)['unchanged'])

    def test_reading_updates_the_number(self):
        row = self.tell()
        answer = self.again(self.first)
        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(reverse('notifications:mark_read', args=[row.pk]))
        self.assertEqual(self.again(answer)['unread_count'], 0)

    def test_a_change_of_rights_asks_the_database_again(self):
        PermissionEngine.invalidate_user_ids([self.user.pk])
        self.assertIn('unread_count', self.again(self.first))

    def test_the_version_of_somebody_else_is_worth_nothing(self):
        self.client.force_login(self.other)
        self.assertIn('unread_count', self.again(self.first))

    def test_nobody_is_told_about_their_own_work(self):
        self.tell(actor=self.user)
        self.tell(actor=self.other, message='From B')
        self.assertEqual([item['message'] for item in self.again(self.first)['notifications']], ['From B'])

    @override_settings(CACHE_IS_SHARED=False)
    def test_without_a_shared_cache_every_question_is_answered_from_the_database(self):
        self.assertIsNone(self.ask()['version'])

    def test_asking_in_the_background_is_no_activity(self):
        session = UserSession.objects.filter(user=self.user).first() or UserSession.objects.create(
            user=self.user, session_key=self.client.session.session_key, device_id="d")
        long_ago = timezone.now() - timedelta(minutes=12)

        def seen(active):
            UserSession.objects.filter(pk=session.pk).update(last_activity=long_ago)
            answer = self.client.get(reverse('notifications:feed'), {'after': self.first['next_cursor'], 'version': self.first['version']},
                                     headers={'X-FT-User-Active': active})
            self.assertEqual(answer.status_code, 200)
            session.refresh_from_db()
            return session.last_activity != long_ago
        self.assertFalse(seen('0'))
        self.assertTrue(seen('1'))
