from django.db import models
from django.conf import settings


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
        ('role_changed', 'Role/Group Changed'),
        ('permission_changed', 'Permission Changed'),
        ('lifecycle_request', 'Lifecycle Transition Request'),
        ('lifecycle_reviewed', 'Lifecycle Request Reviewed'),
        ('crm_leads', 'Leads'),
        ('crm_followups', 'Follow-ups'),
        ('crm_digest', 'Morning Summary'),
        ('crm_quotes', 'Quotations'),
        ('crm_service', 'AMC & Service'),
    ]
    CRM_TYPES = ('crm_leads', 'crm_followups', 'crm_digest', 'crm_quotes', 'crm_service')
    # What people without the notifications module see: their own work.
    PERSONAL_TYPES = ('task_assigned', 'task_completed', 'task_delayed', 'schedule_event', *CRM_TYPES)
    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='notifications'
    )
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

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        recipient_name = self.recipient.email or self.recipient.phone or "Unknown"
        return f"{self.title} → {recipient_name}"

    @property
    def target_url(self):
        """Page the recipient lands on, in the list, the feed and push messages alike."""
        from django.urls import reverse
        if self.link.startswith('/') and not self.link.startswith('//') and '\\' not in self.link:
            return self.link
        if self.notif_type == 'schedule_event':
            return reverse('schedule:month_view')
        if self.notif_type in ('task_assigned', 'task_completed', 'task_delayed'):
            return reverse('staff:my_tasks')
        return reverse('notifications:list')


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
