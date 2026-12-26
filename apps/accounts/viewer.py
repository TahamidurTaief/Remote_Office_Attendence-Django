"""Whose figures are these? Everything kept for one person must be asked for by the same person with the same rights.

A cache key that only holds the user goes on showing the old figures after a right is taken away or a team changes.
"""
import time

from django.core.cache import cache
from django.db import transaction

_PEOPLE = 'generation:people'


def people_changed():
    """Somebody moved to another branch, department or manager, joined or left: who sees whom may be different now."""
    transaction.on_commit(lambda: cache.set(_PEOPLE, time.time_ns(), 3600))


def viewer_key(user):
    """The person, their rights, their company and the state of the staff list, as a part of a cache key."""
    from apps.audit.context import request_memo
    from apps.tenants.context import _tenant_context
    memo = request_memo()
    people = memo.get(_PEOPLE)
    if people is None:
        people = memo[_PEOPLE] = cache.get(_PEOPLE, 0)
    tenant = _tenant_context.get()
    return f'{user.pk}.{user.rbac_version}.{int(user.is_superuser)}.{tenant.pk if tenant else ""}.{people}'
