import logging

from . import outbox
from .models import ActivityLog, Notification

logger = logging.getLogger(__name__)


def send_email_notification(user, subject, message, unique_key=None):
    """
    Hands an email to the background worker and returns at once. ``user`` is a user, an address, or anything with ``email``.
    True means that it will be sent, not that it was. The same ``unique_key`` is sent once.
    """
    email = user if isinstance(user, str) else getattr(user, 'email', None)
    if not email:
        logger.warning("An email has no recipient address and was not sent.")
        return False
    outbox.enqueue('email', {'to': email, 'subject': str(subject), 'message': str(message)}, unique_key)
    return True


def log_activity(actor, verb, target, metadata=None, notify_users=None, email_also=False):
    """
    Generic logging layer dispatch helper.
    Always creates an ActivityLog row.
    If notify_users is provided, creates a Notification row per user.
    If email_also is True, notify_users get an email as well. Nothing here waits for a mail server.
    """
    if metadata is None:
        metadata = {}

    log = ActivityLog.objects.create(
        actor=actor,
        verb=verb,
        target=target,
        metadata=metadata
    )

    if notify_users:
        title = metadata.get('title') or verb.replace('_', ' ').title()
        message = metadata.get('message') or f"{verb} on {target}"
        notif_type = metadata.get('notif_type') or verb[:20]

        Notification.objects.bulk_create([
            Notification(recipient=user, actor=actor, employee=getattr(user, 'employee_profile', None), title=title[:200], message=message,
                         notif_type=notif_type, link=metadata.get('link', '')[:255])
            for user in notify_users if user])

    if email_also and notify_users:
        email_subject = metadata.get('email_subject') or metadata.get('title') or verb.replace('_', ' ').title()
        email_message = metadata.get('email_message') or metadata.get('message') or f"{verb} on {target}"
        for user in notify_users:
            if user:
                send_email_notification(user, email_subject, email_message, unique_key=f'activity:{log.pk}:{user.pk}')

    return log

