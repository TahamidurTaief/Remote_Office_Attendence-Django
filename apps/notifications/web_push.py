import os
import json
import logging
from urllib.parse import urlparse

from django.conf import settings
from django.urls import reverse
from django.utils import timezone
from pywebpush import webpush, WebPushException

logger = logging.getLogger(__name__)

ALLOWED_PUSH_NOTIFICATION_TYPES = {
    'schedule_event',
    'task_assigned',
    'task_completed',
    'task_delayed',
    'task_updated',
    'task_submitted',
    'task_approved',
    'task_rejected',
    'crm_leads',
    'crm_followups',
    'crm_digest',
    'crm_quotes',
    'crm_service',
    'announcement',
    'notice',
}


def private_key():
    return getattr(settings, 'WEB_PUSH_PRIVATE_KEY', '') or os.getenv('WEB_PUSH_PRIVATE_KEY', '')


def never_left(problem):
    """True when a requests ConnectionError happened before the message was handed over."""
    import requests
    from urllib3.exceptions import ConnectTimeoutError, NewConnectionError
    reason = getattr(problem.args[0] if problem.args else None, 'reason', None)
    return isinstance(problem, requests.exceptions.ConnectTimeout) or isinstance(reason, (NewConnectionError, ConnectTimeoutError))


def push(subscription, payload_data, ttl=86400, timeout=10):
    """Sends one message. True when the push service took it, False when there is nobody to send it to.

    Raises ``NotSent`` when it certainly did not leave and may be tried again, ``GiveUp`` when that is pointless, and lets every
    other error through: then nobody knows.
    """
    import requests
    from .outbox import GiveUp, NotSent
    key = private_key()
    if not key or not subscription or not subscription.is_active or not subscription.endpoint:
        return False
    subject = getattr(settings, 'WEB_PUSH_SUBJECT', '') or os.getenv('WEB_PUSH_SUBJECT', '')
    try:
        response = webpush(
            subscription_info={'endpoint': subscription.endpoint, 'keys': {'p256dh': subscription.p256dh, 'auth': subscription.auth}},
            data=json.dumps(payload_data) if isinstance(payload_data, dict) else payload_data if isinstance(payload_data, str) else '',
            vapid_private_key=key,
            vapid_claims={'sub': subject if subject.startswith(('mailto:', 'https://')) else f'mailto:{subject}'},
            ttl=ttl, timeout=timeout)
        status = getattr(response, 'status_code', 200)
    except WebPushException as problem:
        status = getattr(problem, 'status_code', None) or getattr(getattr(problem, 'response', None), 'status_code', None)
        if status is None:  # keys that cannot be used
            raise GiveUp from problem
    except requests.exceptions.ConnectionError as problem:
        if never_left(problem):
            raise NotSent from problem
        raise
    except requests.exceptions.RequestException:
        raise
    except Exception as problem:  # it failed before anything was sent, as with a key that cannot be read
        raise GiveUp from problem
    if status in (404, 410):  # the browser withdrew it
        subscription.is_active = False
        subscription.save(update_fields=['is_active'])
        return False
    if status == 429 or status >= 500:
        raise NotSent(f'Push service answered {status}')
    if status not in (200, 201, 202):
        raise GiveUp(f'Push service answered {status}')
    subscription.last_seen_at = timezone.now()
    subscription.save(update_fields=['last_seen_at'])
    return True


def send_web_push(subscription, payload_data, ttl=86400, timeout=10):
    """One attempt at once, for scheduled commands. Never raises."""
    try:
        return push(subscription, payload_data, ttl, timeout)
    except Exception as problem:
        logger.warning('Web push delivery failed: %s', type(problem).__name__)
        return False


DEFAULT_PUSH_URL = '/staff/home/'
DEFAULT_PUSH_ICON = '/static/icons/icon-192.png'
DEFAULT_PUSH_BADGE = '/static/icons/icon-monochrome.png'


def sanitize_push_url(url: str, fallback: str = DEFAULT_PUSH_URL) -> str:
    """Return a safe same-origin relative path, or fallback for missing/external URLs."""
    if not isinstance(url, str):
        return fallback
    cleaned = url.strip()
    if not cleaned or not cleaned.startswith('/') or cleaned.startswith('//') or '\\' in cleaned:
        return fallback
    parsed = urlparse(cleaned)
    if parsed.scheme or parsed.netloc:
        return fallback
    return cleaned


def build_push_payload(title: str, body: str = '', url: str = DEFAULT_PUSH_URL, tag: str = None, **extra) -> dict:
    """Build a standardized Web Push payload with sanitized same-origin URL and brand icons."""
    safe_url = sanitize_push_url(url)
    payload = {
        'title': title or 'FieldTrack Alert',
        'body': body or '',
        'url': safe_url,
        'tag': tag or 'ft-notif-push',
        'icon': DEFAULT_PUSH_ICON,
        'badge': DEFAULT_PUSH_BADGE,
    }
    payload.update(extra)
    return payload


def notification_payload(notification):
    safe_url = sanitize_push_url(notification.target_url)
    body_text = notification.message or notification.title
    return build_push_payload(
        title=notification.title,
        body=body_text,
        url=safe_url,
        tag=f'ft-notif-{notification.id}',
        id=notification.id,
        type=notification.notif_type,
        message=body_text,
        redirect_url=safe_url,
    )
