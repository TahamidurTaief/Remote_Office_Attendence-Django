"""Redis as a cache that may fail.

A cache makes pages fast; it must never decide whether they open. Every problem with Redis is logged once in a while, without
the address, and answered like an empty cache. After a failure Redis is left alone for a few seconds, so that a page with twenty
lookups does not wait for twenty timeouts. What could not be deleted meanwhile is deleted before anything is read again.
"""
import hashlib
import hmac
import logging
import pickle
import threading
import time

from django.conf import settings
from django.core.cache.backends.base import DEFAULT_TIMEOUT
from django.core.cache.backends.redis import RedisCache, RedisCacheClient, RedisSerializer
from django.utils.functional import cached_property

logger = logging.getLogger(__name__)

PAUSE_SECONDS = 5
LOG_EVERY_SECONDS = 60
MAX_MISSED_KEYS = 5000
MAX_WAIT_SECONDS = 30


class SignedSerializer(RedisSerializer):
    """Pickle runs code when it is read. A signature makes sure that only this application's own entries are read back."""

    @cached_property
    def _key(self):
        return hashlib.sha256(b'fieldtrack.cache:' + str(settings.SECRET_KEY).encode()).digest()

    def _sign(self, data):
        return hmac.digest(self._key, data, 'sha256')

    def dumps(self, obj):
        if type(obj) is int:  # plain, so that Redis can count with it
            return obj
        data = pickle.dumps(obj, self.protocol)
        return self._sign(data) + data

    def loads(self, data):
        try:
            return int(data)
        except ValueError:
            pass
        signature, body = data[:32], data[32:]
        if not hmac.compare_digest(signature, self._sign(body)):
            raise pickle.UnpicklingError('not written by this application')
        return pickle.loads(body)


class QuickClient(RedisCacheClient):
    def __init__(self, servers, serializer=None, **options):
        from redis.backoff import NoBackoff
        from redis.retry import Retry
        # One more try finds a new connection when Redis was restarted; the library's default waits for seconds.
        options.setdefault('retry', Retry(NoBackoff(), 1))
        super().__init__(servers, serializer=serializer or SignedSerializer(), **options)


class ResilientRedisCache(RedisCache):
    """``down`` tells callers that need more than a cache, such as a counter, to use something else."""

    def __init__(self, server, params):
        super().__init__(server, params)
        self._class = QuickClient
        # On the backend class, not here: Django makes one backend object for each thread.
        self._state = _state_of(tuple(self._servers))

    @property
    def down(self):
        return self._state.paused()

    def problem(self):
        """Asks Redis now. Empty when it answers, otherwise the kind of the error; its text holds the address."""
        self.set('answers', 1, 10)
        return '' if self.get('answers') == 1 else self._state.problem or 'NoAnswer'

    def _do(self, call, default, missed=()):
        """``missed``: keys whose old value must not be read after an outage."""
        state = self._state
        if state.paused():
            state.remember(missed)
            return default
        try:
            if state.missed:
                self._forget_missed()
            answer = call()
        except _problems() as problem:
            state.failed(problem)
            state.remember(missed)
            return default
        state.worked()
        return answer

    def _forget_missed(self):
        state = self._state
        keys, everything = state.take_missed()
        try:
            if everything:
                self._delete_prefix()
            elif keys:
                self._cache.get_client(None, write=True).delete(*keys)
        except Exception:
            state.remember(keys, everything)
            raise

    def _keys(self, keys, version):
        return [self.make_key(key, version=version) for key in keys]

    def add(self, key, value, timeout=DEFAULT_TIMEOUT, version=None):
        return self._do(lambda: super(ResilientRedisCache, self).add(key, value, timeout, version), False)

    def get(self, key, default=None, version=None):
        def read():
            try:
                return super(ResilientRedisCache, self).get(key, default, version)
            except _UNREADABLE as problem:  # written by another version or by somebody else
                logger.warning('Cache entry could not be read: %s', type(problem).__name__)
                return default
        return self._do(read, default)

    def set(self, key, value, timeout=DEFAULT_TIMEOUT, version=None):
        self._do(lambda: super(ResilientRedisCache, self).set(key, value, timeout, version), None, self._keys([key], version))

    def touch(self, key, timeout=DEFAULT_TIMEOUT, version=None):
        return self._do(lambda: super(ResilientRedisCache, self).touch(key, timeout, version), False)

    def delete(self, key, version=None):
        return self._do(lambda: super(ResilientRedisCache, self).delete(key, version), False, self._keys([key], version))

    def get_many(self, keys, version=None):
        keys = list(keys)

        def read():
            try:
                return super(ResilientRedisCache, self).get_many(keys, version)
            except _UNREADABLE as problem:
                logger.warning('Cache entries could not be read: %s', type(problem).__name__)
                return {}
        return self._do(read, {})

    def set_many(self, data, timeout=DEFAULT_TIMEOUT, version=None):
        missed = self._keys(data, version)
        return self._do(lambda: super(ResilientRedisCache, self).set_many(data, timeout, version), list(data), missed)

    def delete_many(self, keys, version=None):
        keys = list(keys)
        self._do(lambda: super(ResilientRedisCache, self).delete_many(keys, version), None, self._keys(keys, version))

    def has_key(self, key, version=None):
        return self._do(lambda: super(ResilientRedisCache, self).has_key(key, version), False)

    def incr(self, key, delta=1, version=None):
        answer = self._do(lambda: super(ResilientRedisCache, self).incr(key, delta, version), None)
        if answer is None:
            raise ValueError("Key '%s' not found" % key)  # what Django says about a key that is not there
        return answer

    def clear(self):
        """Only our own keys. Django would empty the whole database, which other applications may share."""
        self._do(self._delete_prefix, None)
        return True

    def _delete_prefix(self):
        client = self._cache.get_client(None, write=True)
        batch = []
        for key in client.scan_iter(match=_escape(self.key_prefix) + ':*', count=500):
            batch.append(key)
            if len(batch) == 500:
                client.delete(*batch)
                batch = []
        if batch:
            client.delete(*batch)

    # ── A bell for the background worker ──────────────────────────────────

    def ring(self, name):
        def push():
            key = self.make_key(name)
            pipe = self._cache.get_client(None, write=True).pipeline()
            pipe.lpush(key, 1)
            pipe.ltrim(key, 0, 9)  # nobody is listening: do not pile up
            pipe.expire(key, 300)
            pipe.execute()
            return True
        return self._do(push, False)

    @cached_property
    def _listener(self):
        # The normal client gives up after a fraction of a second, which waiting for a bell must not.
        return QuickClient(self._servers, **{**self._options, 'socket_timeout': MAX_WAIT_SECONDS + 5})

    def wait_for_ring(self, name, seconds):
        """True when it rang, False when it did not, None when Redis does not answer (then nothing was waited for)."""
        seconds = min(seconds, MAX_WAIT_SECONDS)
        return self._do(lambda: bool(self._listener.get_client(None, write=True).blpop(self.make_key(name), timeout=seconds)), None)


class _State:
    """Shared by the threads of one process."""

    def __init__(self):
        self.lock = threading.Lock()
        self.until = 0.0
        self.logged = 0.0
        self.missed = set()
        self.missed_all = False
        self.problem = ''

    def paused(self):
        return time.monotonic() < self.until

    def failed(self, problem):
        now = time.monotonic()
        with self.lock:
            self.until, self.problem = now + PAUSE_SECONDS, type(problem).__name__
            tell = now - self.logged > LOG_EVERY_SECONDS or not self.logged
            if tell:
                self.logged = now
        if tell:  # the class name only: the message holds the address
            logger.error('Redis does not answer (%s). Working without the cache.', type(problem).__name__)

    def worked(self):
        if self.logged:
            with self.lock:
                self.logged, self.until = 0.0, 0.0
            logger.warning('Redis answers again.')

    def remember(self, keys, everything=False):
        if not keys and not everything:
            return
        with self.lock:
            self.missed.update(keys)
            if everything or len(self.missed) > MAX_MISSED_KEYS:
                self.missed_all, self.missed = True, {'*'}

    def take_missed(self):
        with self.lock:
            keys, everything = [key for key in self.missed if key != '*'], self.missed_all
            self.missed, self.missed_all = set(), False
        return keys, everything


_states, _states_lock = {}, threading.Lock()


def _state_of(servers):
    with _states_lock:
        return _states.setdefault(servers, _State())


def _problems():
    from redis.exceptions import RedisError
    return RedisError, OSError


_UNREADABLE = (pickle.PickleError, AttributeError, ImportError, IndexError, EOFError, TypeError, KeyError)


def _escape(text):
    return ''.join('\\' + letter if letter in '*?[]\\' else letter for letter in text)
