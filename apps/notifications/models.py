from django.db import models
from django.conf import settings

from apps.audit.context import get_current_user


class NotificationQuerySet(models.QuerySet):
    def bulk_create(self, objs, *args, **kwargs):
        """Saves many at once; Django sends no signal for that, so the feed and web push are told here."""
        from .signals import announce
        objs = list(objs)
        for row in objs:
            row.note_actor()
        rows = super().bulk_create(objs, *args, **kwargs)
        announce(rows)
        return rows


class Notification(models.Model):
    NOTIF_TYPES = [
        ('check_in', 'Check In'),
        ('check_out', 'Check Out'),
        ('field_visit', 'Field Visit'),
        ('schedule_event', 'Schedule Event'),
        ('late', 'Late Alert'),
        ('missing', 'Missing Employee'),
        ('document_expiry', 'Document Expiry'),
        ('task_assigned', 'Task Assigned'),
        ('task_completed', 'Task Completed'),
        ('task_delayed', 'Task Delayed'),
        ('task_updated', 'Task Updated'),
        ('task_submitted', 'Task Submitted for Review'),
        ('task_approved', 'Task Approved'),
        ('task_rejected', 'Task Rejected'),
        ('project_activity', 'Project Activity'),
        ('role_changed', 'Role/Group Changed'),
        ('permission_changed', 'Permission Changed'),
        ('lifecycle_request', 'Lifecycle Transition Request'),
        ('lifecycle_reviewed', 'Lifecycle Request Reviewed'),
        ('crm_leads', 'Leads'),
        ('crm_followups', 'Follow-ups'),
        ('crm_digest', 'Morning Summary'),
        ('crm_quotes', 'Quotations'),
        ('crm_service', 'AMC & Service'),
        ('announcement', 'Announcement'),
        ('notice', 'Notice'),
    ]
    CRM_TYPES = ('crm_leads', 'crm_followups', 'crm_digest', 'crm_quotes', 'crm_service')
    # What people without the notifications module see: their own work.
    TASK_TYPES = ('task_assigned', 'task_completed', 'task_delayed', 'task_updated', 'task_submitted', 'task_approved', 'task_rejected')
    BOARD_TYPES = ('announcement', 'notice')  # nobody can mute these
    PERSONAL_TYPES = (*TASK_TYPES, 'project_activity', 'schedule_event', *CRM_TYPES, *BOARD_TYPES)
    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='notifications'
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+',
        help_text='Who did it. Nobody gets a toast or push message about their own work.')
    employee = models.ForeignKey(
        'employees.EmployeeProfile',
        on_delete=models.SET_NULL,
        null=True, blank=True
    )
    title = models.CharField(max_length=200)
    message = models.TextField(blank=True)
    notif_type = models.CharField(max_length=50, choices=NOTIF_TYPES)
    link = models.CharField(max_length=255, blank=True, help_text='Local page this notification opens.')
    is_read = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = NotificationQuerySet.as_manager()

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['recipient', 'is_read'], name='notif_recipient_read')]

    def __str__(self):
        recipient_name = self.recipient.email or self.recipient.phone or "Unknown"
        return f"{self.title} → {recipient_name}"

    def note_actor(self):
        """Whoever's request this is did it, unless the code says otherwise."""
        if self.actor_id is None:
            self.actor = get_current_user()

    def save(self, *args, **kwargs):
        if self._state.adding:
            self.note_actor()
        super().save(*args, **kwargs)

    @property
    def target_url(self):
        """Page the recipient lands on, in the list, the feed and push messages alike."""
        from django.urls import reverse
        if self.link.startswith('/') and not self.link.startswith('//') and '\\' not in self.link:
            return self.link
        if self.notif_type == 'schedule_event':
            return reverse('schedule:month_view')
        if self.notif_type in self.TASK_TYPES:
            return reverse('staff:my_tasks')
        return reverse('notifications:list')

    @property
    def open_url(self):
        """Where a toast or a notification on the phone leads: a check-out reminder goes straight to the check-out."""
        if self.notif_type == 'missing':
            return '/attendance/forgot-checkout/' if 'correction' in (self.message or '').lower() else '/staff/check-in/'
        return self.target_url


from django.contrib.contenttypes.models import ContentType
from django.contrib.contenttypes.fields import GenericForeignKey


class ActivityLog(models.Model):
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='activity_logs'
    )
    verb = models.CharField(max_length=100)
    target_content_type = models.ForeignKey(
        ContentType,
        on_delete=models.CASCADE,
        null=True, blank=True
    )
    target_object_id = models.PositiveIntegerField(null=True, blank=True)
    target = GenericForeignKey('target_content_type', 'target_object_id')
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        actor_name = self.actor.email or self.actor.phone if self.actor else "System"
        return f"{actor_name} {self.verb} on {self.target} at {self.created_at}"


from django.utils import timezone

class AuditLog(models.Model):
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='audit_logs'
    )
    action = models.CharField(max_length=100, db_index=True)
    target_type = models.CharField(max_length=100, blank=True)
    target_id = models.CharField(max_length=100, blank=True)
    summary = models.TextField(blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    metadata = models.JSONField(default=dict, blank=True)
    timestamp = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        db_table = 'audit_log'
        ordering = ['-timestamp']
        indexes = [
            models.Index(fields=['actor', 'action', 'timestamp']),
            models.Index(fields=['action', 'timestamp']),
        ]

    def __str__(self):
        actor_str = self.actor.email if (self.actor and self.actor.email) else 'System'
        return f"[{self.action}] by {actor_str} at {self.timestamp}"


def log_audit(actor, action, target=None, summary='', ip=None, metadata=None):
    if hasattr(actor, 'user') and hasattr(actor, 'META'):
        req = actor
        actor = getattr(req, 'user', None)
        if not ip:
            from apps.accounts.views import get_client_ip
            ip = get_client_ip(req)

    target_type = ''
    target_id = ''
    if target:
        target_type = target.__class__.__name__
        target_id = str(getattr(target, 'pk', getattr(target, 'id', '')))

    real_actor = actor if (actor and getattr(actor, 'is_authenticated', False)) else None

    return AuditLog.objects.create(
        actor=real_actor,
        action=action,
        target_type=target_type,
        target_id=target_id,
        summary=summary,
        ip_address=ip or '',
        metadata=metadata or {},
        timestamp=timezone.now()
    )


class WebPushSubscription(models.Model):
    tenant = models.ForeignKey(
        'tenants.Tenant',
        on_delete=models.CASCADE,
        related_name='web_push_subscriptions',
        db_index=True
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='web_push_subscriptions',
        db_index=True
    )
    endpoint = models.TextField()
    endpoint_hash = models.CharField(max_length=64, unique=True, db_index=True)
    p256dh = models.CharField(max_length=255)
    auth = models.CharField(max_length=255)
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    last_seen_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = 'notifications_webpushsubscription'
        ordering = ['-updated_at']
        indexes = [
            models.Index(fields=['tenant', 'user', 'is_active']),
            models.Index(fields=['endpoint_hash']),
        ]

    def __str__(self):
        status = 'active' if self.is_active else 'inactive'
        masked_hash = f"{self.endpoint_hash[:8]}..." if self.endpoint_hash else 'none'
        return f"WebPushSubscription(user_id={self.user_id}, tenant_id={self.tenant_id}, hash={masked_hash}, status={status})"

    def __repr__(self):
        return self.__str__()


class OutboxMessage(models.Model):
    """Something to send that must not make a person wait. Written with the change it is about, sent by ``run_worker``."""
    PENDING, SENDING, SENT, FAILED, UNCLEAR = 'pending', 'sending', 'sent', 'failed', 'unclear'
    STATUS = [
        (PENDING, 'Waiting'), (SENDING, 'Being sent'), (SENT, 'Sent'), (FAILED, 'Given up'),
        (UNCLEAR, 'Interrupted while sending'),  # it may have arrived, so it is not sent again
    ]
    kind = models.CharField(max_length=40)
    payload = models.JSONField(default=dict, help_text='Emptied once it is sent.')
    status = models.CharField(max_length=10, choices=STATUS, default=PENDING)
    attempts = models.PositiveSmallIntegerField(default=0)
    next_try = models.DateTimeField(default=timezone.now)
    unique_key = models.CharField(max_length=120, unique=True, null=True, blank=True, help_text='The same key is sent once.')
    claimed_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    error = models.CharField(max_length=200, blank=True, help_text='Kind of problem, never an address or a message text.')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=['status', 'next_try'], name='outbox_due')]

    def __str__(self):
        return f'{self.kind} #{self.pk} ({self.status})'


class WorkerHeartbeat(models.Model):
    """Last sign of life of a background process, shown under Settings > Scheduled Jobs."""
    name = models.CharField(max_length=40, unique=True)
    started_at = models.DateTimeField()
    seen_at = models.DateTimeField()

    def __str__(self):
        return f'{self.name} {self.seen_at:%Y-%m-%d %H:%M:%S}'
