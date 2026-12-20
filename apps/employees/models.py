import uuid
from datetime import timedelta
from django.db import models
from django.conf import settings
from django.utils import timezone
from django.core.exceptions import ValidationError
from apps.branches.models import Branch
from imagekit.models import ProcessedImageField
from imagekit.processors import ResizeToFit, Transpose

class EmployeeProfileQuerySet(models.QuerySet):
    def active_operational(self):
        return self.filter(is_active=True).exclude(master_employee__is_trashed=True).exclude(master_employee__status='archived')

class EmployeeProfileManager(models.Manager):
    def get_queryset(self):
        return EmployeeProfileQuerySet(self.model, using=self._db)

    def active_operational(self):
        return self.get_queryset().active_operational()

class EmployeeProfile(models.Model):
    objects = EmployeeProfileManager()

    TRACKING_INTERVAL_CHOICES = (
        (-1, 'Disabled'),
        (0,  'Use branch default'),
        (5,  'Every 5 minutes'),
        (10, 'Every 10 minutes'),
        (15, 'Every 15 minutes'),
        (30, 'Every 30 minutes'),
        (60, 'Every 1 hour'),
        (90, 'Every 1.5 hours'),
        (120, 'Every 2 hours'),
    )

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='employee_profile',
    )
    master_employee = models.OneToOneField('Employee', on_delete=models.SET_NULL, null=True, blank=True, related_name='legacy_profile')
    branch = models.ForeignKey(Branch, on_delete=models.SET_NULL, null=True, blank=True, related_name='employees')
    employee_id = models.CharField(max_length=50, unique=True)
    full_name = models.CharField(max_length=255, db_index=True)
    department = models.CharField(max_length=100, null=True, blank=True, db_index=True)
    designation = models.CharField(max_length=100, null=True, blank=True)
    phone = models.CharField(max_length=20, blank=True, default='')
    emergency_contact = models.CharField(max_length=20, null=True, blank=True)
    profile_photo = ProcessedImageField(
        upload_to='employees/photos/',
        processors=[
            Transpose(),
            ResizeToFit(400, 400)
        ],
        format='WEBP',
        options={'quality': 82},
        null=True,
        blank=True
    )
    is_active = models.BooleanField(default=True, db_index=True)
    joined_date = models.DateField()
    # Admin sets how often (in minutes) to auto-sync this employee's location.
    # -1 = disabled, 0 = use branch default, >0 = minutes.
    tracking_interval = models.IntegerField(
        choices=TRACKING_INTERVAL_CHOICES,
        default=0,
        help_text='-1 = disabled, 0 = use branch default, >0 = minutes'
    )
    overtime_enabled = models.BooleanField(
        default=False,
        help_text='Enable overtime tracking for this employee'
    )
    is_project_manager = models.BooleanField(
        default=False,
        help_text='Allow this employee to work as a Project Manager and manage projects'
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        permissions = [
            ('view_reports', 'Can view analytical reports'),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['phone'],
                condition=~models.Q(phone=''),
                name='uniq_employee_profile_non_blank_phone',
            ),
        ]

    @property
    def canonical_designation(self):
        if self.master_employee_id and self.master_employee.designation:
            return self.master_employee.designation.name
        return self.designation

    @property
    def canonical_department(self):
        if self.master_employee_id and self.master_employee.department:
            return self.master_employee.department.name
        return self.department

    @property
    def canonical_branch(self):
        if self.master_employee_id and self.master_employee.branch:
            return self.master_employee.branch
        return self.branch

    @property
    def canonical_phone(self):
        if self.master_employee_id and self.master_employee.phone:
            return self.master_employee.phone
        return self.phone

    @property
    def canonical_full_name(self):
        if self.master_employee_id:
            return f"{self.master_employee.first_name} {self.master_employee.last_name}".strip()
        return self.full_name

    @property
    def canonical_is_active(self):
        if self.master_employee_id:
            return self.master_employee.canonical_is_active
        return self.is_active


    def __str__(self):
        return f"{self.employee_id} - {self.full_name}"


class EmployeeLocationSync(models.Model):
    """Stores periodic background location pings from an employee's device."""
    employee = models.ForeignKey(
        EmployeeProfile, on_delete=models.CASCADE, related_name='location_syncs'
    )
    latitude = models.DecimalField(max_digits=9, decimal_places=6)
    longitude = models.DecimalField(max_digits=9, decimal_places=6)
    accuracy = models.FloatField(null=True, blank=True)
    address = models.CharField(max_length=500, blank=True)
    timestamp = models.DateTimeField(auto_now_add=True, db_index=True)
    
    sync_uuid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False, db_index=True)
    client_event_time = models.DateTimeField(null=True, blank=True)
    synced_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-timestamp']

    def __str__(self):
        return f"{self.employee.full_name} @ {self.timestamp:%Y-%m-%d %H:%M}"


class EmployeeLeaveRule(models.Model):
    employee = models.ForeignKey(EmployeeProfile, on_delete=models.CASCADE, related_name='leave_rules')
    leave_type = models.ForeignKey('leave.LeaveType', on_delete=models.CASCADE)
    days_per_year = models.IntegerField()

    class Meta:
        unique_together = ('employee', 'leave_type')

    def __str__(self):
        return f"{self.employee.full_name} - {self.leave_type.name}: {self.days_per_year} days"


from datetime import timedelta

class DocumentType(models.TextChoices):
    NID = 'nid', 'National ID (NID)'
    PASSPORT = 'passport', 'Passport'
    PHOTO = 'photo', 'Profile Photo'
    RESUME = 'resume', 'Resume / CV'
    APPOINTMENT_LETTER = 'appointment_letter', 'Appointment Letter'
    CONTRACT = 'contract', 'Employment Contract'
    EDUCATION = 'education', 'Education Certificate'
    CERTIFICATE = 'certificate', 'Professional Certificate'
    MEDICAL = 'medical', 'Medical Report'
    POLICE_CLEARANCE = 'police_clearance', 'Police Clearance'
    OTHER = 'other', 'Other Document'

SENSITIVE_DOCUMENT_TYPES = [
    DocumentType.NID,
    DocumentType.PASSPORT,
    DocumentType.MEDICAL,
    DocumentType.POLICE_CLEARANCE,
]

class EmployeeDocument(models.Model):
    employee_master = models.ForeignKey(
        'Employee',
        on_delete=models.CASCADE,
        related_name='documents',
        null=True, blank=True
    )
    employee = models.ForeignKey(
        EmployeeProfile,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='documents'
    )
    document_type = models.CharField(max_length=50, choices=DocumentType.choices, default=DocumentType.OTHER)
    title = models.CharField(max_length=255, blank=True)
    file = models.FileField(upload_to='employees/documents/', null=True, blank=True)
    version = models.IntegerField(default=1)
    expiry_date = models.DateField(null=True, blank=True)
    uploaded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True, blank=True
    )
    uploaded_at = models.DateTimeField(auto_now_add=True)
    is_active = models.BooleanField(default=True)
    is_verified = models.BooleanField(default=False)
    verified_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='verified_documents'
    )
    verified_at = models.DateTimeField(null=True, blank=True)
    is_archived = models.BooleanField(default=False)

    class Meta:
        ordering = ['-is_active', '-version', '-uploaded_at']

    def is_expiring_soon(self, days=30):
        if not self.expiry_date:
            return False
        today = timezone.localdate()
        return today <= self.expiry_date <= (today + timedelta(days=days))

    def is_expired(self):
        if not self.expiry_date:
            return False
        return self.expiry_date < timezone.localdate()

    def is_sensitive(self):
        return self.document_type in SENSITIVE_DOCUMENT_TYPES

    def save(self, *args, **kwargs):
        if not self.pk:
            emp_master = self.employee_master
            if not emp_master and self.employee and self.employee.master_employee:
                emp_master = self.employee.master_employee
            
            if emp_master:
                previous_docs = EmployeeDocument.objects.filter(
                    employee_master=emp_master,
                    document_type=self.document_type
                )
                if previous_docs.exists():
                    max_ver = previous_docs.order_by('-version').first().version
                    self.version = max_ver + 1
                    previous_docs.update(is_active=False)
            elif self.employee:
                previous_docs = EmployeeDocument.objects.filter(
                    employee=self.employee,
                    document_type=self.document_type
                )
                if previous_docs.exists():
                    max_ver = previous_docs.order_by('-version').first().version
                    self.version = max_ver + 1
                    previous_docs.update(is_active=False)
        super().save(*args, **kwargs)

    def __str__(self):
        emp_name = self.employee_master.get_full_name() if self.employee_master else (self.employee.full_name if self.employee else 'Unknown')
        return f"{emp_name} - {self.get_document_type_display()} v{self.version}"


class DocumentDownloadLog(models.Model):
    document = models.ForeignKey(EmployeeDocument, on_delete=models.CASCADE, related_name='download_logs')
    downloaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    downloaded_at = models.DateTimeField(auto_now_add=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)

    class Meta:
        ordering = ['-downloaded_at']


class AssetType(models.TextChoices):
    LAPTOP = 'laptop', 'Laptop'
    MOBILE = 'mobile', 'Mobile Phone'
    SIM = 'sim', 'SIM Card'
    TABLET = 'tablet', 'Tablet'
    TOKEN = 'token', 'Security Token / Dongle'
    OTHER = 'other', 'Other Asset'


class AssetCondition(models.TextChoices):
    NEW = 'new', 'Brand New'
    GOOD = 'good', 'Good'
    FAIR = 'fair', 'Fair'
    DAMAGED = 'damaged', 'Damaged / Needs Repair'


class Asset(models.Model):
    asset_type = models.CharField(max_length=30, choices=AssetType.choices)
    asset_tag = models.CharField(max_length=50, unique=True, db_index=True)
    name = models.CharField(max_length=150)
    serial_number = models.CharField(max_length=100, blank=True)
    condition = models.CharField(max_length=30, choices=AssetCondition.choices, default=AssetCondition.GOOD)
    warranty_expiry = models.DateField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['asset_tag']

    def current_assignment(self):
        return self.assignments.filter(returned_date__isnull=True).select_related('employee').first()

    def is_assigned(self):
        return self.assignments.filter(returned_date__isnull=True).exists()

    def __str__(self):
        return f"{self.asset_tag} - {self.name} ({self.get_asset_type_display()})"


class AssetAssignment(models.Model):
    asset = models.ForeignKey(Asset, on_delete=models.CASCADE, related_name='assignments')
    employee = models.ForeignKey('Employee', on_delete=models.CASCADE, related_name='asset_assignments')
    assigned_date = models.DateField(default=timezone.now)
    returned_date = models.DateField(null=True, blank=True)
    condition_at_assignment = models.CharField(max_length=30, choices=AssetCondition.choices, default=AssetCondition.GOOD)
    condition_at_return = models.CharField(max_length=30, choices=AssetCondition.choices, null=True, blank=True)
    notes = models.TextField(blank=True)
    assigned_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    reassigned_to = models.ForeignKey('self', on_delete=models.SET_NULL, null=True, blank=True, related_name='reassigned_from')

    class Meta:
        ordering = ['-assigned_date']

    def clean(self):
        super().clean()
        if not self.returned_date:
            active_qs = AssetAssignment.objects.filter(asset=self.asset, returned_date__isnull=True)
            if self.pk:
                active_qs = active_qs.exclude(pk=self.pk)
            if active_qs.exists():
                curr_assign = active_qs.first()
                raise ValidationError(f"Asset '{self.asset.asset_tag}' is currently assigned to {curr_assign.employee.get_full_name()}. Must return first.")

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        status = f"Returned {self.returned_date}" if self.returned_date else "Active"
        return f"{self.asset.asset_tag} -> {self.employee.get_full_name()} ({status})"


from django.utils import timezone


class Department(models.Model):
    name = models.CharField(max_length=100)
    code = models.CharField(max_length=20, blank=True)
    description = models.TextField(blank=True)
    is_global = models.BooleanField(default=True, db_index=True)
    branches = models.ManyToManyField(Branch, blank=True, related_name='departments')
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return f"{self.name} ({self.code})" if self.code else self.name

    @classmethod
    def available_for_branch(cls, branch):
        if not branch:
            return cls.objects.filter(is_active=True, is_global=True)
        return cls.objects.filter(is_active=True).filter(
            models.Q(is_global=True) | models.Q(branches=branch)
        ).distinct()


class Designation(models.Model):
    department = models.ForeignKey(Department, on_delete=models.CASCADE, null=True, blank=True, related_name='designations')
    name = models.CharField(max_length=100)
    code = models.CharField(max_length=20, blank=True)
    description = models.TextField(blank=True)
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)


    class Meta:
        ordering = ['name']

    def __str__(self):
        return f"{self.name} ({self.code})" if self.code else self.name

    @classmethod
    def available_for_department(cls, department):
        if not department:
            return cls.objects.filter(is_active=True)
        # Include designations belonging to this department OR those with no department assigned
        from django.db.models import Q as DQ
        return cls.objects.filter(is_active=True).filter(
            DQ(department=department) | DQ(department__isnull=True)
        )




class EmployeeStatus(models.TextChoices):
    DRAFT = 'draft', 'Draft'
    PENDING_APPROVAL = 'pending_approval', 'Pending Approval'
    ACTIVE = 'active', 'Active'
    INACTIVE = 'inactive', 'Inactive'
    PROBATION = 'probation', 'Probation'
    CONFIRMED = 'confirmed', 'Confirmed'
    TRANSFERRED = 'transferred', 'Transferred'
    PROMOTED = 'promoted', 'Promoted'
    DEMOTED = 'demoted', 'Demoted'
    NOTICE_PERIOD = 'notice_period', 'Notice Period'
    RESIGNED = 'resigned', 'Resigned'
    TERMINATED = 'terminated', 'Terminated'
    RETIRED = 'retired', 'Retired'
    SUSPENDED = 'suspended', 'Suspended'
    ARCHIVED = 'archived', 'Archived'


ALLOWED_LOGIN_STATUSES = [
    EmployeeStatus.ACTIVE,
    EmployeeStatus.PROBATION,
    EmployeeStatus.CONFIRMED,
    EmployeeStatus.TRANSFERRED,
    EmployeeStatus.PROMOTED,
    EmployeeStatus.DEMOTED,
    EmployeeStatus.NOTICE_PERIOD,
]

WORKING_STATUSES = tuple(ALLOWED_LOGIN_STATUSES)



class EmployeeQuerySet(models.QuerySet):
    def active_operational(self):
        return self.filter(is_trashed=False).exclude(status='archived')


class EmployeeManager(models.Manager):
    def get_queryset(self):
        return EmployeeQuerySet(self.model, using=self._db)

    def active_operational(self):
        return self.get_queryset().active_operational()

class Employee(models.Model):
    objects = EmployeeManager()

    GENDER_CHOICES = (
        ('male', 'Male'),
        ('female', 'Female'),
        ('other', 'Other'),
    )

    EMPLOYMENT_TYPE_CHOICES = (
        ('full_time', 'Full Time'),
        ('part_time', 'Part Time'),
        ('contract', 'Contract'),
        ('intern', 'Intern'),
        ('probationary', 'Probationary'),
    )

    PAYMENT_METHOD_CHOICES = (
        ('bank', 'Bank Transfer'),
        ('mfs', 'Mobile Financial Service'),
        ('cash', 'Cash'),
        ('split', 'Multiple Methods (Bank & MFS)'),
        ('mobile', 'Mobile Financial Service'),
    )

    DATA_SCOPE_CHOICES = (
        ('branch', 'Branch Level'),
        ('department', 'Department Level'),
        ('global', 'Global / Organization Wide'),
    )

    employee_number = models.CharField(max_length=50, unique=True, db_index=True)
    uuid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False, db_index=True)
    first_name = models.CharField(max_length=100, db_index=True)
    last_name = models.CharField(max_length=100, db_index=True)
    dob = models.DateField(null=True, blank=True)
    gender = models.CharField(max_length=20, choices=GENDER_CHOICES, blank=True)
    national_id = models.CharField(max_length=100, blank=True, help_text="National ID reference link")

    phone = models.CharField(max_length=30, blank=True, db_index=True)
    personal_email = models.EmailField(blank=True, db_index=True)
    address = models.TextField(blank=True)
    emergency_contact_name = models.CharField(max_length=255, blank=True)
    emergency_contact_relation = models.CharField(max_length=50, blank=True)
    emergency_contact_phone = models.CharField(max_length=50, blank=True)
    emergency_contact_address = models.TextField(blank=True)

    branch = models.ForeignKey(
        Branch, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='master_employees', db_index=True
    )
    department = models.ForeignKey(
        Department, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='employees', db_index=True
    )
    designation = models.ForeignKey(
        Designation, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='employees', db_index=True
    )
    reporting_manager = models.ForeignKey(
        'self', on_delete=models.SET_NULL, null=True, blank=True,
        related_name='direct_reports', db_index=True
    )
    employment_type = models.CharField(max_length=30, choices=EMPLOYMENT_TYPE_CHOICES, default='full_time', blank=True)
    joined_date = models.DateField(null=True, blank=True)
    shift = models.CharField(max_length=50, blank=True, default='Day Shift')
    weekly_holiday_policy = models.CharField(max_length=100, blank=True, default='')

    # Payroll fields
    basic_salary = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    salary_structure = models.CharField(max_length=100, blank=True, default='Standard Salary Structure')
    bank_name = models.CharField(max_length=100, blank=True)
    bank_account = models.CharField(max_length=50, blank=True)
    payment_method = models.CharField(max_length=30, choices=PAYMENT_METHOD_CHOICES, default='bank', blank=True)
    tax_profile = models.CharField(max_length=100, blank=True)
    pf_enabled = models.BooleanField(default=False)
    overtime_policy = models.CharField(max_length=50, blank=True, default='Standard Overtime (1.5x)')

    # Security & User Account
    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='employee_master'
    )
    data_scope = models.CharField(max_length=30, choices=DATA_SCOPE_CHOICES, default='branch', blank=True)
    mfa_required = models.BooleanField(default=False)

    status = models.CharField(
        max_length=30, choices=EmployeeStatus.choices,
        default=EmployeeStatus.DRAFT, db_index=True
    )

    is_suspended = models.BooleanField(default=False, db_index=True)
    is_trashed = models.BooleanField(default=False, db_index=True)
    trashed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    @property
    def primary_bank_account(self):
        return self.bank_accounts.filter(is_active=True, is_primary=True).select_related('bank', 'branch').first()

    def _check_has_active_docs(self) -> bool:
        if hasattr(self, '_has_docs_annotated'):
            return bool(self._has_docs_annotated)
        if hasattr(self, '_has_valid_docs'):
            return bool(self._has_valid_docs)
        if hasattr(self, '_prefetched_objects_cache') and 'documents' in self._prefetched_objects_cache:
            today = timezone.localdate()
            return any(
                doc.is_active and not doc.is_archived and (doc.expiry_date is None or doc.expiry_date >= today)
                for doc in self.documents.all()
            )
        return self.documents.filter(
            is_active=True,
            is_archived=False
        ).filter(
            models.Q(expiry_date__isnull=True) | models.Q(expiry_date__gte=timezone.localdate())
        ).exists()

    def _check_has_active_assets(self) -> bool:
        if hasattr(self, '_has_assets_annotated'):
            return bool(self._has_assets_annotated)
        if hasattr(self, '_has_unreturned_assets'):
            return bool(self._has_unreturned_assets)
        if hasattr(self, '_prefetched_objects_cache') and 'asset_assignments' in self._prefetched_objects_cache:
            return any(a.returned_date is None for a in self.asset_assignments.all())
        return self.asset_assignments.filter(returned_date__isnull=True).exists()


    def get_completion_percentage(self) -> int:
        if hasattr(self, '_completion_percentage_cache'):
            return self._completion_percentage_cache
        if hasattr(self, '_cached_completion_pct'):
            return self._cached_completion_pct
        score = 0
        # Step 1: Basic info
        if self.employee_number and self.first_name and self.last_name:
            score += 20
        # Step 2: Org info
        if self.department_id and self.designation_id and self.joined_date:
            score += 20
        # Step 3: Payroll
        if self.basic_salary is not None:
            score += 20
        # Step 4: Security user link
        if self.user_id:
            score += 20
        # Step 5-7: Documents/Emergency/Assets
        has_docs = self._check_has_active_docs()
        has_emergency = bool(self.emergency_contact_name and self.emergency_contact_phone)
        has_assets = self._check_has_active_assets()
        if has_docs or has_emergency or has_assets:
            score += 20
        self._completion_percentage_cache = score
        return score

    def get_next_wizard_step(self) -> int:
        if hasattr(self, '_next_wizard_step_cache'):
            return self._next_wizard_step_cache
        if hasattr(self, '_cached_next_wizard_step'):
            return self._cached_next_wizard_step
        step = 8
        if not (self.employee_number and self.first_name and self.last_name):
            step = 1
        elif not (self.department_id and self.designation_id and self.joined_date):
            step = 2
        elif self.basic_salary is None:
            step = 3
        elif not self.user_id:
            step = 4
        elif not self._check_has_active_docs():
            step = 5
        elif not (self.emergency_contact_name and self.emergency_contact_phone):
            step = 6
        elif not self._check_has_active_assets():
            step = 7
        self._next_wizard_step_cache = step
        return step

    class Meta:
        ordering = ['employee_number']
        indexes = [
            models.Index(fields=['employee_number']),
            models.Index(fields=['status']),
            models.Index(fields=['department']),
            models.Index(fields=['designation']),
            models.Index(fields=['reporting_manager']),
            models.Index(fields=['branch']),
            models.Index(fields=['is_trashed', 'status', '-created_at'], name='emp_trashed_stat_created_idx'),
            models.Index(fields=['branch', 'is_trashed', 'status'], name='emp_branch_trashed_stat_idx'),
            models.Index(fields=['first_name', 'last_name'], name='emp_first_last_name_idx'),
        ]

    def get_full_name(self):
        full = f"{self.first_name} {self.last_name}".strip()
        return full or self.employee_number

    def __str__(self):
        return f"{self.employee_number} - {self.get_full_name()}"

    @property
    def profile_photo(self):
        legacy = getattr(self, 'legacy_profile', None)
        if legacy and legacy.profile_photo:
            return legacy.profile_photo
        return None

    def is_login_allowed(self):
        return (not self.is_trashed) and self.status in ALLOWED_LOGIN_STATUSES

    @property
    def canonical_designation(self):
        return self.designation.name if self.designation else ''

    @property
    def canonical_department(self):
        return self.department.name if self.department else ''

    @property
    def canonical_branch(self):
        return self.branch

    @property
    def canonical_phone(self):
        return self.phone

    @property
    def canonical_full_name(self):
        return self.get_full_name()

    @property
    def canonical_is_active(self):
        return self.status in WORKING_STATUSES and not self.is_suspended and not self.is_trashed

    def refresh_from_db(self, using=None, fields=None):
        super().refresh_from_db(using=using, fields=fields)
        self.__dict__.pop('_cached_business_status', None)
        self.__dict__.pop('_cached_business_status_key', None)
        self.__dict__.pop('_cached_next_wizard_step', None)
        self.__dict__.pop('_cached_completion_pct', None)

    @property
    def business_status(self) -> str:
        key = (self.status, self.is_trashed, getattr(self, 'is_suspended', False))
        if hasattr(self, '_cached_business_status') and getattr(self, '_cached_business_status_key', None) == key:
            return self._cached_business_status
        if getattr(self, '_business_status_key', None) == key and hasattr(self, '_business_status_cache'):
            return self._business_status_cache
        res = self._compute_business_status()
        self._cached_business_status = res
        self._cached_business_status_key = key
        self._business_status_cache = res
        self._business_status_key = key
        return res

    def _compute_business_status(self) -> str:
        if self.is_trashed:
            return 'archived'
        if self.status == EmployeeStatus.ARCHIVED:
            return 'archived'
        if self.status == EmployeeStatus.TERMINATED:
            return 'terminated'
        if self.status == EmployeeStatus.RESIGNED:
            return 'notice_period'
        if self.status == EmployeeStatus.SUSPENDED:
            return 'suspended'
        if self.status == EmployeeStatus.PROBATION:
            return 'on_probation'
        
        if hasattr(self, '_has_active_leave'):
            on_leave = self._has_active_leave
        else:
            profile = getattr(self, 'legacy_profile', None)
            if profile:
                if hasattr(profile, 'active_leaves'):
                    on_leave = bool(profile.active_leaves)
                elif hasattr(profile, '_prefetched_objects_cache') and 'leave_requests' in profile._prefetched_objects_cache:
                    today = timezone.localdate()
                    on_leave = any(lr.status == 'approved' and lr.start_date <= today <= lr.end_date for lr in profile.leave_requests.all())
                else:
                    today = timezone.localdate()
                    on_leave = profile.leave_requests.filter(status='approved', start_date__lte=today, end_date__gte=today).exists()
            else:
                on_leave = False

        if on_leave:
            return 'on_leave'
            
        if self.status in (EmployeeStatus.DRAFT, EmployeeStatus.PENDING_APPROVAL):
            return 'inactive'
            
        return 'active'

    @property
    def business_status_display(self) -> str:
        choices = {
            'active': 'Active',
            'inactive': 'Inactive',
            'suspended': 'Suspended',
            'on_leave': 'On Leave',
            'on_probation': 'On Probation',
            'notice_period': 'Notice Period',
            'resigned': 'Resigned',
            'terminated': 'Terminated',
            'archived': 'Archived',
        }
        return choices.get(self.business_status, self.status.capitalize())

    # ── Lifecycle helpers ────────────────────────────────────────────────────
    def can_transition_to(self, target_status: str) -> bool:
        """True if moving from current status to target_status is allowed."""
        from apps.employees.lifecycle import is_valid_transition
        return is_valid_transition(self.status, target_status)

    def get_allowed_transitions(self) -> list:
        """List of valid to-status strings from current status."""
        from apps.employees.lifecycle import get_allowed_targets
        return sorted(get_allowed_targets(self.status))

    # ── Validation ───────────────────────────────────────────────────────────
    def check_circular_reporting(self):
        if not self.reporting_manager:
            return
        if self.pk and self.reporting_manager_id == self.pk:
            raise ValidationError({'reporting_manager': "An employee cannot report to themselves."})
        if not self.pk and self.reporting_manager_id:
            curr = self.reporting_manager
            visited = set()
            while curr:
                if curr.pk in visited:
                    raise ValidationError({'reporting_manager': f"Circular reporting structure detected involving {curr.get_full_name()}."})
                visited.add(curr.pk)
                curr = curr.reporting_manager
            return

        curr = self.reporting_manager
        visited = {self.pk}
        while curr:
            if curr.pk in visited:
                raise ValidationError({'reporting_manager': f"Circular reporting structure detected involving {curr.get_full_name()}."})            
            visited.add(curr.pk)
            curr = curr.reporting_manager

    def clean(self):
        super().clean()
        self.check_circular_reporting()
        # Enforce transition map when status changes on existing records.
        # Skip on new records (pk is None) — initial status is always allowed.
        if self.pk:
            try:
                db_record = Employee.objects.filter(pk=self.pk).values('status', 'is_suspended', 'is_trashed').first()
                db_status = db_record['status']
                db_is_suspended = db_record['is_suspended']
                db_is_trashed = db_record['is_trashed']
            except Exception:
                db_status = None
                db_is_suspended = False
                db_is_trashed = False

            if db_is_trashed and not getattr(self, '_allow_trashed_write', False):
                raise ValidationError("Trashed employees are read-only until restored.")

            if db_status == EmployeeStatus.ARCHIVED and not getattr(self, '_allow_archived_write', False):
                raise ValidationError("Archived employees are read-only and cannot be modified.")

            # Bidirectional sync based on which field changed
            if self.is_suspended != db_is_suspended:
                if self.is_suspended:
                    self.status = EmployeeStatus.SUSPENDED
                else:
                    self.status = EmployeeStatus.ACTIVE
            elif self.status != db_status:
                if self.status == EmployeeStatus.SUSPENDED:
                    self.is_suspended = True
                elif db_status == EmployeeStatus.SUSPENDED:
                    self.is_suspended = False

            if not getattr(self, '_bypass_lifecycle_validation', False) and db_status and db_status != self.status:
                from apps.employees.lifecycle import is_valid_transition, describe_allowed
                if not is_valid_transition(db_status, self.status):
                    allowed = describe_allowed(db_status)
                    raise ValidationError({
                        'status': (
                            f"Invalid transition: '{db_status}' → '{self.status}'. "
                            f"Allowed next states from '{db_status}': {allowed}."
                        )
                    })

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        hard = kwargs.pop('hard', False)
        if hard or not self.pk:
            return super().delete(*args, **kwargs)
        from apps.audit.services import TrashService
        TrashService.soft_delete(self)
        self.refresh_from_db(fields=['is_trashed', 'trashed_at'])






class EmploymentHistory(models.Model):
    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name='employment_history')
    field_changed = models.CharField(max_length=100)
    old_value = models.TextField(blank=True)
    new_value = models.TextField(blank=True)
    reason = models.TextField(blank=True)
    approved_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    effective_date = models.DateField(default=timezone.now)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.employee.get_full_name()} - {self.field_changed} ({self.effective_date})"

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError("EmploymentHistory records are immutable and cannot be updated.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("EmploymentHistory records are immutable and cannot be deleted.")


class LifecycleTransitionRequest(models.Model):
    """
    Queued status-change request requiring admin approval (HIGH_RISK transitions).
    Status is NOT changed on Employee until an admin approves.
    """

    class ReviewStatus(models.TextChoices):
        PENDING  = 'pending',  'Pending'
        APPROVED = 'approved', 'Approved'
        REJECTED = 'rejected', 'Rejected'

    employee        = models.ForeignKey(
        Employee, on_delete=models.CASCADE, related_name='lifecycle_requests'
    )
    from_status     = models.CharField(max_length=30)
    to_status       = models.CharField(max_length=30)
    reason          = models.TextField()
    # Optional org-change fields bundled with Promote / Transfer requests
    new_department  = models.ForeignKey(
        Department, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='+'
    )
    new_designation = models.ForeignKey(
        Designation, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='+'
    )
    requested_by    = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='lifecycle_requests_made'
    )
    requested_at    = models.DateTimeField(auto_now_add=True)
    review_status   = models.CharField(
        max_length=20, choices=ReviewStatus.choices, default=ReviewStatus.PENDING,
        db_index=True
    )
    reviewed_by     = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name='lifecycle_requests_reviewed'
    )
    reviewed_at     = models.DateTimeField(null=True, blank=True)
    review_note     = models.TextField(blank=True)
    effective_date  = models.DateField(default=timezone.now)

    class Meta:
        db_table = 'lifecycle_transition_request'
        ordering = ['-requested_at']
        indexes = [
            models.Index(fields=['review_status']),
            models.Index(fields=['employee', 'review_status']),
        ]

    def __str__(self):
        return (
            f"[{self.review_status}] {self.employee.get_full_name()} "
            f"{self.from_status} → {self.to_status}"
        )

    def is_pending(self):
        return self.review_status == self.ReviewStatus.PENDING


class EmployeeActivityLog(models.Model):
    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name='activity_logs')
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    action_description = models.TextField()
    field_changed = models.CharField(max_length=100, blank=True)
    timestamp = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-timestamp']

    def __str__(self):
        return f"{self.employee.get_full_name()} - {self.action_description} by {self.actor} ({self.timestamp})"


class EmployeeAuditLog(models.Model):
    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name='audit_logs')
    old_value = models.JSONField(default=dict, blank=True)
    new_value = models.JSONField(default=dict, blank=True)
    changed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    ip_address = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.TextField(blank=True)
    timestamp = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-timestamp']

    def __str__(self):
        return f"Audit log for {self.employee.get_full_name()} on {self.timestamp}"

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError("EmployeeAuditLog records are immutable and cannot be updated.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("EmployeeAuditLog records are immutable and cannot be deleted.")


class ManagerDelegation(models.Model):
    manager = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name='delegations_made')
    delegate_to = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name='delegations_received')
    start_date = models.DateField()
    end_date = models.DateField()
    reason = models.TextField(blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['-start_date']

    def clean(self):
        super().clean()
        if self.manager_id == self.delegate_to_id:
            raise ValidationError("You cannot delegate tasks to yourself.")
        if self.start_date and self.end_date and self.start_date > self.end_date:
            raise ValidationError("Start date must be before or equal to end date.")

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.manager.get_full_name()} -> {self.delegate_to.get_full_name()} ({self.start_date} to {self.end_date})"


class EmployeeSuspension(models.Model):
    employee = models.ForeignKey(Employee, on_delete=models.CASCADE, related_name='suspensions')
    suspension_start_date = models.DateField()
    suspension_end_date = models.DateField(null=True, blank=True)
    suspension_reason = models.TextField()
    auto_reactivate = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    changed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    changed_at = models.DateTimeField(auto_now_add=True)
    previous_status = models.CharField(max_length=30)

    class Meta:
        ordering = ['-changed_at']

    def clean(self):
        super().clean()
        if self.suspension_start_date and self.suspension_end_date:
            if self.suspension_end_date < self.suspension_start_date:
                raise ValidationError("End date must be greater than or equal to start date.")

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return f"Suspension for {self.employee.get_full_name()} starting {self.suspension_start_date}"


# ── CANONICAL BANGLADESH BANK DIRECTORY & EMPLOYEE BANK ACCOUNTS ─────────────

class Bank(models.Model):
    BANK_TYPE_CHOICES = (
        ('commercial', 'Scheduled Commercial Bank'),
        ('islamic', 'Islamic Shariah-Based Bank'),
        ('state_owned', 'State-Owned Commercial Bank'),
        ('specialized', 'Specialized Development Bank'),
        ('foreign', 'Foreign Commercial Bank'),
    )

    code = models.CharField(
        max_length=30,
        unique=True,
        db_index=True,
        help_text="Stable canonical identifier (e.g. DBBL, BRAC, CITY)"
    )
    name = models.CharField(
        max_length=150,
        unique=True,
        help_text="Official institution name registered with Bangladesh Bank"
    )
    short_name = models.CharField(max_length=50, blank=True)
    bank_type = models.CharField(max_length=30, choices=BANK_TYPE_CHOICES, default='commercial')
    logo = models.CharField(
        max_length=255,
        default='images/banks/default_bank.svg',
        help_text="Relative static path to local SVG/PNG logo asset"
    )
    swift_code = models.CharField(max_length=20, blank=True)
    is_active = models.BooleanField(default=True, db_index=True)
    source_metadata = models.JSONField(
        default=dict,
        blank=True,
        help_text="Originating authority metadata (e.g. Bangladesh Bank directory release)"
    )
    display_order = models.IntegerField(default=100)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['display_order', 'name']
        verbose_name = 'Bank Directory'
        verbose_name_plural = 'Bank Directories'

    def __str__(self):
        return self.name

    @property
    def logo_url(self):
        from django.templatetags.static import static
        if self.logo:
            return static(self.logo)
        return static('images/banks/default_bank.svg')


class BankBranch(models.Model):
    bank = models.ForeignKey(Bank, on_delete=models.CASCADE, related_name='branches', db_index=True)
    name = models.CharField(max_length=150, help_text="Branch name")
    branch_code = models.CharField(max_length=30, blank=True)
    routing_number = models.CharField(
        max_length=9,
        db_index=True,
        help_text="9-digit Bangladesh Bank canonical routing number"
    )
    district = models.CharField(max_length=100, db_index=True)
    is_active = models.BooleanField(default=True, db_index=True)
    source_metadata = models.JSONField(default=dict, blank=True)
    display_order = models.IntegerField(default=100)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['district', 'name']
        unique_together = [('bank', 'routing_number')]
        verbose_name = 'Bank Branch'
        verbose_name_plural = 'Bank Branches'

    def __str__(self):
        return f"{self.name} ({self.district}) - {self.routing_number}"


class EmployeeBankAccount(models.Model):
    class VerificationStatus(models.TextChoices):
        PENDING = 'pending', 'Pending Verification'
        VERIFIED = 'verified', 'Verified'
        REJECTED = 'rejected', 'Rejected'

    employee = models.ForeignKey(
        Employee,
        on_delete=models.CASCADE,
        related_name='bank_accounts',
        db_index=True
    )
    account_holder_name = models.CharField(max_length=255)
    account_number_encrypted = models.TextField(help_text="Fernet encrypted bank account number")
    account_number_last4 = models.CharField(max_length=4, db_index=True)
    bank = models.ForeignKey(Bank, on_delete=models.PROTECT, related_name='employee_accounts')
    branch = models.ForeignKey(BankBranch, on_delete=models.PROTECT, related_name='employee_accounts')
    routing_number = models.CharField(
        max_length=9,
        db_index=True,
        help_text="Canonical branch routing number"
    )
    is_primary = models.BooleanField(default=True)
    verification_status = models.CharField(
        max_length=20,
        choices=VerificationStatus.choices,
        default=VerificationStatus.PENDING,
        db_index=True
    )
    verified_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='verified_bank_accounts'
    )
    verified_at = models.DateTimeField(null=True, blank=True)
    verification_note = models.TextField(blank=True)
    provider_reference = models.CharField(
        max_length=100,
        blank=True,
        help_text="Provider reference for future licensed beneficiary verification API"
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-is_primary', '-created_at']
        verbose_name = 'Employee Bank Account'
        verbose_name_plural = 'Employee Bank Accounts'

    def __str__(self):
        return f"{self.account_holder_name} - {self.bank.name} (•••• {self.account_number_last4})"

    def clean(self):
        super().clean()
        if self.branch_id and self.bank_id:
            if self.branch.bank_id != self.bank_id:
                raise ValidationError({"branch": "Selected branch does not belong to the selected bank."})
            # Canonical server derivation of routing number from branch record
            self.routing_number = self.branch.routing_number

    def set_account_number(self, raw_number: str):
        from .bank_crypto import encrypt_account_number, normalize_account_number
        cleaned = normalize_account_number(raw_number)
        if not cleaned:
            raise ValidationError("Account number cannot be empty.")
        self.account_number_encrypted = encrypt_account_number(cleaned)
        self.account_number_last4 = cleaned[-4:] if len(cleaned) >= 4 else cleaned

    def get_account_number(self) -> str:
        from .bank_crypto import decrypt_account_number
        return decrypt_account_number(self.account_number_encrypted)

    @property
    def masked_account_number(self) -> str:
        if self.account_number_last4:
            return f"•••• •••• •••• {self.account_number_last4}"
        return "••••••••"

    @property
    def is_payout_ready(self) -> bool:
        """Beneficiary payout requires active status AND verified state by authorized HR/finance."""
        return self.is_active and self.verification_status == self.VerificationStatus.VERIFIED

    def save(self, *args, **kwargs):
        self.clean()
        if self.is_primary and self.employee_id:
            # Set other bank accounts of this employee to non-primary
            EmployeeBankAccount.objects.filter(
                employee_id=self.employee_id,
                is_primary=True
            ).exclude(pk=self.pk).update(is_primary=False)
            
            # Sync backward-compatible Employee fields
            if self.bank_id:
                self.employee.bank_name = self.bank.name
            raw_acc = self.get_account_number()
            if raw_acc:
                self.employee.bank_account = raw_acc
            self.employee.save(update_fields=['bank_name', 'bank_account', 'updated_at'])
            
        super().save(*args, **kwargs)




