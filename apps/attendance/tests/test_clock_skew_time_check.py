import decimal
import json
import uuid
from datetime import date, datetime, time, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.attendance.lifecycle_service import AttendanceLifecycleService
from apps.attendance.models import (
    Attendance,
    AttendanceActivityLog,
    AttendanceAuditLog,
    AttendanceCorrectionRequest,
    AttendancePolicy,
)
from apps.attendance.reporting_service import get_daily_report_data, get_monthly_report_data
from apps.branches.models import Branch, OfficeSchedule
from apps.employees.models import Department, Designation, Employee, EmployeeProfile, EmployeeStatus

User = get_user_model()
UTC = ZoneInfo("UTC")
BD_TZ = ZoneInfo("Asia/Dhaka")


class ClockSkewTimeCheckTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch = Branch.objects.create(
            name="Skew HQ",
            latitude=decimal.Decimal("23.810300"),
            longitude=decimal.Decimal("90.412500"),
            radius_meters=200,
        )
        OfficeSchedule.objects.update_or_create(
            branch=cls.branch,
            defaults={
                "office_start_time": time(9, 0),
                "office_end_time": time(18, 0),
                "working_days": ["saturday", "sunday", "monday", "tuesday", "wednesday", "thursday"],
            },
        )
        AttendancePolicy.objects.create(
            branch=cls.branch,
            gps_required="required",
            max_gps_accuracy_meters=100,
            photo_required=False,
        )
        cls.dept = Department.objects.create(name="Field", is_global=True)
        cls.desig = Designation.objects.create(name="Rep")
        cls.admin = User.objects.create_superuser(email="skew_adm@example.com", password="pass", role="admin")
        cls.user = User.objects.create_user(email="skew_emp@example.com", password="pass", role="staff")
        cls.master = Employee.objects.create(
            user=cls.user,
            employee_number="EMP-SKW-01",
            first_name="Clock",
            last_name="Skew",
            phone="01780000001",
            branch=cls.branch,
            department=cls.dept,
            designation=cls.desig,
            joined_date=date(2026, 1, 1),
            status=EmployeeStatus.ACTIVE,
        )
        cls.emp = EmployeeProfile.objects.create(
            user=cls.user,
            master_employee=cls.master,
            employee_id="EMP-SKW-01",
            full_name="Clock Skew",
            phone="01780000001",
            branch=cls.branch,
            is_active=True,
            joined_date=date(2026, 1, 1),
        )

    def test_40m_behind_offline_checkout_flags_review_preserves_time_logs_both_and_hr_clears(self):
        """Phone 40m behind: no silent shift, flags needs_time_review, logs both times, shows Time Check badge, HR clears."""
        # Working day: Thursday 2026-12-17
        ci_dt = datetime(2026, 12, 17, 9, 5, 0, tzinfo=BD_TZ)
        att = Attendance.objects.create(
            employee=self.emp,
            date=date(2026, 12, 17),
            attendance_type="check_in",
            type="office",
            status="on_time",
            check_in_time=ci_dt,
        )

        # Phone clock is 40 minutes behind server when syncing checkout
        server_now = datetime(2026, 12, 17, 18, 40, 0, tzinfo=BD_TZ).astimezone(UTC)
        client_co = server_now - timedelta(minutes=40)  # 18:00 BD
        co_uuid = str(uuid.uuid4())

        self.client.force_login(self.user)
        batch = {
            "items": [
                {
                    "uuid": co_uuid,
                    "action": "check_out",
                    "payload": {
                        "session_id": att.id,
                        "latitude": 23.8103,
                        "longitude": 90.4125,
                        "accuracy": 20,
                        "client_event_time": client_co.isoformat(),
                    },
                }
            ]
        }

        with patch("django.utils.timezone.now", return_value=server_now), patch(
            "apps.attendance.transaction_service.notify_admins"
        ):
            resp = self.client.post(
                reverse("attendance:bulk_sync"),
                data=json.dumps(batch),
                content_type="application/json",
            )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["synced"], 1)

        att.refresh_from_db()
        # No silent shift: check_out_time remains client_co
        self.assertEqual(att.check_out_time, client_co)
        self.assertEqual(att.client_event_time, client_co)
        self.assertEqual(att.synced_at, server_now)
        self.assertTrue(att.needs_time_review)

        # Both client & server times saved in AttendanceAuditLog and AttendanceActivityLog
        audit = AttendanceAuditLog.objects.filter(attendance=att, action="time_check_flag").first()
        self.assertIsNotNone(audit)
        self.assertIn(client_co.isoformat(), audit.reason)
        self.assertIn(server_now.isoformat(), audit.reason)

        act = AttendanceActivityLog.objects.filter(employee=self.emp, action="time_check_flag").first()
        self.assertIsNotNone(act)
        self.assertIn("06:00:00 PM", act.description)
        self.assertIn("06:40:00 PM", act.description)

        # Report surfaces expose needs_time_review and Cotton "Time Check" badge
        self.client.force_login(self.admin)
        frozen = datetime(2026, 12, 18, 12, 0, 0, tzinfo=BD_TZ)
        with patch("django.utils.timezone.now", return_value=frozen):
            daily_data = get_daily_report_data(report_date=date(2026, 12, 17), employee_id=self.emp.id)
            self.assertTrue(daily_data["rows"][0]["needs_time_review"])

            monthly_data = get_monthly_report_data(2026, 12, employee_id=self.emp.id)
            self.assertTrue(monthly_data["rows"][0]["needs_time_review"])

            for url in (
                reverse("admin_panel:reports_daily") + f"?date=2026-12-17&employee={self.emp.id}",
                reverse("admin_panel:reports_monthly") + f"?year=2026&month=12&employee={self.emp.id}",
                reverse("admin_panel:reports_employee", kwargs={"pk": self.emp.id}) + "?year=2026&month=12",
                reverse("admin_panel:reports_employee_day", kwargs={"pk": self.emp.id, "date_str": "2026-12-17"}),
            ):
                page = self.client.get(url)
                self.assertEqual(page.status_code, 200, url)
                self.assertContains(page, "Time Check", msg_prefix=url)
                self.assertContains(page, "ft-badge", msg_prefix=url)

        # HR approves Time Check -> flag cleared and badge removed from reports
        approve_resp = self.client.post(
            reverse("admin_panel:attendance_approve_time_check", kwargs={"pk": att.pk})
        )
        self.assertEqual(approve_resp.status_code, 302)
        att.refresh_from_db()
        self.assertFalse(att.needs_time_review)
        self.assertTrue(
            AttendanceAuditLog.objects.filter(attendance=att, action="time_check_approved").exists()
        )
        self.assertTrue(
            AttendanceActivityLog.objects.filter(employee=self.emp, action="time_check_approved").exists()
        )

        with patch("django.utils.timezone.now", return_value=frozen):
            daily_after = self.client.get(
                reverse("admin_panel:reports_daily") + f"?date=2026-12-17&employee={self.emp.id}"
            )
            self.assertNotContains(daily_after, "Time Check")

    @override_settings(ATTENDANCE_CLIENT_TIME_SKEW_REVIEW_MINUTES=60)
    def test_configurable_threshold_respects_custom_minutes_and_correction_clears_flag(self):
        """40m gap does not flag when threshold is 60m; correction approval clears an existing flag."""
        server_now = datetime(2026, 12, 16, 10, 0, 0, tzinfo=BD_TZ).astimezone(UTC)
        client_ci = server_now - timedelta(minutes=40)
        ci_uuid = str(uuid.uuid4())

        self.client.force_login(self.user)
        with patch("django.utils.timezone.now", return_value=server_now), patch(
            "apps.attendance.transaction_service.notify_admins"
        ):
            r = self.client.post(
                reverse("attendance:bulk_sync"),
                data=json.dumps({
                    "items": [{
                        "uuid": ci_uuid,
                        "action": "check_in",
                        "payload": {
                            "latitude": 23.8103,
                            "longitude": 90.4125,
                            "accuracy": 20,
                            "client_event_time": client_ci.isoformat(),
                        },
                    }]
                }),
                content_type="application/json",
            )
        self.assertEqual(r.status_code, 200)
        att = Attendance.objects.get(sync_uuid=ci_uuid)
        self.assertFalse(att.needs_time_review)

        # If flagged, approving an AttendanceCorrectionRequest clears needs_time_review
        att.needs_time_review = True
        att.save(update_fields=["needs_time_review"])
        corr = AttendanceCorrectionRequest.objects.create(
            attendance=att,
            reason="Verified time",
            check_in_time=datetime(2026, 12, 16, 9, 20, 0, tzinfo=BD_TZ),
            check_out_time=datetime(2026, 12, 16, 18, 0, 0, tzinfo=BD_TZ),
        )
        with patch("django.utils.timezone.now", return_value=server_now + timedelta(hours=9)):
            AttendanceLifecycleService.process_attendance_correction(self.admin, corr.pk, "approve")
        att.refresh_from_db()
        self.assertFalse(att.needs_time_review)
