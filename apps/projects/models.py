import uuid
from fieldtrack.uploads import check_upload
from datetime import date as _date
from django.db import models
from django.conf import settings
from django.core.validators import MinValueValidator, MaxValueValidator
from apps.employees.models import EmployeeProfile
from apps.branches.models import Branch
import os
from django.core.exceptions import ValidationError

def validate_task_attachment(file):
    if not file:
        return
    ext = os.path.splitext(file.name)[1].lower()
    valid_extensions = ['.jpg', '.jpeg', '.png', '.pdf']
    if ext not in valid_extensions:
        raise ValidationError('Unsupported file extension. Only JPG, JPEG, PNG, and PDF files are allowed.')
    limit = 10 * 1024 * 1024
    if file.size > limit:
        raise ValidationError('File size too large. Maximum size allowed is 10MB.')
    if not getattr(file, '_committed', False):  # new, not a file that was stored earlier
        check_upload(file, allowed=('jpg', 'jpeg', 'png', 'pdf'))

class ProjectType(models.Model):
    name = models.CharField(max_length=100, unique=True)
    requires_hvac_fields = models.BooleanField(default=False)

    def __str__(self):
        return self.name


class Project(models.Model):
    SYSTEM_TYPE_CHOICES = (
        ('VRF', 'VRF'),
        ('Chiller', 'Chiller'),
        ('Split', 'Split'),
        ('Package Unit', 'Package Unit'),
    )

    STATUS_CHOICES = (
        ('Not Started', 'Not Started'),
        ('In Progress', 'In Progress'),
        ('Delayed', 'Delayed'),
        ('Completed', 'Completed'),
    )

    name = models.CharField(max_length=255)
    client_name = models.CharField(max_length=255)
    client_email = models.EmailField(blank=True, null=True)
    consultant = models.CharField(max_length=255, blank=True)
    consultant_email = models.EmailField(blank=True, null=True)
    main_contractor = models.CharField(max_length=255, blank=True)
    location = models.CharField(max_length=255)
    
    project_type = models.ForeignKey(
        ProjectType,
        on_delete=models.PROTECT,
        related_name='projects'
    )
    project_managers = models.ManyToManyField(
        EmployeeProfile,
        blank=True,
        related_name='managed_projects'
    )
    site_engineers = models.ManyToManyField(
        EmployeeProfile,
        blank=True,
        related_name='site_engineer_projects'
    )
    project_members = models.ManyToManyField(
        EmployeeProfile,
        blank=True,
        related_name='member_projects'
    )
    
    hvac_capacity_tr = models.DecimalField(
        max_digits=10,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Capacity in Tons of Refrigeration"
    )
    system_type = models.CharField(
        max_length=50,
        choices=SYSTEM_TYPE_CHOICES,
        null=True,
        blank=True
    )
    
    start_date = models.DateField()
    completion_date = models.DateField(null=True, blank=True)
    
    status = models.CharField(
        max_length=50,
        choices=STATUS_CHOICES,
        default='Not Started'
    )
    status_locked = models.BooleanField(
        default=False,
        help_text='When enabled, manual project status is preserved instead of auto-updating from tasks.'
    )
    
    progress_percent = models.IntegerField(
        default=0,
        validators=[MinValueValidator(0), MaxValueValidator(100)]
    )
    
    branch = models.ForeignKey(
        Branch,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='projects'
    )
    
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='created_projects'
    )

    def __str__(self):
        return self.name

    def recalculate_progress(self):
        """
        Recalculate weighted project progress (falling back to simple average when
        all tasks have 0 points) and auto-update project status unless status_locked.
        Uses a single aggregation query.
        """
        from django.db.models import Avg, Count, ExpressionWrapper, F, FloatField, Q, Sum, Value
        from django.db.models.functions import Coalesce
        from django.utils import timezone

        today = timezone.localdate()
        overdue_q = Q(planned_finish__lt=today) & ~Q(status__in=['Completed', 'Under Review'])

        agg = self.tasks.aggregate(
            total_tasks=Count('id'),
            not_started_tasks=Count('id', filter=Q(status='Not Started')),
            completed_tasks=Count('id', filter=Q(status='Completed')),
            delayed_tasks=Count('id', filter=Q(status='Delayed') | overdue_q),
            total_pts=Coalesce(Sum('points'), Value(0)),
            avg_pct=Coalesce(Avg('progress_percent'), Value(0.0)),
            weighted=Coalesce(
                Sum(
                    ExpressionWrapper(
                        F('points') * F('progress_percent'),
                        output_field=FloatField()
                    )
                ),
                Value(0.0)
            ),
        )
        total_tasks = agg['total_tasks']
        total_pts = agg['total_pts']
        weighted = agg['weighted']

        if total_tasks == 0:
            progress = 0
        elif total_pts == 0:
            progress = round(agg['avg_pct'] or 0)
        else:
            progress = round(weighted / total_pts)

        update_fields = {'progress_percent': progress}
        if not self.status_locked:
            if total_tasks == 0 or agg['not_started_tasks'] == total_tasks:
                new_status = 'Not Started'
            elif agg['completed_tasks'] == total_tasks:
                new_status = 'Completed'
            elif agg['delayed_tasks'] > 0 or (
                self.completion_date and self.completion_date < today and progress < 100
            ):
                new_status = 'Delayed'
            else:
                new_status = 'In Progress'
            update_fields['status'] = new_status
            self.status = new_status

        Project.objects.filter(pk=self.pk).update(**update_fields)
        self.progress_percent = progress

    class Meta:
        indexes = [
            models.Index(fields=['status', 'branch'], name='projects_pr_status_f29d18_idx'),
        ]


class TaskTemplate(models.Model):
    name = models.CharField(max_length=255)
    description = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name

class TaskTemplateItem(models.Model):
    template = models.ForeignKey(TaskTemplate, on_delete=models.CASCADE, related_name='items')
    order = models.PositiveIntegerField()
    activity = models.CharField(max_length=255)
    default_responsible_role = models.CharField(max_length=100, blank=True)
    default_duration_days = models.PositiveIntegerField(null=True, blank=True)

    class Meta:
        ordering = ['order']

    def __str__(self):
        return f"{self.template.name} - {self.order}. {self.activity}"

class ProjectTask(models.Model):
    STATUS_CHOICES = (
        ('Not Started', 'Not Started'),
        ('In Progress', 'In Progress'),
        ('Delayed', 'Delayed'),
        ('Under Review', 'Under Review'),
        ('Completed', 'Completed'),
    )

    project = models.ForeignKey(
        Project,
        on_delete=models.CASCADE,
        related_name='tasks',
        null=True,
        blank=True
    )
    order = models.PositiveIntegerField()
    activity = models.CharField(max_length=255)
    responsible_person = models.ForeignKey(
        EmployeeProfile,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='assigned_tasks'
    )
    planned_start = models.DateField(null=True, blank=True)
    planned_finish = models.DateField(null=True, blank=True)
    duration_days = models.PositiveIntegerField(null=True, blank=True)

    # --- Baseline dates (G4): snapshot of original plan for Gantt comparison ---
    baseline_start = models.DateField(null=True, blank=True)
    baseline_finish = models.DateField(null=True, blank=True)

    # --- Actual dates (G6): recorded when work actually begins/ends ---
    actual_start = models.DateField(null=True, blank=True)
    actual_finish = models.DateField(null=True, blank=True)

    # --- Milestone flag (G5) ---
    is_milestone = models.BooleanField(default=False)

    status = models.CharField(
        max_length=50,
        choices=STATUS_CHOICES,
        default='Not Started'
    )
    remarks = models.TextField(blank=True)
    points = models.PositiveIntegerField(default=10)
    completed_at = models.DateTimeField(null=True, blank=True)
    employee_note = models.TextField(blank=True)
    progress_percent = models.IntegerField(default=0)
    pending_progress_percent = models.IntegerField(null=True, blank=True)
    pending_employee_note = models.TextField(blank=True)
    assignment_attachment = models.FileField(
        upload_to='projects/task_attachments/%Y/%m/',
        null=True,
        blank=True,
        validators=[validate_task_attachment]
    )
    completion_attachment = models.FileField(
        upload_to='projects/task_attachments/%Y/%m/',
        null=True,
        blank=True,
        validators=[validate_task_attachment]
    )

    class Meta:
        ordering = ['order']
        permissions = [
            ('assign_projecttask', 'Can assign project task'),
        ]
        indexes = [
            models.Index(fields=['project', 'order'], name='projects_pr_project_743b2a_idx'),
            models.Index(fields=['responsible_person', 'status'], name='projects_pr_respons_4cf0ef_idx'),
        ]

    # ── Computed properties ────────────────────────────────────────────────────

    @property
    def is_delayed(self):
        """
        Auto-detect delay (G3): True when planned_finish has passed and the
        task is not yet Completed or Under Review.  Does NOT require manual status editing.
        """
        if self.status in ('Completed', 'Under Review'):
            return False
        from django.utils import timezone
        if self.planned_finish and self.planned_finish < timezone.localdate():
            return True
        return False

    @property
    def effective_status(self):
        """Returns 'Delayed' if auto-detected, else the stored status."""
        if self.is_delayed and self.status not in ('Delayed', 'Completed', 'Under Review'):
            return 'Delayed'
        return self.status

    # ── Save override ──────────────────────────────────────────────────────────

    def save(self, *args, **kwargs):
        # --- Fix G12: merge two `objects.get(pk)` calls into one read ---
        is_completed_transition = False
        is_delayed_transition = False
        is_under_review_transition = False
        old = None

        if self.pk:
            try:
                old = ProjectTask.objects.only(
                    'status', 'activity', 'planned_start', 'planned_finish', 'responsible_person').get(pk=self.pk)
                old_status = old.status
            except ProjectTask.DoesNotExist:
                old_status = None

            if self.status == 'Completed' and old_status != 'Completed':
                is_completed_transition = True
            if self.status == 'Delayed' and old_status != 'Delayed':
                is_delayed_transition = True
            if self.status == 'Under Review' and old_status != 'Under Review':
                is_under_review_transition = True
        else:
            if self.status == 'Completed':
                is_completed_transition = True
            if self.status == 'Delayed':
                is_delayed_transition = True
            if self.status == 'Under Review':
                is_under_review_transition = True

        if is_completed_transition and not self.completed_at:
            from django.utils import timezone
            self.completed_at = timezone.now()
        elif self.status != 'Completed' and self.completed_at is not None:
            self.completed_at = None

        super().save(*args, **kwargs)

        from apps.audit.context import get_current_user
        from apps.projects.services import notices
        notices.task_saved(self, old)
        actor = get_current_user()

        if (is_delayed_transition or is_completed_transition or is_under_review_transition) and self.project:
            from django.db import transaction
            from apps.notifications.dispatch import log_activity
            project_name = self.project.name
            activity_text = self.activity
            remarks_text = self.remarks or 'None'
            emp_note_text = self.employee_note or 'None'
            pending_note_text = self.pending_employee_note or emp_note_text
            pending_pct = self.pending_progress_percent
            completed_at_val = self.completed_at
            comp_att_url = self.completion_attachment.url if self.completion_attachment else ''

            def _notify_pms():
                pms = list(self.project.project_managers.filter(is_active=True).select_related('user'))
                for pm in pms:
                    if not pm.user:
                        continue
                    if is_delayed_transition:
                        subject = f"Task Delayed: {activity_text} in Project {project_name}"
                        message = (
                            f"Hello {pm.full_name},\n\n"
                            f"The task '{activity_text}' in project '{project_name}' has been marked as Delayed.\n"
                            f"Remarks: {remarks_text}\n\n"
                            f"Regards,\nFieldTrack System"
                        )
                        log_activity(
                            actor=actor,
                            verb='task_delayed',
                            target=self,
                            metadata={'title': subject, 'message': message, 'remarks': self.remarks or ''},
                            notify_users=[pm.user],
                            email_also=True
                        )
                    if is_completed_transition:
                        subject = f"Task Completed: {activity_text} in Project {project_name}"
                        message = (
                            f"Hello {pm.full_name},\n\n"
                            f"The task '{activity_text}' in project '{project_name}' has been marked as Completed.\n"
                            f"Employee Note: {emp_note_text}\n"
                            f"Completed At: {completed_at_val}\n\n"
                        )
                        if comp_att_url:
                            message += f"See attached proof file: {comp_att_url}\n\n"
                        message += "Regards,\nFieldTrack System"
                        log_activity(
                            actor=actor,
                            verb='task_completed',
                            target=self,
                            metadata={'title': subject, 'message': message, 'employee_note': self.employee_note or ''},
                            notify_users=[pm.user],
                            email_also=True
                        )
                    if is_under_review_transition:
                        subject = f"Task Submitted for Review: {activity_text} in Project {project_name}"
                        pct_str = f"{pending_pct}%" if pending_pct is not None else "N/A"
                        message = (
                            f"Hello {pm.full_name},\n\n"
                            f"The task '{activity_text}' in project '{project_name}' has been submitted for review.\n"
                            f"Submitted Progress: {pct_str}\n"
                            f"Note: {pending_note_text}\n\n"
                            f"Please review and approve or reject this submission.\n\n"
                            f"Regards,\nFieldTrack System"
                        )
                        log_activity(
                            actor=actor,
                            verb='task_submitted',
                            target=self,
                            metadata={
                                'title': subject,
                                'message': message,
                                'pending_progress_percent': pending_pct,
                                'pending_employee_note': self.pending_employee_note or '',
                            },
                            notify_users=[pm.user],
                            email_also=True
                        )

            transaction.on_commit(_notify_pms)


    @property
    def assignment_attachments(self):
        return self.attachments.filter(attachment_type='assignment')

    @property
    def completion_attachments(self):
        return self.attachments.filter(attachment_type='completion')

    def __str__(self):
        project_name = self.project.name if self.project_id else 'Standalone'
        return f"{project_name} - {self.order}. {self.activity}"


class TaskDependency(models.Model):
    """
    Represents a scheduling dependency between two tasks (G1).

    Dependency types follow standard CPM notation:
      FS  Finish-to-Start   — successor starts after predecessor finishes
      SS  Start-to-Start    — successor starts after predecessor starts
      FF  Finish-to-Finish  — successor finishes after predecessor finishes
      SF  Start-to-Finish   — successor finishes after predecessor starts

    lag_days can be negative (lead time).
    """

    DEPENDENCY_TYPE_CHOICES = (
        ('FS', 'Finish-to-Start'),
        ('SS', 'Start-to-Start'),
        ('FF', 'Finish-to-Finish'),
        ('SF', 'Start-to-Finish'),
    )

    predecessor = models.ForeignKey(
        ProjectTask,
        on_delete=models.CASCADE,
        related_name='successor_deps',   # deps where this task is the predecessor
    )
    successor = models.ForeignKey(
        ProjectTask,
        on_delete=models.CASCADE,
        related_name='predecessor_deps',  # deps where this task is the successor
    )
    dep_type = models.CharField(
        max_length=2,
        choices=DEPENDENCY_TYPE_CHOICES,
        default='FS'
    )
    lag_days = models.IntegerField(
        default=0,
        help_text="Positive = lag (delay), Negative = lead (overlap)"
    )

    class Meta:
        unique_together = ('predecessor', 'successor')
        verbose_name = 'Task Dependency'
        verbose_name_plural = 'Task Dependencies'

    def clean(self):
        if self.predecessor_id == self.successor_id:
            raise ValidationError('A task cannot depend on itself.')
        if self.predecessor_id and self.successor_id:
            if self.predecessor.project_id != self.successor.project_id:
                raise ValidationError('Dependencies can only link tasks within the same project.')
            if TaskDependency.has_circular(self.predecessor_id, self.successor_id):
                raise ValidationError(
                    f'Adding this dependency would create a circular dependency chain.'
                )

    def save(self, *args, **kwargs):
        self.full_clean()
        super().save(*args, **kwargs)

    @staticmethod
    def has_circular(predecessor_id: int, successor_id: int) -> bool:
        """
        DFS check: would linking predecessor → successor create a cycle?
        Traverses the successor's outgoing edges (things that depend on it).
        Returns True if predecessor_id is reachable from successor_id.
        """
        visited = set()
        stack = [successor_id]
        while stack:
            node = stack.pop()
            if node == predecessor_id:
                return True
            if node in visited:
                continue
            visited.add(node)
            # Expand: tasks that have `node` as their predecessor
            for dep in TaskDependency.objects.filter(predecessor_id=node).values_list('successor_id', flat=True):
                if dep not in visited:
                    stack.append(dep)
        return False

    def __str__(self):
        return (
            f"Task {self.predecessor_id} → Task {self.successor_id} "
            f"[{self.dep_type}, lag={self.lag_days}d]"
        )


class TaskAttachment(models.Model):
    ATTACHMENT_TYPE_CHOICES = (
        ('assignment', 'Assignment / Reference'),
        ('completion', 'Completion / Proof'),
    )
    task = models.ForeignKey(ProjectTask, on_delete=models.CASCADE, related_name='attachments')
    file = models.FileField(upload_to='projects/task_attachments/%Y/%m/', validators=[validate_task_attachment])
    attachment_type = models.CharField(max_length=20, choices=ATTACHMENT_TYPE_CHOICES, default='assignment')
    created_at = models.DateTimeField(auto_now_add=True)

    @property
    def filename(self):
        return os.path.basename(self.file.name)

    def __str__(self):
        return f"{self.task.activity} - {self.attachment_type} - {self.filename}"


class DailyProgressLog(models.Model):
    project = models.ForeignKey(
        Project,
        on_delete=models.CASCADE,
        related_name='progress_logs'
    )
    date = models.DateField()
    planned_work = models.TextField()
    completed_work = models.TextField()
    manpower_count = models.PositiveIntegerField(null=True, blank=True)
    delay_reason = models.TextField(blank=True)
    supervisor_name = models.CharField(max_length=255)
    logged_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='progress_logs'
    )
    
    sync_uuid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False, db_index=True)
    client_event_time = models.DateTimeField(null=True, blank=True)
    synced_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.project.name} - {self.date}"


class ManpowerDeployment(models.Model):
    TRADE_CHOICES = (
        ('Project Engineer', 'Project Engineer'),
        ('Site Engineer', 'Site Engineer'),
        ('Supervisor', 'Supervisor'),
        ('Duct Technician', 'Duct Technician'),
        ('Pipe Fitter', 'Pipe Fitter'),
        ('Electrician', 'Electrician'),
        ('Insulation Team', 'Insulation Team'),
        ('Helper', 'Helper'),
    )

    project = models.ForeignKey(
        Project,
        on_delete=models.CASCADE,
        related_name='manpower_logs'
    )
    date = models.DateField()
    trade = models.CharField(max_length=50, choices=TRADE_CHOICES)
    required_count = models.PositiveIntegerField()
    present_count = models.PositiveIntegerField(null=True, blank=True)
    
    sync_uuid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False, db_index=True)
    client_event_time = models.DateTimeField(null=True, blank=True)
    synced_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        unique_together = ('project', 'date', 'trade')

    def __str__(self):
        return f"{self.project.name} - {self.date} - {self.trade}"


class ProjectMaterial(models.Model):
    project = models.ForeignKey(
        Project,
        on_delete=models.CASCADE,
        related_name='materials'
    )
    material_name = models.CharField(max_length=255)
    unit = models.CharField(max_length=50)
    required_qty = models.DecimalField(max_digits=10, decimal_places=2)
    received_qty = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    remarks = models.TextField(blank=True)
    last_alert_at = models.DateTimeField(null=True, blank=True)

    @property
    def balance(self):
        return self.required_qty - self.received_qty

    def save(self, *args, **kwargs):
        from django.db import transaction
        from django.utils import timezone

        is_trigger = False
        if self.received_qty == 0:
            if self.pk:
                try:
                    old_received = ProjectMaterial.objects.only('received_qty').get(pk=self.pk).received_qty
                    if old_received > 0:
                        is_trigger = True
                except ProjectMaterial.DoesNotExist:
                    is_trigger = True
            else:
                is_trigger = True

        super().save(*args, **kwargs)

        if is_trigger and self.project_id and self.project.completion_date:
            today = timezone.localdate()
            already_alerted_today = (
                self.last_alert_at is not None
                and timezone.localtime(self.last_alert_at).date() >= today
            )
            days_left = (self.project.completion_date - today).days
            if not already_alerted_today and days_left <= 7:
                now_ts = timezone.now()
                ProjectMaterial.objects.filter(pk=self.pk).update(last_alert_at=now_ts)
                self.last_alert_at = now_ts

                project_id = self.project_id
                project_name = self.project.name
                completion_date = self.project.completion_date
                material_name = self.material_name

                def _send_material_alerts():
                    from apps.notifications.dispatch import send_email_notification
                    pms = list(
                        self.project.project_managers.filter(is_active=True).select_related('user')
                    )
                    for pm in pms:
                        if pm.user:
                            subject = f"URGENT: Material Zero-Received: {material_name} in Project {project_name}"
                            message = (
                                f"Hello {pm.full_name},\n\n"
                                f"The material '{material_name}' in project '{project_name}' has 0 received quantity, "
                                f"and the project completion deadline is approaching on {completion_date} "
                                f"(in {days_left} days).\n\n"
                                f"Regards,\nFieldTrack System"
                            )
                            send_email_notification(pm.user, subject, message)

                transaction.on_commit(_send_material_alerts)

    def __str__(self):
        return f"{self.project.name} - {self.material_name}"


class ProjectSignOff(models.Model):
    project = models.OneToOneField(
        Project,
        on_delete=models.CASCADE,
        related_name='sign_off'
    )
    project_manager_name = models.CharField(max_length=255, blank=True)
    project_manager_signed_at = models.DateTimeField(null=True, blank=True)

    site_engineer_name = models.CharField(max_length=255, blank=True)
    site_engineer_signed_at = models.DateTimeField(null=True, blank=True)

    consultant_name = models.CharField(max_length=255, blank=True)
    consultant_signed_at = models.DateTimeField(null=True, blank=True)
    consultant_ip = models.GenericIPAddressField(null=True, blank=True)

    client_representative_name = models.CharField(max_length=255, blank=True)
    client_representative_signed_at = models.DateTimeField(null=True, blank=True)
    client_representative_ip = models.GenericIPAddressField(null=True, blank=True)

    signed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name='project_signoffs',
    )
    on_behalf = models.BooleanField(default=False)

    def __str__(self):
        return f"Sign-off for {self.project.name}"


class ProjectTaskReply(models.Model):
    task = models.ForeignKey(ProjectTask, on_delete=models.CASCADE, related_name='replies')
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='task_replies')
    message = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at']

    def __str__(self):
        return f"Reply by {self.user.email} on task #{self.task.id}"


class GanttImportBatch(models.Model):
    """
    Tracks staged Gantt Excel import batches.
    Binds the batch to authenticated user, selected project, workbook checksum, and expiry.
    Enforces atomic, idempotent confirmation without duplicate ProjectTask creation.
    """
    STATUS_CHOICES = (
        ('staged', 'Staged'),
        ('completed', 'Completed'),
        ('failed', 'Failed'),
    )

    uuid = models.UUIDField(default=uuid.uuid4, unique=True, editable=False, db_index=True)
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='gantt_import_batches')
    user = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL, related_name='gantt_import_batches')
    filename = models.CharField(max_length=255)
    file_sha256 = models.CharField(max_length=64, db_index=True)
    detected_format = models.CharField(max_length=100)
    selected_sheet = models.CharField(max_length=255)
    staged_data = models.JSONField(default=dict)
    imported_task_ids = models.JSONField(default=list)
    task_count = models.PositiveIntegerField(default=0)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='staged')
    expires_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['project', 'status']),
            models.Index(fields=['uuid', 'status']),
        ]

    @property
    def is_expired(self):
        from django.utils import timezone
        return timezone.now() > self.expires_at

    def __str__(self):
        return f"Gantt Import {self.uuid} ({self.filename}) - {self.status}"


from apps.projects.scoping import get_scoped_project_task_queryset

