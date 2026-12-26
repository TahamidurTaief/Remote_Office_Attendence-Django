import uuid

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.urls import reverse
from django.utils import timezone

from apps.tenants.models import TenantBaseModel


class AnnouncementQuerySet(models.QuerySet):
    def current(self):
        """Published and not expired. The date decides, so nothing stays visible when the worker is late."""
        now = timezone.now()
        return self.filter(status=Announcement.PUBLISHED).filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))

    def for_reader(self, user):
        """What was addressed to ``user`` and is still valid."""
        return self.current().filter(receipts__user=user)


class Announcement(TenantBaseModel):
    ANNOUNCEMENT, NOTICE = 'announcement', 'notice'
    KINDS = [(ANNOUNCEMENT, 'Announcement'), (NOTICE, 'Notice')]
    GENERAL = 'general'
    TYPES = [('holiday', 'Holiday'), ('working_day', 'Working day'), ('policy', 'Policy'), (GENERAL, 'General')]
    NORMAL, IMPORTANT, URGENT = 1, 2, 3
    PRIORITIES = [(NORMAL, 'Normal'), (IMPORTANT, 'Important'), (URGENT, 'Urgent')]
    EVERYONE, BRANCHES, DEPARTMENTS, PEOPLE = 'everyone', 'branches', 'departments', 'people'
    AUDIENCES = [(EVERYONE, 'Everyone'), (BRANCHES, 'Branches'), (DEPARTMENTS, 'Departments'), (PEOPLE, 'Chosen people')]
    DRAFT, SCHEDULED, PUBLISHED, EXPIRED = 'draft', 'scheduled', 'published', 'expired'
    STATUSES = [(DRAFT, 'Draft'), (SCHEDULED, 'Scheduled'), (PUBLISHED, 'Published'), (EXPIRED, 'Expired')]

    uid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)  # recognises it when a backup is restored
    title = models.CharField(max_length=160)
    body = models.TextField('Text')
    kind = models.CharField(max_length=20, choices=KINDS, default=ANNOUNCEMENT)
    type = models.CharField('Type of notice', max_length=20, choices=TYPES, default=GENERAL)
    priority = models.PositiveSmallIntegerField(choices=PRIORITIES, default=NORMAL)
    attachment = models.FileField(upload_to='announcements/%Y/%m/', blank=True)
    attachment_name = models.CharField(max_length=200, blank=True)
    effective_from = models.DateField(null=True, blank=True)
    effective_to = models.DateField(null=True, blank=True)
    publish_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name='announcements')
    audience = models.CharField(max_length=20, choices=AUDIENCES, default=EVERYONE)
    branches = models.ManyToManyField('branches.Branch', blank=True, related_name='+')
    departments = models.ManyToManyField('employees.Department', blank=True, related_name='+')
    people = models.ManyToManyField('employees.EmployeeProfile', blank=True, related_name='+')
    send_email = models.BooleanField('Send it by email too', default=False)

    status = models.CharField(max_length=12, choices=STATUSES, default=DRAFT, editable=False)
    published_at = models.DateTimeField(null=True, blank=True, editable=False)
    problem = models.CharField(max_length=200, blank=True, editable=False, help_text='Why the worker did not publish it.')
    site = models.URLField(blank=True, editable=False, help_text='Address of the application for links in emails, which are written without a request.')
    reminded_at = models.DateTimeField(null=True, blank=True, editable=False)
    reminders = models.PositiveSmallIntegerField(default=0, editable=False)

    objects = AnnouncementQuerySet.as_manager()

    class Meta:
        ordering = ['-published_at', '-pk']
        indexes = [models.Index(fields=['status', 'publish_at'], name='announce_due'),
                   models.Index(fields=['status', 'expires_at'], name='announce_expiry')]

    def __str__(self):
        return self.title

    def get_absolute_url(self):
        return reverse('announcements:detail', args=[self.pk])

    @property
    def label(self):
        """Announcement, Holiday notice, Policy notice, Notice ..."""
        if self.kind == self.ANNOUNCEMENT:
            return 'Announcement'
        return 'Notice' if self.type == self.GENERAL else f'{self.get_type_display()} notice'

    @property
    def icon(self):
        if self.kind == self.ANNOUNCEMENT:
            return 'megaphone'
        return {'holiday': 'sun', 'working_day': 'briefcase', 'policy': 'shield-check'}.get(self.type, 'clipboard-list')

    @property
    def is_public(self):
        """It has gone out, so the audience is fixed."""
        return self.status in (self.PUBLISHED, self.EXPIRED)

    @property
    def is_expired(self):
        return self.status == self.EXPIRED or self.status == self.PUBLISHED and self.expires_at is not None and self.expires_at <= timezone.now()

    @property
    def is_waiting(self):
        """It is due, and the worker has not taken it yet."""
        return self.status == self.SCHEDULED and self.publish_at is not None and self.publish_at <= timezone.now()

    @property
    def state(self):
        return 'Expired' if self.is_expired else 'Being published' if self.is_waiting else self.get_status_display()

    @property
    def state_colour(self):
        return {'Published': 'success', 'Scheduled': 'info', 'Being published': 'info'}.get(self.state, 'neutral')


class Receipt(models.Model):
    """One person an announcement was sent to. Written once, when it is published."""
    NOT_WANTED, QUEUED, NO_ADDRESS = '', 'queued', 'no_address'
    EMAIL = [(NOT_WANTED, 'No email wanted'), (QUEUED, 'Handed to the worker'), (NO_ADDRESS, 'No email address')]
    announcement = models.ForeignKey(Announcement, on_delete=models.CASCADE, related_name='receipts')
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='announcement_receipts')
    read_at = models.DateTimeField(null=True, blank=True)
    email = models.CharField(max_length=12, choices=EMAIL, default=NOT_WANTED, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['announcement', 'user'], name='one_receipt_per_person')]
        indexes = [models.Index(fields=['user', 'read_at'], name='receipt_user_unread')]

    def __str__(self):
        return f'{self.announcement_id} → {self.user_id}'
