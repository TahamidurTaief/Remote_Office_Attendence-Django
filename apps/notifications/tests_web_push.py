import os
from types import SimpleNamespace

from django.conf import settings
from django.test import SimpleTestCase

from apps.notifications.web_push import (
    DEFAULT_PUSH_BADGE,
    DEFAULT_PUSH_ICON,
    DEFAULT_PUSH_URL,
    build_push_payload,
    notification_payload,
    sanitize_push_url,
)


class WebPushPayloadAndSanitizationTests(SimpleTestCase):
    def test_sanitize_push_url_allows_same_origin_paths(self):
        self.assertEqual(sanitize_push_url('/staff/check-in/'), '/staff/check-in/')
        self.assertEqual(sanitize_push_url('  /staff/home/?tab=1  '), '/staff/home/?tab=1')

    def test_sanitize_push_url_rejects_missing_and_external_urls(self):
        for bad_url in [
            None,
            '',
            '   ',
            'https://evil.com',
            'http://evil.com/steal',
            '//evil.com/steal',
            'javascript:alert(1)',
            '/\\evil.com',
        ]:
            with self.subTest(bad_url=bad_url):
                self.assertEqual(sanitize_push_url(bad_url), DEFAULT_PUSH_URL)

    def test_build_push_payload_includes_required_fields_and_icons(self):
        payload = build_push_payload(
            title='Check-in reminder',
            body='Check in koro',
            url='/staff/check-in/',
            tag='checkin',
        )
        self.assertEqual(payload['title'], 'Check-in reminder')
        self.assertEqual(payload['body'], 'Check in koro')
        self.assertEqual(payload['url'], '/staff/check-in/')
        self.assertEqual(payload['tag'], 'checkin')
        self.assertEqual(payload['icon'], DEFAULT_PUSH_ICON)
        self.assertEqual(payload['badge'], DEFAULT_PUSH_BADGE)

    def test_build_push_payload_sanitizes_external_url(self):
        payload = build_push_payload(
            title='Alert',
            body='Test',
            url='https://evil.com',
            tag='alert',
        )
        self.assertEqual(payload['url'], DEFAULT_PUSH_URL)

    def test_notification_payload_builds_payload_with_tag_and_url(self):
        notification = SimpleNamespace(
            id=42,
            recipient_id=7,
            recipient=object(),
            notif_type='task_assigned',
            title='New Task',
            message='Complete site inspection',
            target_url='/staff/tasks/',
        )
        payload = notification_payload(notification)
        self.assertEqual(payload['title'], 'New Task')
        self.assertEqual(payload['body'], 'Complete site inspection')
        self.assertEqual(payload['tag'], 'ft-notif-42')
        self.assertEqual(payload['url'], '/staff/tasks/')
        self.assertEqual(payload['icon'], '/static/icons/icon-192.png')
        self.assertEqual(payload['badge'], '/static/icons/icon-monochrome.png')

    def test_service_worker_push_config_and_cache_bump(self):
        sw_path = os.path.join(settings.BASE_DIR, 'static', 'js', 'sw.js')
        with open(sw_path, 'r', encoding='utf-8') as f:
            sw_content = f.read()

        self.assertRegex(sw_content, r"const CACHE_NAME = 'fieldtrack-static-v\d+';")
        self.assertIn("icon: '/static/icons/icon-192.png'", sw_content)
        self.assertIn("badge: '/static/icons/icon-monochrome.png'", sw_content)
        self.assertIn("'/staff/home/'", sw_content)
