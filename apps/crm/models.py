"""CRM data. Every row belongs to a tenant; rows people can delete go to the trash first."""
import uuid
from decimal import Decimal

from django.conf import settings
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Q
from django.db.models.functions import Upper
from django.urls import reverse
from django.utils import timezone

from apps.tenants.models import TenantBaseModel, TenantSoftDeleteModel
from apps.tenants.secrets import EncryptedTextField

EMPLOYEE = 'employees.Employee'
PERCENT = [MinValueValidator(0), MaxValueValidator(100)]


def _money(**extra):
    return models.DecimalField(max_digits=14, decimal_places=2, default=Decimal('0'), **extra)


def _percent(**extra):
    return models.DecimalField(max_digits=5, decimal_places=2, default=Decimal('0'), validators=PERCENT, **extra)


def _fk(to, name, on_delete=models.SET_NULL, **extra):
    if on_delete is models.SET_NULL:
        extra = {'null': True, 'blank': True, **extra}
    return models.ForeignKey(to, on_delete=on_delete, related_name=name, **extra)


class ConfigModel(TenantBaseModel):
    """``uid`` identifies a row across a backup and its restore on another server."""
    uid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)

    class Meta:
        abstract = True


class LiveQuerySet(models.QuerySet):
    def live(self):
        return self.filter(is_trashed=False)


class RecordModel(TenantSoftDeleteModel):
    """Something people create and may delete (into the trash)."""
    uid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    created_by = _fk(settings.AUTH_USER_MODEL, '%(class)s_created')

    objects = LiveQuerySet.as_manager()

    class Meta:
        abstract = True

    def delete(self, *args, hard=False, **kwargs):
        if not hard:
            raise RuntimeError('Move CRM records to the trash with services.records.trash().')
        return super().delete(*args, **kwargs)


# --- Configuration -------------------------------------------------------------------------------

class BusinessUnit(ConfigModel):
    """One line of business. It owns exactly one pipeline: its stages."""
    code = models.SlugField(max_length=20)
    name = models.CharField(max_length=80)
    quote_prefix = models.CharField(max_length=6)
    website = models.URLField(blank=True)
    phone = models.CharField(max_length=60, blank=True)
    email = models.EmailField(blank=True)
    lead_fields = models.JSONField(default=list, blank=True,
                                   help_text='Extra questions on a lead: [{"key", "label", "type", "choices"}].')
    survey_checklist = models.JSONField(default=list, blank=True)
    quote_terms = models.TextField('Quotation terms', blank=True)
    won_needs_quote = models.BooleanField('Winning needs an accepted quotation', default=False)
    creates_project = models.BooleanField('Offer to create a project after a win', default=False)
    is_active = models.BooleanField('Active', default=True)
    sort_order = models.PositiveSmallIntegerField('Order', default=0)

    class Meta:
        ordering = ['sort_order', 'name']
        constraints = [
            models.UniqueConstraint(fields=['tenant', 'code'], name='crm_unit_code'),
            models.UniqueConstraint(fields=['tenant', 'quote_prefix'], name='crm_unit_prefix'),
        ]

    def __str__(self):
        return self.name


class UnitMember(ConfigModel):
    """Who receives leads of a unit. Cities narrow it down; empty means everywhere."""
    unit = _fk(BusinessUnit, 'members', models.CASCADE)
    employee = _fk(EMPLOYEE, 'crm_memberships', models.CASCADE)
    cities = models.CharField(max_length=300, blank=True, help_text='Comma separated. Empty: every city.')
    receives_leads = models.BooleanField(default=True)
    last_assigned_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['unit', 'employee']
        constraints = [models.UniqueConstraint(fields=['unit', 'employee'], name='crm_member_once')]

    def __str__(self):
        return f'{self.employee} in {self.unit}'


class PipelineStage(ConfigModel):
    REQUIRABLE = (
        ('amount', 'Amount'), ('expected_close', 'Expected close date'), ('contact', 'Contact'), ('next_step', 'Next step'),
        ('survey', 'Completed site survey'), ('quotation', 'Sent quotation'),
    )
    unit = _fk(BusinessUnit, 'stages', models.CASCADE)
    name = models.CharField(max_length=60)
    sort_order = models.PositiveSmallIntegerField(default=0)
    probability = models.PositiveSmallIntegerField(default=0, validators=PERCENT)
    is_won = models.BooleanField(default=False)
    is_lost = models.BooleanField(default=False)
    required_fields = models.JSONField(default=list, blank=True)
    sla_days = models.PositiveSmallIntegerField(null=True, blank=True)

    class Meta:
        ordering = ['unit', 'sort_order', 'pk']
        constraints = [
            models.UniqueConstraint(fields=['unit', 'name'], name='crm_stage_name'),
            models.CheckConstraint(condition=~Q(is_won=True, is_lost=True), name='crm_stage_one_outcome'),
        ]

    def __str__(self):
        return self.name

    @property
    def is_closed(self):
        return self.is_won or self.is_lost


class LeadSource(ConfigModel):
    code = models.SlugField(max_length=40)
    name = models.CharField(max_length=80)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['name']
        constraints = [models.UniqueConstraint(fields=['tenant', 'code'], name='crm_source_code')]

    def __str__(self):
        return self.name


class LostReason(ConfigModel):
    name = models.CharField(max_length=80)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['name']
        constraints = [models.UniqueConstraint(fields=['tenant', 'name'], name='crm_lost_reason')]

    def __str__(self):
        return self.name


class Tag(ConfigModel):
    name = models.CharField(max_length=40)

    class Meta:
        ordering = ['name']
        constraints = [models.UniqueConstraint(fields=['tenant', 'name'], name='crm_tag_name')]

    def __str__(self):
        return self.name


# --- Customers -----------------------------------------------------------------------------------

class Account(RecordModel):
    TYPES = (('corporate', 'Corporate'), ('government', 'Government'), ('education', 'Education'), ('hospital', 'Hospital'),
             ('contractor', 'Contractor'), ('dealer', 'Dealer'), ('individual', 'Individual'), ('other', 'Other'))
    CREDIT = (('ok', 'Good'), ('watch', 'Watch'), ('hold', 'On hold'))

    name = models.CharField(max_length=200)
    account_type = models.CharField('Type', max_length=20, choices=TYPES, default='corporate')
    sector = models.CharField(max_length=80, blank=True)
    phone = models.CharField(max_length=20, blank=True, db_index=True)
    email = models.EmailField(blank=True)
    website = models.URLField(blank=True)
    address = models.TextField(blank=True)
    city = models.CharField(max_length=80, blank=True)
    region = models.CharField(max_length=80, blank=True)
    tin = models.CharField('TIN', max_length=40, blank=True)
    bin = models.CharField('BIN', max_length=40, blank=True)
    parent = _fk('self', 'children', verbose_name='Parent company')
    owner = _fk(EMPLOYEE, 'crm_accounts')
    credit_status = models.CharField(max_length=10, choices=CREDIT, default='ok')
    notes = models.TextField(blank=True)
    tags = models.ManyToManyField(Tag, blank=True, related_name='accounts')

    class Meta:
        ordering = ['name']
        indexes = [models.Index(fields=['tenant', 'is_trashed', 'name']), models.Index(fields=['tenant', 'owner']),
                   models.Index(Upper('name'), 'tenant', name='crm_account_same_name')]

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        return reverse('crm:account_detail', args=[self.pk])


class Contact(RecordModel):
    CHANNELS = (('phone', 'Phone'), ('whatsapp', 'WhatsApp'), ('email', 'Email'))

    account = _fk(Account, 'contacts')
    name = models.CharField(max_length=150)
    designation = models.CharField(max_length=100, blank=True)
    email = models.EmailField(blank=True, db_index=True)
    preferred_channel = models.CharField(max_length=10, choices=CHANNELS, default='phone')
    is_decision_maker = models.BooleanField('Decision maker', default=False)
    do_not_contact = models.BooleanField('Do not contact', default=False)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ['name']
        indexes = [models.Index(fields=['tenant', 'is_trashed', 'name']), models.Index(Upper('email'), 'tenant', name='crm_contact_same_email')]

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        return reverse('crm:contact_detail', args=[self.pk])

    @property
    def phone(self):
        numbers = self.phones.all()
        return numbers[0].number if numbers else ''


class ContactPhone(ConfigModel):
    contact = _fk(Contact, 'phones', models.CASCADE)
    number = models.CharField(max_length=20, db_index=True)
    is_whatsapp = models.BooleanField(default=False)
    is_primary = models.BooleanField(default=False)

    class Meta:
        ordering = ['-is_primary', 'pk']
        constraints = [models.UniqueConstraint(fields=['contact', 'number'], name='crm_contact_phone')]

    def __str__(self):
        return self.number


# --- Leads and deals -----------------------------------------------------------------------------

class Lead(RecordModel):
    NEW, CONTACTED, QUALIFIED, CONVERTED, LOST = 'new', 'contacted', 'qualified', 'converted', 'lost'
    STATUSES = ((NEW, 'New'), (CONTACTED, 'Contacted'), (QUALIFIED, 'Qualified'), (CONVERTED, 'Converted'), (LOST, 'Lost'))
    OPEN = (NEW, CONTACTED, QUALIFIED)
    PRIORITIES = (('normal', 'Normal'), ('high', 'High'), ('low', 'Low'))

    unit = _fk(BusinessUnit, 'leads', models.PROTECT, verbose_name='Business unit')
    source = _fk(LeadSource, 'leads')
    name = models.CharField('Contact name', max_length=150)
    company = models.CharField(max_length=200, blank=True)
    phone = models.CharField(max_length=20, blank=True, db_index=True)
    has_whatsapp = models.BooleanField('Uses WhatsApp', default=False)
    email = models.EmailField(blank=True, db_index=True)
    city = models.CharField(max_length=80, blank=True)
    address = models.CharField(max_length=300, blank=True)
    requirement = models.TextField(blank=True)
    details = models.JSONField(default=dict, blank=True)
    budget = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True, validators=[MinValueValidator(0)])
    priority = models.CharField(max_length=10, choices=PRIORITIES, default='normal')
    status = models.CharField(max_length=12, choices=STATUSES, default=NEW)
    score = models.PositiveSmallIntegerField(default=0)
    owner = _fk(EMPLOYEE, 'crm_leads')
    branch = _fk('branches.Branch', 'crm_leads')
    tags = models.ManyToManyField(Tag, blank=True, related_name='leads')

    utm = models.JSONField(default=dict, blank=True)
    consent = models.BooleanField('Agreed to be contacted', default=False)
    repeat_count = models.PositiveSmallIntegerField(default=0)
    last_enquiry_at = models.DateTimeField(default=timezone.now)

    assigned_at = models.DateTimeField(null=True, blank=True)
    response_due_at = models.DateTimeField(null=True, blank=True)
    responded_at = models.DateTimeField(null=True, blank=True)
    overdue_alert_at = models.DateTimeField(null=True, blank=True)
    stale_alert_at = models.DateTimeField(null=True, blank=True)
    last_activity_at = models.DateTimeField(default=timezone.now)
    next_followup_at = models.DateTimeField(null=True, blank=True)
    no_answer_count = models.PositiveSmallIntegerField(default=0)

    lost_reason = _fk(LostReason, 'leads')
    converted_at = models.DateTimeField(null=True, blank=True)
    account = _fk(Account, 'leads')
    contact = _fk(Contact, 'leads')

    class Meta:
        ordering = ['-created_at', '-pk']
        indexes = [
            models.Index(fields=['tenant', 'is_trashed', '-created_at']),
            models.Index(fields=['tenant', 'status', 'unit']),
            models.Index(fields=['tenant', 'owner', 'status']),
            models.Index(fields=['status', 'response_due_at']),
            models.Index(fields=['tenant', 'next_followup_at']),
            models.Index(Upper('email'), 'tenant', name='crm_lead_same_email'),
        ]

    def __str__(self):
        return f'{self.name} ({self.company})' if self.company else self.name

    def get_absolute_url(self):
        return reverse('crm:lead_detail', args=[self.pk])

    @property
    def is_open(self):
        return self.status in self.OPEN

    @property
    def waits_for_response(self):
        return self.is_open and self.responded_at is None

    @property
    def is_response_overdue(self):
        return bool(self.waits_for_response and self.response_due_at and self.response_due_at < timezone.now())

    def detail_rows(self):
        return [(field['label'], self.details.get(field['key'])) for field in self.unit.lead_fields
                if self.details.get(field['key']) not in (None, '')]


class Opportunity(RecordModel):
    name = models.CharField(max_length=200)
    unit = _fk(BusinessUnit, 'opportunities', models.PROTECT, verbose_name='Business unit')
    stage = _fk(PipelineStage, 'opportunities', models.PROTECT)
    account = _fk(Account, 'opportunities', models.PROTECT)
    contact = _fk(Contact, 'opportunities')
    lead = models.OneToOneField(Lead, on_delete=models.SET_NULL, null=True, blank=True, related_name='opportunity')
    source = _fk(LeadSource, 'opportunities')
    owner = _fk(EMPLOYEE, 'crm_opportunities')
    branch = _fk('branches.Branch', 'crm_opportunities')
    amount = _money(blank=True, validators=[MinValueValidator(0)])
    probability = models.PositiveSmallIntegerField(default=0, validators=PERCENT)
    expected_close = models.DateField(null=True, blank=True)
    next_step = models.CharField(max_length=200, blank=True)
    requirement = models.TextField(blank=True)
    details = models.JSONField(default=dict, blank=True)
    tags = models.ManyToManyField(Tag, blank=True, related_name='opportunities')

    stage_changed_at = models.DateTimeField(default=timezone.now)
    last_activity_at = models.DateTimeField(default=timezone.now)
    next_followup_at = models.DateTimeField(null=True, blank=True)
    stale_alert_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    lost_reason = _fk(LostReason, 'opportunities')
    lost_note = models.CharField(max_length=300, blank=True)
    project = _fk('projects.Project', 'crm_opportunities')

    class Meta:
        verbose_name = 'deal'
        ordering = ['-created_at', '-pk']
        indexes = [
            models.Index(fields=['tenant', 'unit', 'stage', '-stage_changed_at']),
            models.Index(fields=['tenant', 'owner', 'stage']),
            models.Index(fields=['tenant', 'is_trashed', 'closed_at']),
        ]

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        return reverse('crm:opportunity_detail', args=[self.pk])

    @property
    def is_open(self):
        return not self.stage.is_closed

    @property
    def days_in_stage(self):
        return (timezone.now() - self.stage_changed_at).days

    @property
    def is_stage_overdue(self):
        return bool(self.is_open and self.stage.sla_days and self.days_in_stage > self.stage.sla_days)

    @property
    def weighted_amount(self):
        return (self.amount * self.probability / 100).quantize(Decimal('0.01'))


# --- Catalogue -----------------------------------------------------------------------------------

class ProductCategory(ConfigModel):
    unit = _fk(BusinessUnit, 'categories', models.CASCADE)
    name = models.CharField(max_length=100)

    class Meta:
        ordering = ['unit', 'name']
        verbose_name_plural = 'product categories'
        constraints = [models.UniqueConstraint(fields=['unit', 'name'], name='crm_category_name')]

    def __str__(self):
        return self.name


class Product(RecordModel):
    unit = _fk(BusinessUnit, 'products', models.PROTECT, verbose_name='Business unit')
    category = _fk(ProductCategory, 'products')
    sku = models.CharField('Model / SKU', max_length=60)
    name = models.CharField(max_length=200)
    brand = models.CharField(max_length=80, blank=True)
    description = models.TextField(blank=True)
    specs = models.JSONField('Specifications', default=dict, blank=True)
    unit_label = models.CharField('Sold per', max_length=20, default='pcs')
    tax_percent = _percent(verbose_name='VAT %')
    warranty_months = models.PositiveSmallIntegerField(default=0)
    is_active = models.BooleanField('Can be quoted', default=True)

    class Meta:
        ordering = ['name']
        indexes = [models.Index(fields=['tenant', 'unit', 'is_active']), models.Index(Upper('sku'), 'tenant', name='crm_product_same_sku')]
        constraints = [models.UniqueConstraint(fields=['tenant', 'sku'], name='crm_product_sku')]

    def __str__(self):
        return f'{self.sku} {self.name}'

    def get_absolute_url(self):
        return reverse('crm:product_edit', args=[self.pk])

    def price_on(self, day=None):
        """Price valid on ``day``; None means the price is given on request."""
        day = day or timezone.localdate()
        valid = [row for row in self.prices.all() if row.valid_from <= day]
        return max(valid, key=lambda row: row.valid_from).price if valid else None


class ProductPrice(ConfigModel):
    product = _fk(Product, 'prices', models.CASCADE)
    price = _money(validators=[MinValueValidator(0)])
    valid_from = models.DateField(default=timezone.localdate)

    class Meta:
        ordering = ['-valid_from']
        constraints = [models.UniqueConstraint(fields=['product', 'valid_from'], name='crm_price_day')]

    def __str__(self):
        return f'{self.price} from {self.valid_from}'


# --- Quotations ----------------------------------------------------------------------------------

class NumberSequence(ConfigModel):
    """Last number used per prefix and year; read and raised under a row lock."""
    prefix = models.CharField(max_length=10)
    year = models.PositiveSmallIntegerField()
    last = models.PositiveIntegerField(default=0)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['tenant', 'prefix', 'year'], name='crm_sequence')]

    def __str__(self):
        return f'{self.prefix}-{self.year}-{self.last:04d}'


class Quotation(RecordModel):
    DRAFT, PENDING, APPROVED, SENT = 'draft', 'pending', 'approved', 'sent'
    ACCEPTED, REJECTED, EXPIRED = 'accepted', 'rejected', 'expired'
    STATUSES = ((DRAFT, 'Draft'), (PENDING, 'Waiting for approval'), (APPROVED, 'Approved'), (SENT, 'Sent'),
                (ACCEPTED, 'Accepted'), (REJECTED, 'Rejected'), (EXPIRED, 'Expired'))

    number = models.CharField(max_length=30)
    version = models.PositiveSmallIntegerField(default=1)
    unit = _fk(BusinessUnit, 'quotations', models.PROTECT, verbose_name='Business unit')
    opportunity = _fk(Opportunity, 'quotations', verbose_name='Deal')
    account = _fk(Account, 'quotations', models.PROTECT)
    contact = _fk(Contact, 'quotations')
    owner = _fk(EMPLOYEE, 'crm_quotations')
    subject = models.CharField(max_length=200)
    status = models.CharField(max_length=10, choices=STATUSES, default=DRAFT)
    issue_date = models.DateField('Date', default=timezone.localdate)
    valid_until = models.DateField()
    discount_percent = _percent(verbose_name='Extra discount %')
    terms = models.TextField(blank=True)
    internal_note = models.TextField(blank=True)

    subtotal = _money(editable=False)
    discount_total = _money(editable=False)
    tax_total = _money(editable=False)
    grand_total = _money(editable=False)

    workflow = _fk('workflow.WorkflowInstance', 'crm_quotations')
    approved_by = _fk(settings.AUTH_USER_MODEL, 'crm_quotations_approved')
    approved_at = models.DateTimeField(null=True, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_note = models.CharField(max_length=300, blank=True)

    class Meta:
        ordering = ['-created_at', '-pk']
        indexes = [models.Index(fields=['tenant', 'is_trashed', 'status', '-created_at']),
                   models.Index(fields=['status', 'valid_until'])]
        constraints = [models.UniqueConstraint(fields=['tenant', 'number'], name='crm_quote_number')]

    def __str__(self):
        return self.number

    def get_absolute_url(self):
        return reverse('crm:quotation_detail', args=[self.pk])

    @property
    def is_editable(self):
        return self.status == self.DRAFT

    @property
    def label(self):
        return f'{self.number} v{self.version}' if self.version > 1 else self.number


class QuotationLine(ConfigModel):
    quotation = _fk(Quotation, 'lines', models.CASCADE)
    product = _fk(Product, 'quotation_lines', models.PROTECT, null=True, blank=True)
    sort_order = models.PositiveSmallIntegerField(default=0)
    description = models.CharField(max_length=300)
    details = models.TextField(blank=True)
    quantity = models.DecimalField(max_digits=10, decimal_places=2, default=1, validators=[MinValueValidator(Decimal('0.01'))])
    unit_label = models.CharField(max_length=20, default='pcs')
    unit_price = _money(validators=[MinValueValidator(0)])
    discount_percent = _percent()
    tax_percent = _percent()
    net = _money(editable=False)
    tax = _money(editable=False)

    class Meta:
        ordering = ['sort_order', 'pk']
        constraints = [models.CheckConstraint(condition=Q(quantity__gt=0), name='crm_line_quantity')]

    def __str__(self):
        return self.description


class QuotationVersion(ConfigModel):
    """What the customer was sent. Never changed afterwards."""
    quotation = _fk(Quotation, 'versions', models.CASCADE)
    version = models.PositiveSmallIntegerField()
    snapshot = models.JSONField()
    created_by = _fk(settings.AUTH_USER_MODEL, 'crm_quote_versions')

    class Meta:
        ordering = ['-version']
        constraints = [models.UniqueConstraint(fields=['quotation', 'version'], name='crm_quote_version')]

    def __str__(self):
        return f'{self.quotation} v{self.version}'

    def save(self, *args, **kwargs):
        if self.pk and not self._state.adding:
            raise RuntimeError('Quotation versions are read-only.')
        super().save(*args, **kwargs)


# --- Work with customers -------------------------------------------------------------------------

class Activity(ConfigModel):
    """The timeline: calls, notes and what the system did."""
    KINDS = (('call', 'Call'), ('whatsapp', 'WhatsApp'), ('email', 'Email'), ('meeting', 'Meeting'), ('visit', 'Site visit'),
             ('note', 'Note'), ('system', 'System'))
    OUTCOMES = (('connected', 'Spoke with them'), ('no_answer', 'No answer'), ('busy', 'Busy, call back'),
                ('wrong_number', 'Wrong number'))
    CONTACTING = ('call', 'whatsapp', 'email', 'meeting', 'visit')

    kind = models.CharField(max_length=10, choices=KINDS, default='note')
    outcome = models.CharField(max_length=15, choices=OUTCOMES, blank=True)
    summary = models.CharField(max_length=300)
    body = models.TextField(blank=True)
    happened_at = models.DateTimeField(default=timezone.now)
    actor = _fk(settings.AUTH_USER_MODEL, 'crm_activities')
    lead = _fk(Lead, 'activities', models.CASCADE, null=True, blank=True)
    opportunity = _fk(Opportunity, 'activities', models.CASCADE, null=True, blank=True)
    account = _fk(Account, 'activities', models.CASCADE, null=True, blank=True)
    contact = _fk(Contact, 'activities', models.CASCADE, null=True, blank=True)

    class Meta:
        ordering = ['-happened_at', '-pk']
        verbose_name_plural = 'activities'
        indexes = [
            models.Index(fields=['tenant', '-happened_at']),
            models.Index(fields=['lead', '-happened_at']),
            models.Index(fields=['opportunity', '-happened_at']),
            models.Index(fields=['account', '-happened_at']),
        ]

    def __str__(self):
        return self.summary

    @property
    def actor_name(self):
        if self.actor is None:
            return 'System'
        person = getattr(self.actor, 'employee_master', None)
        if person:
            return person.get_full_name()
        profile = getattr(self.actor, 'employee_profile', None)
        return getattr(profile, 'full_name', '') or self.actor.email or 'Administrator'


class FollowUp(RecordModel):
    OPEN, DONE, CANCELLED = 'open', 'done', 'cancelled'
    STATUSES = ((OPEN, 'Open'), (DONE, 'Done'), (CANCELLED, 'Cancelled'))

    title = models.CharField(max_length=200)
    due_at = models.DateTimeField()
    assignee = _fk(EMPLOYEE, 'crm_followups')
    status = models.CharField(max_length=10, choices=STATUSES, default=OPEN)
    done_at = models.DateTimeField(null=True, blank=True)
    reminded_at = models.DateTimeField(null=True, blank=True)
    lead = _fk(Lead, 'followups', models.CASCADE, null=True, blank=True)
    opportunity = _fk(Opportunity, 'followups', models.CASCADE, null=True, blank=True)
    account = _fk(Account, 'followups', models.CASCADE, null=True, blank=True)

    class Meta:
        ordering = ['due_at', 'pk']
        indexes = [models.Index(fields=['tenant', 'assignee', 'status', 'due_at']), models.Index(fields=['status', 'due_at'])]

    def __str__(self):
        return self.title

    @property
    def parent(self):
        return self.lead or self.opportunity or self.account

    @property
    def is_overdue(self):
        return self.status == self.OPEN and self.due_at < timezone.now()

    def get_absolute_url(self):
        return self.parent.get_absolute_url() if self.parent else reverse('crm:followups')


class SiteSurvey(RecordModel):
    STATUSES = (('scheduled', 'Scheduled'), ('done', 'Done'), ('cancelled', 'Cancelled'))

    opportunity = _fk(Opportunity, 'surveys', models.CASCADE, verbose_name='Deal')
    engineer = _fk(EMPLOYEE, 'crm_surveys')
    scheduled_at = models.DateTimeField()
    address = models.CharField(max_length=300, blank=True)
    status = models.CharField(max_length=10, choices=STATUSES, default='scheduled')
    checklist = models.JSONField(default=dict, blank=True)
    findings = models.TextField(blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    schedule_event = _fk('schedule.ScheduleEvent', 'crm_surveys', editable=False)

    class Meta:
        ordering = ['-scheduled_at']
        indexes = [models.Index(fields=['tenant', 'engineer', 'status'])]

    def __str__(self):
        return f'Survey: {self.opportunity}'

    def get_absolute_url(self):
        return reverse('crm:survey_detail', args=[self.pk])


class AMCContract(RecordModel):
    ACTIVE, EXPIRED, CANCELLED, RENEWED = 'active', 'expired', 'cancelled', 'renewed'
    STATUSES = ((ACTIVE, 'Active'), (EXPIRED, 'Expired'), (CANCELLED, 'Cancelled'), (RENEWED, 'Renewed'))

    number = models.CharField(max_length=30)
    unit = _fk(BusinessUnit, 'contracts', models.PROTECT, verbose_name='Business unit')
    account = _fk(Account, 'contracts', models.PROTECT)
    contact = _fk(Contact, 'contracts')
    opportunity = _fk(Opportunity, 'contracts', verbose_name='Deal')
    title = models.CharField(max_length=200)
    equipment = models.TextField('Equipment covered', blank=True)
    start_date = models.DateField()
    end_date = models.DateField()
    value = _money(validators=[MinValueValidator(0)])
    visits_per_year = models.PositiveSmallIntegerField(default=4, validators=[MinValueValidator(0), MaxValueValidator(52)])
    sla_hours = models.PositiveSmallIntegerField('Response within (hours)', default=48, validators=[MinValueValidator(1)])
    status = models.CharField(max_length=10, choices=STATUSES, default=ACTIVE)
    owner = _fk(EMPLOYEE, 'crm_contracts')
    engineer = _fk(EMPLOYEE, 'crm_contracts_served', verbose_name='Service engineer')
    renewed_from = models.OneToOneField('self', on_delete=models.SET_NULL, null=True, blank=True, related_name='renewed_to')
    renewal_alerts = models.JSONField(default=list, blank=True)

    class Meta:
        verbose_name = 'AMC contract'
        ordering = ['end_date', 'pk']
        indexes = [models.Index(fields=['tenant', 'status', 'end_date'])]
        constraints = [
            models.UniqueConstraint(fields=['tenant', 'number'], name='crm_amc_number'),
            models.CheckConstraint(condition=Q(end_date__gt=models.F('start_date')), name='crm_amc_dates'),
        ]

    def __str__(self):
        return f'{self.number} {self.title}'

    def get_absolute_url(self):
        return reverse('crm:contract_detail', args=[self.pk])

    @property
    def days_left(self):
        return (self.end_date - timezone.localdate()).days


def signature_path(instance, filename):
    return f'crm/{instance.tenant_id}/signatures/{uuid.uuid4().hex}.png'


class AMCVisit(RecordModel):
    STATUSES = (('planned', 'Planned'), ('done', 'Done'), ('cancelled', 'Cancelled'))

    contract = _fk(AMCContract, 'visits', models.CASCADE)
    sequence = models.PositiveSmallIntegerField()
    due_date = models.DateField()
    engineer = _fk(EMPLOYEE, 'crm_visits')
    status = models.CharField(max_length=10, choices=STATUSES, default='planned')
    report = models.TextField(blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    signed_by = models.CharField(max_length=120, blank=True)
    signature = models.ImageField(upload_to=signature_path, blank=True)
    schedule_event = _fk('schedule.ScheduleEvent', 'crm_visits', editable=False)

    class Meta:
        ordering = ['due_date', 'pk']
        indexes = [models.Index(fields=['tenant', 'status', 'due_date'])]
        constraints = [models.UniqueConstraint(fields=['contract', 'sequence'], name='crm_visit_sequence')]

    def __str__(self):
        return f'{self.contract.number} visit {self.sequence}'

    def get_absolute_url(self):
        return reverse('crm:visit_detail', args=[self.pk])

    @property
    def is_overdue(self):
        return self.status == 'planned' and self.due_date < timezone.localdate()


class ServiceTicket(RecordModel):
    OPEN_STATES = ('open', 'in_progress')
    STATUSES = (('open', 'Open'), ('in_progress', 'In progress'), ('resolved', 'Resolved'), ('closed', 'Closed'))
    PRIORITIES = (('normal', 'Normal'), ('high', 'High'), ('urgent', 'Urgent'), ('low', 'Low'))

    number = models.CharField(max_length=30)
    account = _fk(Account, 'tickets', models.PROTECT)
    contract = _fk(AMCContract, 'tickets', verbose_name='AMC contract')
    contact = _fk(Contact, 'tickets')
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    priority = models.CharField(max_length=10, choices=PRIORITIES, default='normal')
    status = models.CharField(max_length=12, choices=STATUSES, default='open')
    engineer = _fk(EMPLOYEE, 'crm_tickets')
    due_at = models.DateTimeField()
    resolution = models.TextField(blank=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    overdue_alert_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at', '-pk']
        indexes = [models.Index(fields=['tenant', 'status', 'due_at']), models.Index(fields=['tenant', 'engineer', 'status'])]
        constraints = [models.UniqueConstraint(fields=['tenant', 'number'], name='crm_ticket_number')]

    def __str__(self):
        return f'{self.number} {self.title}'

    def get_absolute_url(self):
        return reverse('crm:ticket_detail', args=[self.pk])

    @property
    def is_overdue(self):
        return self.status in self.OPEN_STATES and self.due_at < timezone.now()


def attachment_path(instance, filename):
    extension = filename.rsplit('.', 1)[-1].lower()
    return f'crm/{instance.tenant_id}/files/{uuid.uuid4().hex}.{extension}'


class Attachment(RecordModel):
    PARENTS = ('lead', 'opportunity', 'account', 'survey', 'visit', 'ticket')

    file = models.FileField(upload_to=attachment_path)
    name = models.CharField(max_length=200)
    size = models.PositiveIntegerField(default=0)
    lead = _fk(Lead, 'attachments', models.CASCADE, null=True, blank=True)
    opportunity = _fk(Opportunity, 'attachments', models.CASCADE, null=True, blank=True)
    account = _fk(Account, 'attachments', models.CASCADE, null=True, blank=True)
    survey = _fk(SiteSurvey, 'attachments', models.CASCADE, null=True, blank=True)
    visit = _fk(AMCVisit, 'attachments', models.CASCADE, null=True, blank=True)
    ticket = _fk(ServiceTicket, 'attachments', models.CASCADE, null=True, blank=True)

    class Meta:
        ordering = ['-created_at', '-pk']

    def __str__(self):
        return self.name

    @property
    def is_image(self):
        return self.file.name.lower().endswith(('.jpg', '.jpeg', '.png', '.webp'))


# --- Personal and inbound ------------------------------------------------------------------------

class SavedView(ConfigModel):
    user = _fk(settings.AUTH_USER_MODEL, 'crm_saved_views', models.CASCADE)
    page = models.CharField(max_length=30)
    name = models.CharField(max_length=60)
    query = models.CharField(max_length=1000, blank=True)
    is_shared = models.BooleanField(default=False)

    class Meta:
        ordering = ['name']
        constraints = [models.UniqueConstraint(fields=['user', 'page', 'name'], name='crm_saved_view')]

    def __str__(self):
        return self.name


class InboundKey(ConfigModel):
    """Lets one website send leads. The secret signs requests, so it is stored encrypted, not hashed."""
    name = models.CharField(max_length=80)
    key_id = models.CharField(max_length=40, unique=True)
    secret = EncryptedTextField(blank=True, default='')
    previous_secret = EncryptedTextField(blank=True, default='')
    previous_valid_until = models.DateTimeField(null=True, blank=True)
    unit = _fk(BusinessUnit, 'inbound_keys', models.CASCADE, verbose_name='Business unit')
    source = _fk(LeadSource, 'inbound_keys', models.PROTECT)
    is_active = models.BooleanField(default=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    accepted_count = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name


class InboundRequest(ConfigModel):
    """Remembers nonces and idempotency keys, so a repeated request never creates a second lead."""
    key = _fk(InboundKey, 'requests', models.CASCADE)
    nonce = models.CharField(max_length=80)
    idempotency_key = models.CharField(max_length=100, blank=True)
    lead = _fk(Lead, 'inbound_requests')

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['key', 'nonce'], name='crm_inbound_nonce'),
            models.UniqueConstraint(fields=['key', 'idempotency_key'], condition=~Q(idempotency_key=''),
                                    name='crm_inbound_idempotency'),
        ]

    def __str__(self):
        return f'{self.key} {self.created_at}'
