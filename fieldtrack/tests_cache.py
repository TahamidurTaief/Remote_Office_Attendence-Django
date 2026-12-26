"""The shared cache: pages open without Redis, entries are signed, and only our own keys are ever touched."""
import os
import pickle
import socket
import threading
import time
import unittest
import uuid
from urllib.parse import urlsplit

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import reverse

from fieldtrack import cache as redis_cache
from fieldtrack import ratelimit


def redis_settings(url, **options):
    return {'default': {'BACKEND': 'fieldtrack.cache.ResilientRedisCache', 'LOCATION': url, 'KEY_PREFIX': f'fieldtrack-test-{uuid.uuid4().hex}',
                        'OPTIONS': {'socket_connect_timeout': .5, 'socket_timeout': .5, **options}}}


def closed_port():
    with socket.socket() as probe:
        probe.bind(('127.0.0.1', 0))
        return probe.getsockname()[1]


class RedisDownTests(TestCase):
    """Nobody listens at the address, as when the Redis container is gone."""

    def setUp(self):
        self.secret = 'S3cr3t-in-the-address'
        url = f'redis://someone:{self.secret}@127.0.0.1:{closed_port()}/0'
        settings = override_settings(CACHES=redis_settings(url), CACHE_IS_SHARED=True, DASHBOARD_CACHE_SECONDS=30, REDIS_URL=url)
        settings.enable()
        self.addCleanup(settings.disable)
        self.logs = self.enterContext(self.assertLogs('fieldtrack.cache', 'ERROR'))
        self.user = get_user_model().objects.create_superuser(email='down@example.com', password='x-Unit-7788')
        self.client.force_login(self.user)

    def test_pages_open(self):
        for name in ('dashboard', 'notifications:list', 'notifications:feed', 'settings:jobs', 'projects:project_list'):
            with self.subTest(page=name):
                self.assertEqual(self.client.get(reverse(name)).status_code, 200)
        text = '\n'.join(self.logs.output)
        self.assertNotIn(self.secret, text)
        self.assertNotIn('127.0.0.1', text)
        self.assertEqual(len(self.logs.output), 1)  # said once, not for every lookup

    def test_settings_say_so(self):
        page = self.client.get(reverse('settings:home'))
        self.assertContains(page, 'Redis does not answer (ConnectionError)')
        self.assertNotContains(page, self.secret)

    def test_every_operation_acts_like_an_empty_cache(self):
        self.assertIsNone(cache.get('a'))
        self.assertEqual(cache.get('a', 5), 5)
        self.assertFalse(cache.add('a', 1))
        self.assertIsNone(cache.set('a', 1))
        self.assertEqual(cache.get_many(['a']), {})
        self.assertEqual(cache.get_or_set('a', lambda: 7), 7)
        self.assertFalse(cache.delete('a'))
        cache.delete_many(['a', 'b'])
        cache.set_many({'a': 1})
        self.assertFalse('a' in cache)
        with self.assertRaises(ValueError):
            cache.incr('a')
        cache.clear()

    def test_limits_still_count(self):
        name = uuid.uuid4().hex
        self.assertEqual([ratelimit.hit(name, 60) for _ in range(3)], [1, 2, 3])


class SlowRedisTests(SimpleTestCase):
    def test_a_server_that_never_answers_costs_one_short_wait(self):
        with socket.socket() as server:
            server.bind(('127.0.0.1', 0))
            server.listen()
            with override_settings(CACHES=redis_settings(f'redis://127.0.0.1:{server.getsockname()[1]}/0', socket_timeout=.2)):
                started = time.monotonic()
                with self.assertLogs('fieldtrack.cache', 'ERROR'):
                    for _ in range(50):
                        self.assertIsNone(cache.get('a'))
                self.assertLess(time.monotonic() - started, 1.5)


class SignedEntryTests(SimpleTestCase):
    def test_an_entry_from_somebody_else_is_never_unpickled(self):
        class Trap:
            def __reduce__(self):
                return os.putenv, ('FT_TRAP', '1')
        serializer = redis_cache.SignedSerializer()
        self.assertEqual(serializer.loads(serializer.dumps({'a': [1]})), {'a': [1]})
        self.assertEqual(serializer.loads(b'41'), 41)
        for raw in (pickle.dumps(Trap()), b'x' * 32 + pickle.dumps(Trap()), b'', b'short'):
            with self.subTest(raw=raw[:8]), self.assertRaises(pickle.UnpicklingError):
                serializer.loads(raw)


class LimitTests(SimpleTestCase):
    def test_attempts_at_the_same_moment_are_all_counted(self):
        name, seen, together = uuid.uuid4().hex, [], threading.Barrier(8)

        def attempt():
            together.wait()
            for _ in range(25):
                seen.append(ratelimit.hit(name, 60))
        threads = [threading.Thread(target=attempt) for _ in range(8)]
        [thread.start() for thread in threads]
        [thread.join() for thread in threads]
        self.assertEqual(sorted(seen), list(range(1, 201)))

    def test_the_assistant_uses_it(self):
        from apps.admin_panel.ai_service import GeminiClientService
        user_id = uuid.uuid4().int % 10 ** 9
        most = GeminiClientService.RATE_LIMIT_PER_MINUTE
        self.assertEqual([GeminiClientService.check_rate_limit(user_id)[0] for _ in range(most + 2)], [True] * most + [False] * 2)
        self.assertEqual([GeminiClientService.check_duplicate(user_id, 'Hello ') for _ in range(2)], [False, True])


@unittest.skipUnless(os.getenv('TEST_REDIS_URL'), 'TEST_REDIS_URL names a Redis for these tests')
class RealRedisTests(SimpleTestCase):
    """Uses keys with a prefix of its own and deletes only those."""

    def setUp(self):
        settings = override_settings(CACHES=redis_settings(os.environ['TEST_REDIS_URL']))
        settings.enable()
        self.addCleanup(settings.disable)
        self.addCleanup(cache.clear)

    def raw(self):
        return cache._cache.get_client(None, write=True)

    def test_a_wrong_password_is_named(self):
        parts = urlsplit(os.environ['TEST_REDIS_URL'])
        password = uuid.uuid4().hex
        url = f'redis://nobody:{password}@{parts.hostname}:{parts.port or 6379}/0'
        with override_settings(CACHES=redis_settings(url)), self.assertLogs('fieldtrack.cache', 'ERROR') as logs:
            self.assertEqual(cache.problem(), 'AuthenticationError')
        self.assertNotIn(password, ''.join(logs.output))
        self.assertEqual(cache.problem(), '')

    def test_values_come_back(self):
        for value in (1, 'text', {'a': [1, 2.5, None]}, True):
            cache.set('v', value, 30)
            self.assertEqual(cache.get('v'), value)
        self.assertEqual(ratelimit.hit('real', 30), 1)
        self.assertEqual(ratelimit.hit('real', 30), 2)
        self.assertGreater(self.raw().ttl(cache.make_key('limit:real')), 0)

    def test_clear_leaves_the_keys_of_others_alone(self):
        other = f'fieldtrack-test-other-{uuid.uuid4().hex}'
        self.raw().set(other, 'keep', ex=60)
        self.addCleanup(self.raw().delete, other)
        cache.set('mine', 1, 60)
        cache.clear()
        self.assertIsNone(cache.get('mine'))
        self.assertEqual(self.raw().get(other), b'keep')

    def test_an_entry_that_was_tampered_with_is_a_miss(self):
        self.raw().set(cache.make_key('bad'), pickle.dumps({'admin': True}), ex=60)
        with self.assertLogs('fieldtrack.cache', 'WARNING'):
            self.assertIsNone(cache.get('bad'))

    def test_what_was_deleted_during_an_outage_does_not_come_back(self):
        cache.set('old', 'before', 60)
        state = cache._state
        state.until = time.monotonic() + 60
        cache.delete('old')
        self.assertIsNone(cache.get('old'))
        state.until = 0
        self.assertIsNone(cache.get('old'))

    def test_the_bell(self):
        self.assertFalse(cache.wait_for_ring('bell', 1))
        cache.ring('bell')
        started = time.monotonic()
        self.assertTrue(cache.wait_for_ring('bell', 5))
        self.assertLess(time.monotonic() - started, 1)
