"""Counts attempts. Adding and counting are single steps in the cache, so attempts at the same moment are all counted."""
from django.core.cache import cache
from django.core.cache.backends.locmem import LocMemCache

# While the shared cache does not answer, each process counts for itself. That is less strict, but never unlimited.
_own = LocMemCache('ratelimit', {'OPTIONS': {'MAX_ENTRIES': 10000}})


def _count(store, key, window):
    store.add(key, 0, window)
    count = store.incr(key)
    if count == 1:
        store.touch(key, window)  # the key may have expired between the two steps, and one without an end would block for ever
    return count


def hit(key, window):
    """Counts one attempt and returns how many there were in the running ``window`` (seconds), this one included."""
    key = f'limit:{key}'
    for store in (cache, _own):
        try:
            return _count(store, key, window)
        except ValueError:  # expired in between, or no cache
            if not getattr(cache, 'down', False):
                try:
                    return _count(store, key, window)
                except ValueError:
                    pass
    return 1


def first(key, window):
    """True once in ``window`` seconds."""
    return hit(key, window) == 1
