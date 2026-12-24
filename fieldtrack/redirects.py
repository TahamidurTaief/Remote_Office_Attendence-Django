"""Where a visitor may be sent back to: a path on this site, whatever the browser or the form says."""
from urllib.parse import urlsplit

from django.utils.http import url_has_allowed_host_and_scheme


def local_path(request, target, fallback='/'):
    """``target`` reduced to path and query when it is on this host, else ``fallback``."""
    target = (target or '').strip()
    if not target or not url_has_allowed_host_and_scheme(target, allowed_hosts={request.get_host()}):
        return fallback
    parts = urlsplit(target)
    path = parts.path or '/'
    if not path.startswith('/') or path.startswith('//') or '\\' in target or any(ord(char) < 32 for char in target):
        return fallback
    return path + (f'?{parts.query}' if parts.query else '')


def came_from(request, fallback=''):
    """The page that holds the button that was pressed."""
    return local_path(request, request.META.get('HTTP_REFERER', ''), fallback)
