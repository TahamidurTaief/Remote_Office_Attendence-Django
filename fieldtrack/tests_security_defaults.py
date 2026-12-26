import logging
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings

from fieldtrack.log_filters import RedactSensitiveFilter, redact

PROBE = (
    "import django; django.setup(); from django.conf import settings as s; "
    "print(s.SECURE_SSL_REDIRECT, s.SESSION_COOKIE_SECURE, s.CSRF_COOKIE_SECURE, s.SECURE_HSTS_SECONDS > 0, "
    "'*' in s.ALLOWED_HOSTS, any('reload' in a or 'debug_toolbar' in a for a in s.INSTALLED_APPS + s.MIDDLEWARE), "
    "all(o.startswith('https://') for o in s.CSRF_TRUSTED_ORIGINS))"
)


class ProductionDefaultsTests(SimpleTestCase):
    def run_settings(self, probe=PROBE, /, **env):
        base = {k: v for k, v in os.environ.items() if k in ('PATH', 'HOME', 'SQLITE_PATH')}
        base.update(DJANGO_SETTINGS_MODULE='fieldtrack.settings', PYTHONDONTWRITEBYTECODE='1', **env)
        return subprocess.run([sys.executable, '-c', probe], cwd=settings.BASE_DIR, env=base,
                              capture_output=True, text=True, timeout=60)

    def test_production_is_secure_without_opt_in(self):
        result = self.run_settings(DEBUG='False', SECRET_KEY='k' * 20 + 'unit-test-value-only' * 3,
                                   ALLOWED_HOSTS='app.example.com,*', ENABLE_DEBUG_TOOLBAR='True')
        self.assertEqual(result.stdout.split(), ['True', 'True', 'True', 'True', 'False', 'False', 'True'], result.stderr)

    def test_production_refuses_the_development_secret_key(self):
        result = self.run_settings(DEBUG='False', SECRET_KEY='', SECRET_KEY_FILE='/nonexistent/secret_key')
        self.assertNotEqual(result.returncode, 0)
        self.assertIn('SECRET_KEY must be set', result.stderr)

    def test_without_the_variable_the_persistent_key_file_is_used(self):
        probe = 'from django.conf import settings; print(settings.SECRET_KEY)'
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'secret_key'
            path.write_text('f' * 50 + '\n')
            key_file = {'DEBUG': 'False', 'SECRET_KEY_FILE': str(path)}
            self.assertEqual(self.run_settings(probe, **key_file).stdout.strip(), 'f' * 50)
            self.assertEqual(self.run_settings(probe, SECRET_KEY='v' * 50, **key_file).stdout.strip(), 'v' * 50)
            path.write_text('\n')
            self.assertIn('SECRET_KEY must be set', self.run_settings(probe, **key_file).stderr)


class ContentSecurityPolicyTests(TestCase):
    def test_html_pages_carry_an_enforced_policy(self):
        policy = self.client.get('/login/').headers['Content-Security-Policy']
        for directive in ("object-src 'none'", "frame-ancestors 'none'", "base-uri 'self'", "form-action 'self'"):
            self.assertIn(directive, policy)
        self.assertNotIn('http:', policy)


class LogRedactionTests(SimpleTestCase):
    def test_secrets_and_phone_numbers_are_removed(self):
        for text, leaked in (
            ('password=hunter2 ok', 'hunter2'), ("{'api_key': 'abc123def'}", 'abc123def'),
            ('Authorization: Bearer abc.def', 'abc.def'), ('postgres://u:pw99@host/db', 'pw99'),
            ('called +8801712345678 twice', '1712345678'), ('call 01712345678', '01712345678'),
        ):
            with self.subTest(text=text):
                self.assertNotIn(leaked, redact(text))

    def test_ordinary_lines_are_unchanged_and_args_are_formatted(self):
        self.assertEqual(redact('Employee 1042 checked in at 09:01'), 'Employee 1042 checked in at 09:01')
        record = logging.LogRecord('x', logging.INFO, '', 0, 'token=%s', ('zzz',), None)
        RedactSensitiveFilter().filter(record)
        self.assertEqual(record.getMessage(), 'token=[redacted]')


class PermissionCacheLifetimeTests(TestCase):
    """LocMem is per process: a revoked permission must not survive long in other workers."""

    def test_default_lifetime_is_short_without_shared_cache(self):
        self.assertLessEqual(settings.RBAC_CACHE_TIMEOUT, 60)

    @override_settings(RBAC_CACHE_TIMEOUT=7)
    def test_engine_uses_the_configured_lifetime(self):
        from unittest.mock import patch
        from apps.accounts.engine import PermissionEngine
        user = get_user_model().objects.create_user(email='cache@example.com', password='x-Unit-7788', role='staff')
        PermissionEngine.invalidate_user_cache(user)
        with patch.object(cache, 'set', wraps=cache.set) as cache_set:
            PermissionEngine.get_user_resolved_permissions(user)
        timeouts = [c.kwargs.get('timeout') for c in cache_set.call_args_list if str(c.args[0]).startswith('rbac_')]
        self.assertEqual(timeouts, [7])
