"""Short per-user cache for the company-wide dashboard figures. Whatever a person saves themselves shows at once."""
import time
from collections import defaultdict

from django.conf import settings
from django.core.cache import cache
from django.db.models import QuerySet
from django.utils import timezone

from apps.accounts.viewer import viewer_key


def _plain(value):
    """Evaluates querysets and drops defaultdict factories, which cannot be stored."""
    if isinstance(value, QuerySet):
        return list(value)
    if type(value) in (dict, defaultdict):
        return {key: _plain(item) for key, item in value.items()}
    if type(value) in (list, tuple):
        return type(value)(_plain(item) for item in value)
    return value


def forget(user):
    if settings.DASHBOARD_CACHE_SECONDS:
        cache.set(f'dashboard:changed:{user.pk}', time.time_ns(), settings.DASHBOARD_CACHE_SECONDS * 2)


def cached_dashboard_data(user, variant, build, extra=''):
    """``build()`` returns a dict; its querysets are evaluated so a cached page runs no queries for them.

    The key holds the user and the state of their rights, so nobody sees figures outside their own data scope.
    """
    seconds = settings.DASHBOARD_CACHE_SECONDS
    if not seconds:
        return build()
    changed = cache.get(f'dashboard:changed:{user.pk}', 0)
    key = f'dashboard:v2:{viewer_key(user)}:{variant}:{timezone.localdate():%Y%m%d}:{extra}:{changed}'
    data = cache.get(key)
    if data is None:
        data = {name: _plain(value) for name, value in build().items()}
        cache.set(key, data, seconds)
    return data
