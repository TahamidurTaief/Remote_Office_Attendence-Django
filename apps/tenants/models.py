import uuid
from django.db import models
from django.conf import settings

from .secrets import EncryptedTextField


class BaseTimestampModel(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class Tenant(BaseTimestampModel):
    STATUS_CHOICES = (
        ('active', 'Active'),
        ('inactive', 'Inactive'),
    )

    uuid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False, db_index=True)
    name = models.CharField(max_length=255)
    slug = models.SlugField(max_length=255, unique=True, db_index=True)
    status = models.CharField(max_length=50, default='active', choices=STATUS_CHOICES)

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        is_new = self.pk is None
        before = {}
        if not is_new:
            try:
                orig = Tenant.objects.get(pk=self.pk)
                from apps.audit.utils import serialize_instance
                before = serialize_instance(orig)
            except Exception:
                pass

        super().save(*args, **kwargs)

        try:
            from apps.audit.services import AuditService
            action = 'created' if is_new else 'updated'
            AuditService.log_model_change(self, action=action, before=before)
        except Exception:
            pass

    def delete(self, *args, **kwargs):
        try:
            from apps.audit.utils import serialize_instance
            before = serialize_instance(self)
        except Exception:
            before = {}

        super().delete(*args, **kwargs)

        try:
            from apps.audit.services import AuditService
            AuditService.log_event(
                action='deleted',
                instance=self,
                before=before,
                object_type=self.__class__.__name__,
                object_id=str(self.pk),
                object_label=str(self)
            )
        except Exception:
            pass


class TenantBaseModel(BaseTimestampModel):
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.PROTECT,
        related_name='%(class)s_related',
        db_index=True
    )

    class Meta:
        abstract = True


class TenantSoftDeleteModel(TenantBaseModel):
    is_trashed = models.BooleanField(default=False, db_index=True)
    trashed_at = models.DateTimeField(null=True, blank=True)
    trashed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='%(class)s_trashed'
    )

    class Meta:
        abstract = True


class TenantMembership(BaseTimestampModel):
    tenant = models.ForeignKey(
        Tenant,
        on_delete=models.CASCADE,
        related_name='memberships'
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='tenant_memberships'
    )
    is_active = models.BooleanField(default=True)

    class Meta:
        unique_together = ('tenant', 'user')

    def __str__(self):
        return f"{self.user} - {self.tenant} ({'Active' if self.is_active else 'Inactive'})"


class TenantTestModel(TenantBaseModel):
    name = models.CharField(max_length=255)

    def __str__(self):
        return self.name


class CompanyConfiguration(TenantBaseModel):
    tenant = models.OneToOneField(
        Tenant,
        on_delete=models.PROTECT,
        related_name='company_configuration',
        db_index=True
    )
    company_name = models.CharField(max_length=255, blank=True)
    timezone = models.CharField(max_length=100, default='Asia/Dhaka')
    date_format = models.CharField(max_length=50, default='DD MMM YYYY')
    time_format = models.CharField(max_length=20, default='12h')
    currency = models.CharField(max_length=20, default='BDT')
    contact_email = models.EmailField(blank=True)
    api_secret = EncryptedTextField(blank=True)

    legal_name = models.CharField(max_length=255, blank=True)
    phone = models.CharField(max_length=60, blank=True)
    address = models.TextField(blank=True)
    website = models.URLField(blank=True)
    tin = models.CharField('TIN', max_length=40, blank=True)
    bin = models.CharField('BIN', max_length=40, blank=True)
    logo = models.ImageField(upload_to='company/', blank=True)
    digit_grouping = models.CharField(
        max_length=10, choices=(('indian', '12,45,000'), ('western', '1,245,000')), default='indian')
    week_start = models.PositiveSmallIntegerField(
        choices=((5, 'Saturday'), (6, 'Sunday'), (0, 'Monday')), default=5)

    class Meta:
        verbose_name = 'Company Configuration'
        verbose_name_plural = 'Company Configurations'

    def __str__(self):
        return f"CompanyConfiguration({self.tenant.name} - {self.timezone})"



class TenantSetting(TenantBaseModel):
    """Values of one settings section. Fields, defaults and limits live in apps/tenants/app_settings.py."""
    section = models.CharField(max_length=40)
    values = models.JSONField(default=dict, blank=True)
    secrets = EncryptedTextField(blank=True)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='+')

    class Meta:
        constraints = [models.UniqueConstraint(fields=['tenant', 'section'], name='uniq_tenant_setting_section')]

    def __str__(self):
        return f'{self.tenant.slug}:{self.section}'


class JobRun(TenantBaseModel):
    """Last runs of the scheduled commands, shown in Settings and used to spot a dead scheduler."""
    name = models.CharField(max_length=60, db_index=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    ok = models.BooleanField(default=False)
    counts = models.JSONField(default=dict, blank=True)
    error = models.CharField(max_length=300, blank=True)

    class Meta:
        ordering = ['-created_at', '-pk']

    def __str__(self):
        return f'{self.name} {self.created_at:%Y-%m-%d %H:%M}'
