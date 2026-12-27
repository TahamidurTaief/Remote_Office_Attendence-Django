"""Emails and push messages that are sent after the page was answered.

``enqueue`` writes a row in the transaction of the change it is about: rolled back work announces nothing, and saved work is not
forgotten when the server restarts. ``manage.py run_worker`` sends the rows. The database decides what is sent; Redis only rings a
bell, and without it the worker looks every two seconds.

Nothing is sent twice. A row is marked before it is sent. When it then stays unknown whether it arrived (the connection broke after
the message was handed over, or the server was switched off), it is kept as "unclear" and not tried again. Only a message that
certainly did not leave is retried.
"""
import logging
import random
import smtplib
from datetime import timedelta

from django.conf import settings
from django.core.cache import cache
from django.db import connection, transaction
from django.db.models import Count, F, Min, Q
from django.utils import timezone

from .models import OutboxMessage, WorkerHeartbeat

logger = logging.getLogger(__name__)

MAX_ATTEMPTS = 8  # 30 s, 2 min, 8 min, 32 min, 2 h, 6 h and 6 h apart
FIRST_PAUSE, LONGEST_PAUSE = 30, 6 * 60 * 60
SENDING_LIMIT = timedelta(minutes=10)  # far longer than every timeout together
KEEP_SENT, KEEP_FAILED = timedelta(days=7), timedelta(days=30)
WORKER, BEAT_SECONDS, ALIVE = 'outbox', 15, timedelta(seconds=90)
BELL = 'outbox-bell'


class NotSent(Exception):
    """It certainly did not leave. Try again later."""


class GiveUp(NotSent):
    """It did not leave and never will."""


# ── Writing ──────────────────────────────────────────────────────────────


def enqueue(kind, payload, unique_key=None):
    enqueue_many([OutboxMessage(kind=kind, payload=payload, unique_key=unique_key)])


def enqueue_many(messages):
    if messages:
        # A row with a key that exists already is left out without an error, which would end the transaction around it.
        OutboxMessage.objects.bulk_create(messages, ignore_conflicts=True)
        transaction.on_commit(ring)


def enqueue_pushes(notifications):
    from .web_push import ALLOWED_PUSH_NOTIFICATION_TYPES, private_key
    if private_key():
        enqueue_many([
            OutboxMessage(kind='web_push', payload={'notification': row.pk}, unique_key=f'push:{row.pk}') for row in notifications
            if row.pk and row.notif_type in ALLOWED_PUSH_NOTIFICATION_TYPES and row.actor_id != row.recipient_id])
    _enqueue_app_pushes(notifications)


def _enqueue_app_pushes(notifications):
    from apps.accounts.models import AppDevice
    from .app_push import CHANNELS, account
    rows = [row for row in notifications if row.pk and row.notif_type in CHANNELS and row.actor_id != row.recipient_id]
    if rows and account():
        devices = AppDevice.objects.filter(user_id__in={row.recipient_id for row in rows}, is_active=True).exclude(push_token='')
        phones = dict(devices.values_list('user_id', 'pk'))
        enqueue_many([
            OutboxMessage(kind='app_push', payload={'notification': row.pk, 'device': phones[row.recipient_id]}, unique_key=f'app-push:{row.pk}')
            for row in rows if row.recipient_id in phones])


def ring():
    if hasattr(cache, 'ring'):
        cache.ring(BELL)


def wait(stop):
    """Until there may be something to do. ``stop`` is a threading.Event."""
    if not hasattr(cache, 'wait_for_ring') or cache.wait_for_ring(BELL, 5) is None:
        stop.wait(2)


# ── Sending ──────────────────────────────────────────────────────────────


def claim():
    """Takes the next message that is due, or returns None. Two workers never get the same one."""
    while True:
        now = timezone.now()
        with transaction.atomic():
            due = OutboxMessage.objects.filter(status=OutboxMessage.PENDING, next_try__lte=now).order_by('next_try', 'pk')
            if connection.features.has_select_for_update_skip_locked:
                due = due.select_for_update(skip_locked=True)
            message = due.first()
            if message is None:
                return None
            # The status is part of the condition for databases without row locks.
            if OutboxMessage.objects.filter(pk=message.pk, status=OutboxMessage.PENDING).update(
                    status=OutboxMessage.SENDING, claimed_at=now, attempts=F('attempts') + 1):
                message.attempts += 1
                return message


def deliver_next():
    """Sends one message. False when nothing is due."""
    message = claim()
    if message is None:
        return False
    try:
        if message.kind not in HANDLERS:
            raise NotSent('unknown kind')  # written by a newer version during a deployment
        HANDLERS[message.kind](message.payload)
    except NotSent as problem:
        final = isinstance(problem, GiveUp) or message.attempts >= MAX_ATTEMPTS
        if final:
            _finish(message, OutboxMessage.FAILED, problem)
        else:
            pause = min(FIRST_PAUSE * 4 ** (message.attempts - 1), LONGEST_PAUSE) * random.uniform(1, 1.2)
            _save(message, status=OutboxMessage.PENDING, next_try=timezone.now() + timedelta(seconds=pause), error=_name(problem))
        logger.warning('%s was not sent (%s), attempt %d%s', message, _name(problem), message.attempts, ', given up' if final else '')
    except Exception as problem:
        _finish(message, OutboxMessage.UNCLEAR, problem)
        logger.error('%s was interrupted (%s) and may have arrived. It is not sent again.', message, _name(problem))
    else:
        _finish(message, OutboxMessage.SENT)
    return True


def drain():
    """Sends everything that is due and returns how many messages that were."""
    count = 0
    while deliver_next():
        count += 1
    return count


def _name(problem):
    cause = problem.__cause__ or problem
    code = getattr(cause, 'smtp_code', '')
    return f'{type(cause).__name__} {code}'.strip() if cause is not problem else str(problem) if isinstance(problem, NotSent) else type(problem).__name__


def _save(message, **values):
    OutboxMessage.objects.filter(pk=message.pk, status=OutboxMessage.SENDING).update(**values)


def _finish(message, status, problem=None):
    values = {'status': status, 'finished_at': timezone.now(), 'error': _name(problem)[:200] if problem else ''}
    if status == OutboxMessage.SENT:
        values['payload'] = {}  # addresses and one-time links are not kept longer than needed
    _save(message, **values)


def _email(payload):
    from django.core.mail import EmailMessage
    try:
        message = EmailMessage(' '.join(payload['subject'].split()), payload['message'], settings.DEFAULT_FROM_EMAIL, [payload['to']])
    except KeyError as problem:
        raise GiveUp from problem
    send_email(message)


def send_email(message):
    """Hands one message to the mail server and tells apart what certainly did not leave. For handlers."""
    from django.core.mail import get_connection
    try:
        mail_server = message.connection = get_connection()
        message.message()
    except ValueError as problem:  # an impossible address or header
        raise GiveUp from problem
    except Exception as problem:
        raise NotSent from problem
    try:
        mail_server.open()
    except Exception as problem:
        raise NotSent from problem
    try:
        message.send()
    except (smtplib.SMTPResponseException, smtplib.SMTPRecipientsRefused, smtplib.SMTPNotSupportedError, ConnectionRefusedError) as problem:
        raise NotSent from problem  # the server said no
    finally:
        try:
            mail_server.close()
        except Exception:
            pass  # the message is handed over by now


def _web_push(payload):
    """One message for every device, so that a device that does not answer is retried alone."""
    from .models import Notification, WebPushSubscription
    try:
        row = Notification.objects.filter(pk=payload['notification']).first()
        if row is not None:
            enqueue_many([OutboxMessage(kind='web_push_device', payload={'notification': row.pk, 'device': device}, unique_key=f'push:{row.pk}:{device}')
                          for device in WebPushSubscription.objects.filter(user_id=row.recipient_id, is_active=True).values_list('pk', flat=True)])
    except Exception as problem:
        raise NotSent from problem


def _web_push_device(payload):
    from .models import Notification, WebPushSubscription
    from .web_push import notification_payload, push
    try:
        row = Notification.objects.filter(pk=payload['notification']).first()
        device = WebPushSubscription.objects.filter(pk=payload['device'], is_active=True).first()
    except Exception as problem:
        raise NotSent from problem
    if row is not None and device is not None and device.user_id == row.recipient_id:
        push(device, notification_payload(row))


def _app_push(payload):
    from apps.accounts.models import AppDevice
    from . import app_push
    from .models import Notification
    try:
        row = Notification.objects.filter(pk=payload['notification']).first()
        device = AppDevice.objects.filter(pk=payload['device'], is_active=True, user__is_active=True).exclude(push_token='').first()
    except Exception as problem:
        raise NotSent from problem
    # Signed out, or somebody else signed in on this phone meanwhile: not theirs to see. Read in the open app: no news any more.
    if row is not None and device is not None and device.user_id == row.recipient_id and not row.is_read:
        app_push.push(device, row)


def _announcement(payload):
    from apps.announcements.services import deliver
    deliver(payload)


def _announcement_email(payload):
    from apps.announcements.services import deliver_email
    deliver_email(payload)


HANDLERS = {'email': _email, 'web_push': _web_push, 'web_push_device': _web_push_device, 'app_push': _app_push,
            'announcement': _announcement, 'announcement_email': _announcement_email}


# ── Looking after it ─────────────────────────────────────────────────────


def beat(started_at):
    WorkerHeartbeat.objects.update_or_create(name=WORKER, defaults={'started_at': started_at, 'seen_at': timezone.now()})


def tidy():
    now = timezone.now()
    lost = OutboxMessage.objects.filter(status=OutboxMessage.SENDING, claimed_at__lt=now - SENDING_LIMIT).update(
        status=OutboxMessage.UNCLEAR, finished_at=now, error='The worker stopped while sending')
    if lost:
        logger.error('%d messages were interrupted while sending. They are not sent again.', lost)
    OutboxMessage.objects.filter(status=OutboxMessage.SENT, finished_at__lt=now - KEEP_SENT).delete()
    OutboxMessage.objects.filter(status__in=(OutboxMessage.FAILED, OutboxMessage.UNCLEAR), finished_at__lt=now - KEEP_FAILED).delete()


def state():
    """What Settings shows about the worker."""
    now = timezone.now()
    last = WorkerHeartbeat.objects.filter(name=WORKER).first()
    day = now - timedelta(days=1)
    counts = OutboxMessage.objects.aggregate(
        waiting=Count('pk', filter=Q(status__in=(OutboxMessage.PENDING, OutboxMessage.SENDING))),
        oldest=Min('created_at', filter=Q(status=OutboxMessage.PENDING)),
        retrying=Count('pk', filter=Q(status=OutboxMessage.PENDING, attempts__gt=0)),
        sent=Count('pk', filter=Q(status=OutboxMessage.SENT, finished_at__gte=day)),
        failed=Count('pk', filter=Q(status=OutboxMessage.FAILED)),
        unclear=Count('pk', filter=Q(status=OutboxMessage.UNCLEAR)))
    problems = OutboxMessage.objects.exclude(error='').exclude(status=OutboxMessage.SENT).order_by('-pk')[:5]
    return {**counts, 'last': last, 'alive': bool(last and now - last.seen_at < ALIVE), 'problems': list(problems)}
