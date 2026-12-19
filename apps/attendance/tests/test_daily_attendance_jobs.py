import decimal
from datetime import date, datetime, time, timedelta
from io import StringIO
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.attendance.coverage_service import get_daily_attendance_job_health
from apps.attendance.models import (
    AttendanceAbsentLog,
    AttendanceCoverageRecord,
    AttendancePolicy,
    DailyAttendanceJobRun,
)
from apps.attendance.reporting_service import get_daily_report_data
from apps.branches.models import Branch, OfficeSchedule
from apps.employees.models import Department, Designation, Employee, EmployeeProfile, EmployeeStatus
from apps.leave.models import LeaveType

User = get_user_model()
BD_TZ = ZoneInfo("Asia/Dhaka")
ALL_WEEKDAYS = [
    "saturday",
    "sunday",
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
]


class DailyAttendanceJobsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch = Branch.objects.create(
            name="Cron HQ",
            latitude=decimal.Decimal("23.810300"),
            longitude=decimal.Decimal("90.412500"),
            radius_meters=200,
        )
        OfficeSchedule.objects.update_or_create(
            branch=cls.branch,
            defaults={
                "office_start_time": time(9, 0),
                "office_end_time": time(18, 0),
                "working_days": ALL_WEEKDAYS,
            },
        )
        AttendancePolicy.objects.create(branch=cls.branch)
        cls.dept = Department.objects.create(name="Ops", is_global=True)
        cls.desig = Designation.objects.create(name="Analyst")
        cls.admin = User.objects.create_superuser(email="cron_adm@example.com", password="pass", role="admin")
        cls.staff_user = User.objects.create_user(email="cron_emp@example.com", password="pass", role="staff")
        today = timezone.localdate()
        joined = today - timedelta(days=3)
        cls.master = Employee.objects.create(
            user=cls.staff_user,
            employee_number="EMP-CRON-01",
            first_name="Cron",
            last_name="Worker",
            phone="01790000001",
            branch=cls.branch,
            department=cls.dept,
            designation=cls.desig,
            joined_date=joined,
            status=EmployeeStatus.ACTIVE,
        )
        cls.emp = EmployeeProfile.objects.create(
            user=cls.staff_user,
            master_employee=cls.master,
            employee_id="EMP-CRON-01",
            full_name="Cron Worker",
            branch=cls.branch,
            joined_date=joined,
            is_active=True,
        )

    def test_order_runs_reconcile_then_mark_absences(self):
        yesterday = timezone.localdate() - timedelta(days=1)
        seen = []

        def fake_call_command(name, *args, **kwargs):
            seen.append((name, kwargs.get("date"), kwargs.get("dry_run")))

        with patch(
            "apps.attendance.management.commands.run_daily_attendance_jobs.call_command",
            side_effect=fake_call_command,
        ):
            call_command("run_daily_attendance_jobs", stdout=StringIO(), stderr=StringIO())

        self.assertEqual(
            seen,
            [
                ("reconcile_coverage", yesterday.strftime("%Y-%m-%d"), False),
                ("mark_daily_absences", yesterday.strftime("%Y-%m-%d"), False),
            ],
        )
        run = DailyAttendanceJobRun.objects.get()
        self.assertEqual(run.target_date, yesterday)
        self.assertEqual(run.status, "success")
        self.assertIsNotNone(run.completed_at)

    def test_stops_immediately_when_reconcile_coverage_fails(self):
        yesterday = timezone.localdate() - timedelta(days=1)
        seen = []

        def fake_call_command(name, *args, **kwargs):
            seen.append(name)
            if name == "reconcile_coverage":
                raise RuntimeError("coverage failure")

        with patch(
            "apps.attendance.management.commands.run_daily_attendance_jobs.call_command",
            side_effect=fake_call_command,
        ):
            with self.assertRaises(CommandError):
                call_command("run_daily_attendance_jobs", stdout=StringIO(), stderr=StringIO())

        self.assertEqual(seen, ["reconcile_coverage"])
        run = DailyAttendanceJobRun.objects.get()
        self.assertEqual(run.target_date, yesterday)
        self.assertEqual(run.status, "failed")
        self.assertIn("coverage failure", run.error_message)

    def test_end_to_end_reconciles_coverage_and_marks_absence(self):
        LeaveType.objects.create(
            name="Annual Leave",
            default_days_per_year=14,
            is_active=True,
            is_default=True,
        )
        yesterday = timezone.localdate() - timedelta(days=1)
        call_command(
            "run_daily_attendance_jobs",
            date=yesterday.strftime("%Y-%m-%d"),
            stdout=StringIO(),
            stderr=StringIO(),
        )

        cov = AttendanceCoverageRecord.objects.get(employee=self.emp, date=yesterday)
        self.assertEqual(cov.coverage_state, "complete")
        report = get_daily_report_data(report_date=yesterday, employee_queryset=EmployeeProfile.objects.filter(pk=self.emp.pk))
        self.assertTrue(report["rows"][0]["is_absent"])
        self.assertFalse(report["rows"][0]["needs_review"])
        self.assertTrue(
            AttendanceAbsentLog.objects.filter(employee=self.emp, date=yesterday).exists()
        )
        run = DailyAttendanceJobRun.objects.get()
        self.assertEqual(run.status, "success")

    def test_dry_run_skips_persisting_job_run(self):
        yesterday = timezone.localdate() - timedelta(days=1)
        call_command(
            "run_daily_attendance_jobs",
            date=yesterday.strftime("%Y-%m-%d"),
            dry_run=True,
            stdout=StringIO(),
            stderr=StringIO(),
        )
        self.assertFalse(DailyAttendanceJobRun.objects.exists())
        self.assertFalse(AttendanceCoverageRecord.objects.exists())

    def test_rejects_today_or_future_date(self):
        today_str = timezone.localdate().strftime("%Y-%m-%d")
        with self.assertRaises(CommandError):
            call_command("run_daily_attendance_jobs", date=today_str, stdout=StringIO(), stderr=StringIO())
        self.assertFalse(DailyAttendanceJobRun.objects.exists())

    def test_dashboard_cotton_alert_never_run_then_healthy_and_failed(self):
        fixed_today = date(2026, 12, 20)
        fixed_joined = date(2026, 12, 18)
        self.master.joined_date = fixed_joined
        self.master.save(update_fields=["joined_date"])
        self.emp.joined_date = fixed_joined
        self.emp.save(update_fields=["joined_date"])

        # Dec 18 and Dec 19 both lack coverage -> 2 missing days, Never run
        health_before = get_daily_attendance_job_health(today=fixed_today)
        self.assertEqual(health_before["daily_job_last_run_display"], "Never")
        self.assertEqual(health_before["coverage_missing_days"], 2)
        self.assertTrue(health_before["coverage_has_warning"])

        self.client.force_login(self.admin)
        with patch("apps.admin_panel.dashboard_services.timezone.localdate", return_value=fixed_today):
            resp = self.client.get(reverse("dashboard") + "?role_view=admin")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'role="alert"')
        self.assertContains(resp, "Last run: Never, 2 missing days")

        # Mark coverage complete for Dec 18 and Dec 19 + record 01:00 AM run on Dec 20
        for d in (date(2026, 12, 18), date(2026, 12, 19)):
            AttendanceCoverageRecord.objects.create(
                employee=self.emp,
                date=d,
                coverage_state="complete",
                attestation_source="ingestion_reconciler",
            )
        run_dt = datetime(2026, 12, 20, 1, 0, tzinfo=BD_TZ)
        run = DailyAttendanceJobRun.objects.create(
            target_date=date(2026, 12, 19),
            status="success",
            started_at=run_dt,
            completed_at=run_dt,
        )

        with patch("apps.admin_panel.dashboard_services.timezone.localdate", return_value=fixed_today):
            resp_ok = self.client.get(reverse("dashboard") + "?role_view=admin")
        self.assertEqual(resp_ok.status_code, 200)
        self.assertContains(resp_ok, "Last run: 20 Dec 01:00, 0 missing days")

        # Failed run displays danger alert with error
        run.status = "failed"
        run.error_message = "DB timeout"
        run.save(update_fields=["status", "error_message"])
        with patch("apps.admin_panel.dashboard_services.timezone.localdate", return_value=fixed_today):
            resp_fail = self.client.get(reverse("dashboard") + "?role_view=admin")
        self.assertEqual(resp_fail.status_code, 200)
        self.assertContains(resp_fail, "Last run: 20 Dec 01:00 (Failed), 0 missing days")
        self.assertContains(resp_fail, "DB timeout")
