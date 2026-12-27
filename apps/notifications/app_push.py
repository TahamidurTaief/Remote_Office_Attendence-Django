"""Notifications on phones with the Android app, through Firebase Cloud Messaging (HTTP v1).

The background worker sends them from the outbox. ``FCM_SERVICE_ACCOUNT`` holds the service account as JSON or as base64 of that
JSON. Without it nothing is queued, and an open app shows its news itself.
"""
import base64
import functools
import json
import logging
import threading

from django.conf import settings

from .web_push import never_left, sanitize_push_url

logger = logging.getLogger(__name__)

SCOPE = 'https://www.googleapis.com/auth/firebase.messaging'
TIMEOUT = 10
# Kind of notification -> channel of the app (Channels.java). What is not listed is not worth a sound on a phone.
CHANNELS = {
    **dict.fromkeys(('announcement', 'notice'), 'announcements'),
    **dict.fromkeys(('missing', 'late'), 'attendance'),
    **dict.fromkeys(('task_assigned', 'task_completed', 'task_delayed', 'task_updated', 'task_submitted', 'task_approved',
                     'task_rejected', 'schedule_event', 'crm_leads', 'crm_followups', 'crm_digest', 'crm_quotes', 'crm_service'), 'tasks'),
}
_lock = threading.Lock()


@functools.lru_cache(maxsize=1)
def _read(raw):
    """The credentials, or None. Never logs what it read."""
    from google.oauth2 import service_account
    try:
        text = raw if raw.lstrip().startswith('{') else base64.b64decode(raw, validate=True).decode()
        info = json.loads(text)
        return info['project_id'], service_account.Credentials.from_service_account_info(info, scopes=[SCOPE])
    except Exception as problem:
        logger.error('FCM_SERVICE_ACCOUNT cannot be used (%s). Phones get no notifications.', type(problem).__name__)
        return None


def account():
    raw = (getattr(settings, 'FCM_SERVICE_ACCOUNT', '') or '').strip()
    return _read(raw) if raw else None


def _access_token(credentials):
    from google.auth.transport.requests import Request
    with _lock:  # the worker has several threads
        if not credentials.valid:
            credentials.refresh(functools.partial(Request(), timeout=TIMEOUT))
        return credentials.token


def build_message(token, notification):
    """Every message is one the person sees, which is what high priority is allowed for."""
    return {'message': {
        'token': token,
        'notification': {'title': notification.title, 'body': (notification.message or notification.title)[:1000]},
        'data': {'url': sanitize_push_url(notification.open_url), 'id': str(notification.pk), 'type': notification.notif_type},
        'android': {
            'priority': 'HIGH',
            'ttl': '86400s',
            'notification': {'channel_id': CHANNELS.get(notification.notif_type, 'tasks'), 'tag': f'ft-notif-{notification.pk}'},
        },
    }}


def _token_is_dead(response):
    if response.status_code == 404:
        return True
    try:
        details = response.json()['error'].get('details', [])
    except (ValueError, KeyError, TypeError, AttributeError):
        return False
    return any(item.get('errorCode') in ('UNREGISTERED', 'SENDER_ID_MISMATCH') for item in details if isinstance(item, dict))


def push(device, notification):
    """Sends one message. Raises like ``web_push.push``: NotSent may be tried again, GiveUp not, anything else is unclear."""
    import requests
    from .outbox import GiveUp, NotSent
    found = account()
    if not found:
        raise GiveUp('Firebase is not set up')
    project, credentials = found
    try:
        access = _access_token(credentials)
    except Exception as problem:
        raise NotSent from problem
    try:
        response = requests.post(f'https://fcm.googleapis.com/v1/projects/{project}/messages:send', timeout=TIMEOUT,
                                 headers={'Authorization': f'Bearer {access}'}, json=build_message(device.push_token, notification))
    except requests.exceptions.ConnectionError as problem:
        if never_left(problem):
            raise NotSent from problem
        raise
    status = response.status_code
    if status == 200:
        return
    if _token_is_dead(response):  # the app was removed from the phone
        type(device).objects.filter(pk=device.pk, push_token=device.push_token).update(push_token='')
        return
    if status in (401, 429) or status >= 500:
        if status == 401:
            credentials.token = None  # ask for a new one next time
        raise NotSent(f'Firebase answered {status}')
    raise GiveUp(f'Firebase answered {status}')
