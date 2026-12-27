"""Where a person is signed in: at most once in the Android app and once in a browser.

The app is recognised by a secret it made itself and keeps on the phone. It sends the secret as the cookie ``ft_app_device``, which
pages cannot read. A password sign-in with that cookie registers the phone (``AppDevice``), and the session lives only as long as the
same phone presents the same secret. The name "SigntechApp" in the user agent alone gives nobody a long session, and a copied session
cookie is worth nothing without the secret.
"""
import hashlib
import re
from datetime import timedelta

from django.contrib.sessions.models import Session
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import constant_time_compare

from .models import AppDevice, CustomUser, UserSession

COOKIE = 'ft_app_device'
APP_SESSION = timedelta(days=30)
_SECRET = re.compile(r'[A-Za-z0-9_-]{43,128}')


def _hash(secret):
    return hashlib.sha256(secret.encode()).hexdigest()


def _secret(request):
    secret = request.COOKIES.get(COOKIE, '')
    return secret if _SECRET.fullmatch(secret) else ''


def start(request, user, device_id, browser, ip):
    """After ``login()``: writes down the new session and ends the earlier one of the same kind."""
    now = timezone.now()
    secret = _secret(request) if 'SigntechApp/' in browser else ''
    with transaction.atomic():
        CustomUser.objects.select_for_update().filter(pk=user.pk).first()  # two sign-ins at once must not both stay
        kind = UserSession.APP if secret else UserSession.WEB
        end(UserSession.objects.filter(user=user, kind=kind))
        device = None
        if secret:
            device = AppDevice.objects.select_for_update().filter(token_hash=_hash(secret)).first()
            if device is not None:  # whoever used this phone before
                end(UserSession.objects.filter(app_device=device))
            device, _ = AppDevice.objects.update_or_create(
                token_hash=_hash(secret), defaults={'user': user, 'name': browser[:250], 'push_token': '', 'is_active': True})
        return UserSession.objects.create(
            user=user, kind=kind, app_device=device, device_id=device_id, session_key=request.session.session_key,
            browser=browser, ip=ip, login_time=now, last_activity=now, is_active=True)


def end(sessions, in_use=False):
    """Ends these sessions. The phones among them get no more notifications.

    ``in_use``: the running request still has the session open and signs out itself; deleting it underneath would answer 400."""
    rows = list(sessions.filter(is_active=True).values_list('pk', 'session_key', 'app_device_id'))
    if not rows:
        return 0
    with transaction.atomic():
        UserSession.objects.filter(pk__in=[pk for pk, _, _ in rows]).update(is_active=False, logout_time=timezone.now())
        if not in_use:
            Session.objects.filter(session_key__in=[key for _, key, _ in rows if key]).delete()
        AppDevice.objects.filter(pk__in=[device for _, _, device in rows if device]).update(is_active=False, push_token='')
    return len(rows)


def end_all(user):
    """For a new password and for an account that was switched off: app and browser alike."""
    return end(UserSession.objects.filter(user=user))


def is_valid(session, request):
    now = timezone.now()
    if session.kind == UserSession.APP:
        device = session.app_device
        return bool(device and device.is_active and device.user_id == session.user_id and now - session.login_time < APP_SESSION
                    and constant_time_compare(device.token_hash, _hash(_secret(request))))
    idle = timedelta(minutes=getattr(request.user, 'idle_timeout_minutes', 30))
    return not session.last_activity or now - session.last_activity <= idle
