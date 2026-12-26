"""Tells an open page cheaply whether there is news, so that asking every ten seconds costs no notification queries.

Every person has a number in the shared cache that changes with their notifications. A page sends the number it saw last. The
number disappears after five minutes, so a change that could not be written to the cache is noticed by then at the latest.
"""
import time

from django.conf import settings
from django.core.cache import cache
from django.db import transaction

SECONDS = 300


def _key(user_id):
    return f'notif-version:{user_id}'


def changed(user_ids):
    """After the commit: a page that asks earlier would remember the new number together with the old rows."""
    user_ids = {user_id for user_id in user_ids if user_id}
    if user_ids:
        transaction.on_commit(lambda: _write(user_ids))


def _write(user_ids):
    from apps.accounts.context_processors import unread_notif_cache_key
    now = time.time_ns()
    if len(user_ids) == 1:
        user_id, = user_ids
        cache.set(_key(user_id), now, SECONDS)
        cache.delete(unread_notif_cache_key(user_id))
        return
    cache.set_many({_key(user_id): now for user_id in user_ids}, SECONDS)
    cache.delete_many([unread_notif_cache_key(user_id) for user_id in user_ids])


def version(user):
    """Read it before the notifications. None when it cannot be trusted: no Redis, or Redis does not answer."""
    if not settings.CACHE_IS_SHARED:
        return None
    key = _key(user.pk)
    number = cache.get(key)
    if number is None:
        number = time.time_ns()
        if not cache.add(key, number, SECONDS):
            number = cache.get(key)
            if number is None:
                return None
    # What a person may see depends on their rights as well.
    return f'{number}.{user.rbac_version}.{int(user.is_superuser)}'
