"""Publishing, reading, reminding and expiry.

The status in the database is the plan: ``run_due`` in the worker publishes what is scheduled and due, however it got there. Publishing
at once only rings the worker, so that nobody waits for its next round. Whoever turns "scheduled" into "published" sends everything in the
same transaction. A second attempt finds nothing to do, and a failed one leaves nothing behind.
"""
import logging
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from apps.accounts.nav_badges import invalidate_many
from apps.audit.services import AuditService
from apps.notifications import live, outbox
from apps.notifications.models import Notification, OutboxMessage

from . import access
from .models import Announcement, Receipt

logger = logging.getLogger(__name__)
REMIND_AGAIN = timedelta(hours=1)


def submit(item, site):
    """Hands a saved plan to the worker. Without a date it goes out now."""
    now = timezone.now()
    item.status, item.problem, item.site = Announcement.SCHEDULED, '', site
    if item.publish_at is None or item.publish_at < now:
        item.publish_at = now
    with transaction.atomic():
        item.save()
        if item.publish_at <= now:
            outbox.enqueue('announcement', {'announcement': item.pk})
    return item


def run_due():
    """One round of the worker: publish what is due, take down what has expired."""
    now = timezone.now()
    due = Announcement.objects.filter(status=Announcement.SCHEDULED, publish_at__lte=now).order_by('publish_at').values_list('pk', flat=True)
    over = Announcement.objects.filter(status=Announcement.PUBLISHED, expires_at__lte=now).values_list('pk', flat=True)
    done = 0
    for act, keys in ((publish, list(due)), (expire, list(over))):
        for key in keys:
            try:
                done += bool(act(key))
            except Exception:  # one that cannot be published must not hold up the others
                logger.exception('Announcement %s: %s failed. The next round tries again.', key, act.__name__)
    return done


def publish(pk):
    """Sends one announcement that is due. Returns the number of people, or 0 when there was nothing to do."""
    with transaction.atomic():
        now = timezone.now()
        item = Announcement.objects.select_for_update().filter(pk=pk, status=Announcement.SCHEDULED, publish_at__lte=now).first()
        # The status is part of the condition for databases without row locks.
        if item is None or not Announcement.objects.filter(pk=pk, status=Announcement.SCHEDULED).update(
                status=Announcement.PUBLISHED, published_at=now, problem='', updated_at=now):
            return 0
        item.status, item.published_at = Announcement.PUBLISHED, now
        if item.is_expired:  # the worker was off for the whole time it was meant for
            _give_back(item, 'It had expired before it could be published.')
            return 0
        people = list(access.recipients(item).order_by('pk'))
        if not people:
            _give_back(item, 'Nobody in the audience can be reached by its author any more.')
            return 0
        receipts = Receipt.objects.bulk_create([Receipt(announcement=item, user=person, email=_email_state(item, person)) for person in people])
        _tell(item, receipts)
    logger.info('Announcement %s was published to %d people.', pk, len(people))
    return len(people)


def _email_state(item, person):
    if not item.send_email:
        return Receipt.NOT_WANTED
    return Receipt.QUEUED if (person.email or '').strip() else Receipt.NO_ADDRESS


def _tell(item, receipts, reminder=0):
    """One notification each (list, toast and push follow from it) and the email, if it was wanted."""
    urgent = 'Urgent: ' if item.priority == Announcement.URGENT else ''
    label = item.label.lower()
    title = f'{urgent}Reminder to read this {label}' if reminder else f'{urgent}New {label}'
    Notification.objects.bulk_create([
        Notification(recipient_id=receipt.user_id, actor_id=item.author_id, title=title, message=item.title, notif_type=item.kind, link=item.get_absolute_url())
        for receipt in receipts])
    outbox.enqueue_many([
        OutboxMessage(kind='announcement_email', payload={'receipt': receipt.pk, 'reminder': bool(reminder)},
                      unique_key=f'announcement:{item.pk}:{receipt.user_id}:{reminder}')
        for receipt in receipts if receipt.email == Receipt.QUEUED])
    invalidate_many([receipt.user_id for receipt in receipts])


def _give_back(item, problem):
    """Back to the author as a draft, with the reason."""
    Announcement.objects.filter(pk=item.pk).update(status=Announcement.DRAFT, published_at=None, problem=problem)
    if item.author_id:
        Notification.objects.create(recipient_id=item.author_id, title=f'Your {item.label.lower()} was not published', message=f'{item.title}: {problem}',
                                    notif_type=item.kind, link=item.get_absolute_url())


def expire(pk):
    now = timezone.now()
    with transaction.atomic():
        if not Announcement.objects.filter(pk=pk, status=Announcement.PUBLISHED, expires_at__lte=now).update(status=Announcement.EXPIRED, updated_at=now):
            return False
        _settle(Announcement.objects.get(pk=pk))
    return True


def _notifications(item):
    return Notification.objects.filter(notif_type__in=(Announcement.ANNOUNCEMENT, Announcement.NOTICE), link=item.get_absolute_url())


def _settle(item, people=None):
    """Nobody has to look at these notifications any more, so the bell stops counting them."""
    waiting = _notifications(item).filter(is_read=False)
    waiting = waiting if people is None else waiting.filter(recipient__in=people)
    told = set(waiting.values_list('recipient_id', flat=True))
    waiting.update(is_read=True)
    live.changed(told)
    invalidate_many(item.receipts.values_list('user_id', flat=True) if people is None else people)


def after_change(item):
    """A published one was edited: when it is over now, the bell stops counting it."""
    if item.is_expired:
        _settle(item)
    else:
        invalidate_many(item.receipts.values_list('user_id', flat=True))


def mark_read(item, user):
    with transaction.atomic():
        fresh = item.receipts.filter(user=user, read_at__isnull=True).update(read_at=timezone.now())
        _settle(item, [user.pk])
    return bool(fresh)


def unread(user, tenant):
    """Most urgent first, then the oldest."""
    return Announcement.objects.current().filter(
        tenant=tenant, receipts__user=user, receipts__read_at__isnull=True).order_by('-priority', 'published_at', 'pk')


def remind(item, user):
    """Tells everybody again who has not read it. Returns how many that were."""
    now = timezone.now()
    with transaction.atomic():
        waiting = list(access.readers(user, item).filter(read_at__isnull=True, user__is_active=True))
        if not waiting:
            raise ValidationError('Everybody has read it.')
        # In one statement, so that two clicks remind once.
        if not Announcement.objects.current().filter(pk=item.pk).filter(Q(reminded_at__isnull=True) | Q(reminded_at__lte=now - REMIND_AGAIN)).update(
                reminded_at=now, reminders=F('reminders') + 1):
            raise ValidationError('A reminder went out less than an hour ago. Give people a little time.')
        item.refresh_from_db(fields=['reminded_at', 'reminders'])
        _settle(item, [receipt.user_id for receipt in waiting])  # the reminder takes the place of the first notification
        _tell(item, waiting, reminder=item.reminders)
        AuditService.log_event(actor=user, action='updated', instance=item, reason=f'Reminded {len(waiting)} people', after={'reminded': len(waiting)})
    return len(waiting)


def remove(item, user):
    """Deletes it with its receipts, its file and the notifications that would lead nowhere."""
    file, before = item.attachment, {'title': item.title, 'status': item.status, 'author': str(item.author or '')}
    with transaction.atomic():
        told = set(_notifications(item).values_list('recipient_id', flat=True)) | set(item.receipts.values_list('user_id', flat=True))
        _notifications(item).delete()
        AuditService.log_event(actor=user, action='deleted', instance=item, before=before)
        item.delete()
        live.changed(told)
        invalidate_many(told)
        if file:
            transaction.on_commit(lambda: file.storage.delete(file.name))


# ── Handlers of the outbox ───────────────────────────────────────────────


def deliver(payload):
    try:
        publish(payload['announcement'])
    except Exception as problem:  # rolled back as a whole, so trying again is safe
        raise outbox.NotSent from problem


def deliver_email(payload):
    from .emails import build
    try:
        receipt = Receipt.objects.select_related('user', 'announcement__tenant', 'announcement__author').filter(pk=payload['receipt']).first()
        if receipt is None or not receipt.user.is_active or not receipt.user.email or receipt.announcement.is_expired:
            return  # deleted, left or expired in the meantime
        if payload['reminder'] and receipt.read_at:
            return
        message = build(receipt, reminder=payload['reminder'])
    except Exception as problem:
        raise outbox.NotSent from problem
    outbox.send_email(message)
