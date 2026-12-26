"""The commands of docs/scheduling.md: a second run changes nothing, a failure is seen, and Settings shows the last run."""
import re
from datetime import timedelta
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.management import CommandError, call_command
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.backups.models import BackupRecord, GoogleDriveConfig
from apps.employees.models import Employee, EmployeeDocument, EmployeeProfile, EmployeeSuspension, EmploymentHistory
from apps.notifications import outbox
from apps.notifications.models import Notification
from apps.schedule.models import ScheduleEvent
from apps.tenants.models import JobRun, Tenant
from apps.tenants.settings_views import JobsView
from apps.workflow.models import WorkflowAction, WorkflowDefinition, WorkflowInstance, WorkflowStep

User = get_user_model()


class JobTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command('bootstrap_rbac', verbosity=0)
        cls.tenant = Tenant.objects.first() or Tenant.objects.create(name='Co', slug='co')
        cls.boss = User.objects.create_superuser(email='boss@example.test', password='Boss-pass-1', role='admin')
        cls.user = User.objects.create_user(email='worker@example.test', password='Work-pass-1', role='staff')
        cls.profile, _ = EmployeeProfile.objects.get_or_create(user=cls.user, defaults={'full_name': 'Worker', 'joined_date': timezone.localdate()})
        cls.employee = Employee.objects.filter(user=cls.user).first() or Employee.objects.create(user=cls.user, employee_number='E-1', first_name='Worker', last_name='One', joined_date=timezone.localdate())

    def run_job(self, name, **options):
        with self.captureOnCommitCallbacks(execute=True):
            call_command(name, stdout=StringIO(), **options)

    def twice(self, name, count):
        self.run_job(name)
        first = count()
        self.run_job(name)
        self.assertEqual(count(), first)
        return first

    def test_expiring_documents_are_announced_once(self):
        soon = timezone.localdate() + timedelta(days=5)
        EmployeeDocument.objects.create(employee=self.profile, document_type='nid', expiry_date=soon)
        EmployeeDocument.objects.create(employee_master=self.employee, document_type='passport', expiry_date=soon)  # no sign-in, no profile
        self.run_job('check_expiring_documents')
        outbox.drain()
        told, sent = Notification.objects.count(), len(mail.outbox)
        self.assertEqual((told, sent), (4, 2))
        Notification.objects.update(is_read=True)
        self.run_job('check_expiring_documents')
        outbox.drain()
        self.assertEqual((Notification.objects.count(), len(mail.outbox)), (told, sent))

    def test_a_suspension_ends_once(self):
        Employee.objects.filter(pk=self.employee.pk).update(status='suspended', is_suspended=True)
        EmployeeSuspension.objects.create(employee=self.employee, suspension_start_date=timezone.localdate() - timedelta(days=3), suspension_end_date=timezone.localdate(),
                                          suspension_reason='x', auto_reactivate=True, previous_status='active')
        self.assertGreater(self.twice('reactivate_suspended', EmploymentHistory.objects.count), 0)
        self.employee.refresh_from_db()
        self.assertFalse(self.employee.is_suspended)

    def test_an_event_is_announced_once(self):
        now = timezone.localtime()
        event = ScheduleEvent.objects.create(title='Visit', date=now.date(), start_time=now.time(), created_by=self.boss)
        event.assigned_to.add(self.profile)
        self.assertEqual(self.twice('dispatch_event_reminders', lambda: Notification.objects.filter(notif_type='schedule_event').count()), 1)

    def test_a_late_approval_is_passed_on_once(self):
        flow = WorkflowDefinition.objects.create(code='T', module='leave', name='T')
        WorkflowStep.objects.create(workflow=flow, step_number=1, name='A', from_status='pending', to_status='approved', escalation_role='admin')
        WorkflowInstance.objects.create(definition=flow, object_type='leave_request', object_id='1', initiated_by=self.user, sla_deadline=timezone.now() - timedelta(hours=1))
        self.assertEqual(self.twice('check_workflow_sla', WorkflowAction.objects.count), 1)

    def test_one_daily_backup_a_day_and_a_failure_is_seen(self):
        GoogleDriveConfig.get_config()
        GoogleDriveConfig.objects.update(auto_daily_enabled=True)

        def backup(backup_type):
            return BackupRecord.objects.create(backup_type=backup_type, status='completed', file_name='x.json')
        with patch('apps.backups.management.commands.run_backup.create_backup', side_effect=RuntimeError('disk full')), self.assertRaises(CommandError):
            self.run_job('run_backup')
        run = JobRun.objects.filter(name='run_backup').first()
        self.assertEqual((run.ok, run.error), (False, 'CommandError'))
        with patch('apps.backups.management.commands.run_backup.create_backup', side_effect=backup):
            self.assertEqual(self.twice('run_backup', BackupRecord.objects.count), 1)

    def test_attendance_jobs_twice(self):
        for name in ('send_missing_checkout_reminders', 'generate_ot_candidates', 'run_daily_attendance_jobs'):
            with self.subTest(job=name):
                self.twice(name, Notification.objects.count)

    def test_a_dry_run_leaves_no_trace(self):
        self.run_job('check_workflow_sla', dry_run=True)
        self.assertFalse(JobRun.objects.exists())

    def test_settings_shows_every_job_of_the_documentation(self):
        text = Path(settings.BASE_DIR, 'docs/scheduling.md').read_text(encoding='utf-8')
        table = {name.split()[0] for name in re.findall(r'^\| `([^`]+)`', text, re.M)}
        crontab = set(re.findall(r'manage\.py (\w+)', text.split('```cron')[1].split('```')[0]))
        self.assertEqual(table, set(JobsView.JOBS))
        self.assertEqual(table, crontab)
        for name in table - {'run_backup'}:
            self.run_job(name)
        self.assertEqual(set(JobRun.objects.filter(ok=True).values_list('name', flat=True)), table - {'run_backup'})
        self.client.force_login(self.boss)
        page = self.client.get(reverse('settings:jobs'))
        self.assertContains(page, 'Never', count=1)
