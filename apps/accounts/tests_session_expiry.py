from datetime import timedelta
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

User = get_user_model()


class ThrottledSessionExpiryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            email="session_poll@example.com",
            password="password123",
            role="staff",
        )

    def test_session_settings_disable_per_request_save_with_30_day_age(self):
        self.assertFalse(settings.SESSION_SAVE_EVERY_REQUEST)
        self.assertEqual(settings.SESSION_COOKIE_AGE, 30 * 24 * 60 * 60)
        self.assertEqual(settings.SESSION_EXPIRY_REFRESH_INTERVAL, 3600)

    def test_session_expiry_not_refreshed_within_one_hour_and_refreshed_after_one_hour(self):
        t0 = timezone.now().replace(microsecond=0)
        with patch("django.utils.timezone.now", return_value=t0):
            self.client.force_login(self.user)

        session_key = self.client.session.session_key
        initial_expiry = Session.objects.get(session_key=session_key).expire_date

        # Poll 25 seconds later: stored expiry must NOT be updated in DB
        t_25s = t0 + timedelta(seconds=25)
        with patch("django.utils.timezone.now", return_value=t_25s):
            resp = self.client.get(reverse("notifications:count"))
        self.assertIn(resp.status_code, (200, 302, 403, 404))
        after_25s_expiry = Session.objects.get(session_key=session_key).expire_date
        self.assertEqual(after_25s_expiry, initial_expiry)

        # Poll 61 minutes later: stored expiry SHOULD be refreshed (~t0 + 61m + 30d)
        t_61m = t0 + timedelta(minutes=61)
        with patch("django.utils.timezone.now", return_value=t_61m):
            resp = self.client.get(reverse("notifications:count"))
        self.assertIn(resp.status_code, (200, 302, 403, 404))
        after_61m_expiry = Session.objects.get(session_key=session_key).expire_date
        self.assertGreater(after_61m_expiry, initial_expiry + timedelta(minutes=60))
