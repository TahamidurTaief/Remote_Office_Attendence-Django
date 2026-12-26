import decimal
import json
import os
import tempfile
import uuid
from datetime import date, datetime, time
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from apps.attendance.lifecycle_service import AttendanceLifecycleService
from apps.attendance.models import Attendance, AttendancePolicy, ForgotCheckoutRequest
from apps.attendance.tests.rights import allow_attendance_approval
from apps.attendance.reporting_service import get_monthly_report_data
from apps.attendance.schedule_utils import (
    get_current_active_session_info,
    is_session_open_for_event,
)
from apps.attendance.transaction_service import (
    AttendanceTransactionError,
    AttendanceTransactionService,
)
from apps.branches.models import Branch, OfficeSchedule
from apps.employees.models import Employee, EmployeeProfile

User = get_user_model()
BD_TZ = ZoneInfo("Asia/Dhaka")


class MissedCheckoutWindowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch = Branch.objects.create(
            name="Window HQ",
            latitude=decimal.Decimal("23.810300"),
            longitude=decimal.Decimal("90.412500"),
            radius_meters=200,
        )
        cls.schedule, _ = OfficeSchedule.objects.update_or_create(
            branch=cls.branch,
            defaults={
                "office_start_time": time(9, 0),
                "office_end_time": time(18, 0),
                "late_after_minutes": 15,
            },
        )
        cls.policy = AttendancePolicy.objects.create(
            branch=cls.branch,
            gps_required="required",
            max_gps_accuracy_meters=100,
            photo_required=False,
            shift_lifecycle_enforced=True,
        )

        cls.user = User.objects.create_user(
            email="mon_staff@example.com",
            password="password123",
            role="staff",
        )
        cls.mgr_user = User.objects.create_user(
            email="mon_mgr@example.com",
            password="password123",
            role="staff",
        )
        cls.hr_user = User.objects.create_user(
            email="mon_hr@example.com",
            password="password123",
            role="hr",
        )
        allow_attendance_approval(cls.hr_user)

        cls.mgr_master = Employee.objects.create(
            user=cls.mgr_user,
            employee_number="MGR-WIN-01",
            first_name="Mgr",
            last_name="One",
            joined_date=date(2026, 1, 1),
        )
        cls.mgr_emp = EmployeeProfile.objects.create(
            user=cls.mgr_user,
            master_employee=cls.mgr_master,
            employee_id="MGR-WIN-01",
            full_name="Mgr One",
            phone="01710000101",
            branch=cls.branch,
            is_active=True,
            joined_date=date(2026, 1, 1),
        )

        cls.master = Employee.objects.create(
            user=cls.user,
            employee_number="EMP-WIN-01",
            first_name="Mon",
            last_name="Staff",
            reporting_manager=cls.mgr_master,
            joined_date=date(2026, 1, 1),
        )
        cls.emp = EmployeeProfile.objects.create(
            user=cls.user,
            master_employee=cls.master,
            employee_id="EMP-WIN-01",
            full_name="Mon Staff",
            phone="01710000102",
            branch=cls.branch,
            is_active=True,
            overtime_enabled=True,
            joined_date=date(2026, 1, 1),
        )

        cls.night_user = User.objects.create_user(
            email="night_win@example.com",
            password="password123",
            role="staff",
        )
        cls.night_master = Employee.objects.create(
            user=cls.night_user,
            employee_number="EMP-NGT-WIN",
            first_name="Night",
            last_name="Win",
            shift="Night Shift (22:00 - 06:00)",
            joined_date=date(2026, 1, 1),
        )
        cls.night_emp = EmployeeProfile.objects.create(
            user=cls.night_user,
            master_employee=cls.night_master,
            employee_id="EMP-NGT-WIN",
            full_name="Night Win",
            phone="01710000103",
            branch=cls.branch,
            is_active=True,
            joined_date=date(2026, 1, 1),
        )

        cls.noshift_branch = Branch.objects.create(
            name="Unresolved Branch",
            latitude=decimal.Decimal("23.810300"),
            longitude=decimal.Decimal("90.412500"),
            radius_meters=200,
        )
        OfficeSchedule.objects.filter(branch=cls.noshift_branch).delete()
        AttendancePolicy.objects.create(
            branch=cls.noshift_branch,
            gps_required="required",
            max_gps_accuracy_meters=100,
            photo_required=False,
        )
        cls.noshift_user = User.objects.create_user(
            email="noshift_win@example.com",
            password="password123",
            role="staff",
        )
        cls.noshift_emp = EmployeeProfile.objects.create(
            user=cls.noshift_user,
            employee_id="EMP-NOSHF-WIN",
            full_name="No Shift Win",
            phone="01710000104",
            branch=cls.noshift_branch,
            is_active=True,
            joined_date=date(2026, 1, 1),
        )

    def _mon_0900(self):
        return datetime(2026, 12, 14, 9, 0, 0, tzinfo=BD_TZ)

    def test_1_mon_0900_checkin_checkout_mon_2330_allowed_14_5h(self):
        """Mon 09:00 check-in, checkout Mon 23:30 -> allowed, hours 14.5."""
        mon_in = self._mon_0900()
        mon_2330 = datetime(2026, 12, 14, 23, 30, 0, tzinfo=BD_TZ)

        with patch("django.utils.timezone.now", return_value=mon_in), patch(
            "apps.attendance.transaction_service.notify_admins"
        ):
            ci = AttendanceTransactionService.check_in(
                self.user,
                {"latitude": 23.8103, "longitude": 90.4125, "accuracy": 20},
                validate_photo=False,
            )

        with patch("django.utils.timezone.now", return_value=mon_2330), patch(
            "apps.attendance.transaction_service.notify_admins"
        ):
            co = AttendanceTransactionService.check_out(
                self.user,
                {"latitude": 23.8103, "longitude": 90.4125, "accuracy": 20},
                validate_photo=False,
            )
            self.assertTrue(co["success"])
            self.assertEqual(co["total_hours"], 14.5)

        att = Attendance.objects.get(pk=ci["session_id"])
        self.assertEqual(att.check_out_time, mon_2330)
        self.assertEqual(float(att.total_hours), 14.5)

    def test_2_mon_0900_checkin_checkout_tue_0010_rejected_null_checkout(self):
        """Mon 09:00 check-in, checkout Tue 00:10 -> 400 UNRESOLVED_PREVIOUS_SESSION, check_out_time NULL."""
        mon_in = self._mon_0900()
        tue_0010 = datetime(2026, 12, 15, 0, 10, 0, tzinfo=BD_TZ)

        with patch("django.utils.timezone.now", return_value=mon_in), patch(
            "apps.attendance.transaction_service.notify_admins"
        ):
            ci = AttendanceTransactionService.check_in(
                self.user,
                {"latitude": 23.8103, "longitude": 90.4125, "accuracy": 20},
                validate_photo=False,
            )

        with patch("django.utils.timezone.now", return_value=tue_0010):
            with self.assertRaises(AttendanceTransactionError) as cm:
                AttendanceTransactionService.check_out(
                    self.user,
                    {"latitude": 23.8103, "longitude": 90.4125, "accuracy": 20},
                    validate_photo=False,
                )
            self.assertEqual(cm.exception.status_code, 400)
            self.assertEqual(cm.exception.payload.get("code"), "UNRESOLVED_PREVIOUS_SESSION")

        att = Attendance.objects.get(pk=ci["session_id"])
        self.assertIsNone(att.check_out_time)
        self.assertIsNone(att.total_hours)

    def test_3_mon_missed_tue_0830_status_and_ui(self):
        """Mon missed, Tue 08:30 status page -> active_session None, unresolved_session = Monday."""
        mon_in = self._mon_0900()
        tue_0830 = datetime(2026, 12, 15, 8, 30, 0, tzinfo=BD_TZ)

        with patch("django.utils.timezone.now", return_value=mon_in), patch(
            "apps.attendance.transaction_service.notify_admins"
        ):
            ci = AttendanceTransactionService.check_in(
                self.user,
                {"latitude": 23.8103, "longitude": 90.4125, "accuracy": 20},
                validate_photo=False,
            )

        self.client.force_login(self.user)
        with patch("django.utils.timezone.now", return_value=tue_0830), patch(
            "django.utils.timezone.localtime", return_value=tue_0830
        ):
            info = get_current_active_session_info(self.emp, now=tue_0830, policy=self.policy)
            self.assertIsNone(info["active_session"])
            self.assertIsNotNone(info["unresolved_session"])
            self.assertEqual(info["unresolved_session"].id, ci["session_id"])

            status_resp = self.client.get(reverse("attendance:status") + "?format=json")
            self.assertEqual(status_resp.status_code, 200)
            data = status_resp.json()
            self.assertFalse(data["has_active_session"])
            self.assertIsNone(data["active_session_id"])
            self.assertEqual(data["unresolved_past_sessions_count"], 1)

            for url_name in ("staff:home", "staff:check_in"):
                page = self.client.get(reverse(url_name))
                self.assertEqual(page.status_code, 200)
                self.assertContains(page, "You didn't check out on 14 Dec 2026")
                self.assertContains(page, "Submit forgot checkout")

    def test_4_all_attendance_management_commands_preserve_null_checkout(self):
        """Running every management command in apps/attendance/management/commands keeps Monday check_out_time NULL."""
        mon_in = self._mon_0900()
        tue_0830 = datetime(2026, 12, 15, 8, 30, 0, tzinfo=BD_TZ)

        with patch("django.utils.timezone.now", return_value=mon_in), patch(
            "apps.attendance.transaction_service.notify_admins"
        ):
            ci = AttendanceTransactionService.check_in(
                self.user,
                {"latitude": 23.8103, "longitude": 90.4125, "accuracy": 20},
                validate_photo=False,
            )

        with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tf:
            export_path = tf.name

        try:
            with patch("django.utils.timezone.now", return_value=tue_0830), patch(
                "apps.attendance.transaction_service.notify_admins"
            ), patch("apps.attendance.reminder_service.send_web_push", return_value=False):
                call_command("close_past_attendance")
                call_command("mark_daily_absences", date="2026-12-14", dry_run=True)
                call_command("reconcile_coverage", date="2026-12-14", dry_run=True)
                call_command("generate_ot_candidates", date="2026-12-14", dry_run=True)
                call_command("recalc_holiday_status", "--from=2026-12-14", "--dry-run")
                call_command("run_retention", "--dry-run")
                call_command("send_missing_checkout_reminders")
                call_command("export_recent_attendance", weeks=0, output=export_path)
                call_command("merge_recent_attendance", file=export_path)
        finally:
            if os.path.exists(export_path):
                os.unlink(export_path)

        att = Attendance.objects.get(pk=ci["session_id"])
        self.assertIsNone(att.check_out_time)
        self.assertIsNone(att.total_hours)

    def test_5_forgot_checkout_approval_lifecycle_and_null_preservation(self):
        """Submit -> NULL; Manager approves -> NULL; HR approves -> check_out_time & total_hours updated."""
        mon_in = self._mon_0900()
        tue_0830 = datetime(2026, 12, 15, 8, 30, 0, tzinfo=BD_TZ)

        with patch("django.utils.timezone.now", return_value=mon_in), patch(
            "apps.attendance.transaction_service.notify_admins"
        ):
            ci = AttendanceTransactionService.check_in(
                self.user,
                {"latitude": 23.8103, "longitude": 90.4125, "accuracy": 20},
                validate_photo=False,
            )
        att_id = ci["session_id"]

        with patch("django.utils.timezone.now", return_value=tue_0830):
            AttendanceLifecycleService.submit_forgot_checkout(
                self.user,
                {
                    "attendance_id": str(att_id),
                    "check_out_time": "2026-12-14T18:00",
                    "reason": "Missed tap",
                },
            )
            req = ForgotCheckoutRequest.objects.get(attendance_id=att_id)
            self.assertEqual(req.status, "pending_manager")
            self.assertIsNone(Attendance.objects.get(pk=att_id).check_out_time)

            AttendanceLifecycleService.process_forgot_checkout(self.mgr_user, req.pk, "approve")
            req.refresh_from_db()
            self.assertEqual(req.status, "pending_hr")
            self.assertIsNone(Attendance.objects.get(pk=att_id).check_out_time)

            AttendanceLifecycleService.process_forgot_checkout(self.hr_user, req.pk, "approve")
            req.refresh_from_db()
            att = Attendance.objects.get(pk=att_id)
            self.assertEqual(req.status, "approved")
            self.assertEqual(att.check_out_time, datetime(2026, 12, 14, 18, 0, 0, tzinfo=BD_TZ))
            self.assertEqual(float(att.total_hours), 9.0)

    def test_6_rejected_request_keeps_null_shows_reason_and_allows_resubmit(self):
        """Request rejected -> check_out_time NULL, UI shows 'Request rejected: <reason>' + button, new request allowed."""
        mon_in = self._mon_0900()
        tue_0830 = datetime(2026, 12, 15, 8, 30, 0, tzinfo=BD_TZ)

        with patch("django.utils.timezone.now", return_value=mon_in), patch(
            "apps.attendance.transaction_service.notify_admins"
        ):
            ci = AttendanceTransactionService.check_in(
                self.user,
                {"latitude": 23.8103, "longitude": 90.4125, "accuracy": 20},
                validate_photo=False,
            )
        att_id = ci["session_id"]

        with patch("django.utils.timezone.now", return_value=tue_0830):
            AttendanceLifecycleService.submit_forgot_checkout(
                self.user,
                {
                    "attendance_id": str(att_id),
                    "check_out_time": "2026-12-14T19:00",
                    "reason": "Left late",
                },
            )
            req = ForgotCheckoutRequest.objects.get(attendance_id=att_id)
            AttendanceLifecycleService.process_forgot_checkout(
                self.mgr_user,
                req.pk,
                "reject",
                rejection_reason="Time does not match gate log",
            )
            req.refresh_from_db()
            self.assertEqual(req.status, "rejected")
            self.assertIsNone(Attendance.objects.get(pk=att_id).check_out_time)

            self.client.force_login(self.user)
            for url_name in ("staff:home", "staff:check_in"):
                page = self.client.get(reverse(url_name))
                self.assertContains(page, "Request rejected: Time does not match gate log")
                self.assertContains(page, "Submit forgot checkout")

            res2 = AttendanceLifecycleService.submit_forgot_checkout(
                self.user,
                {
                    "attendance_id": str(att_id),
                    "check_out_time": "2026-12-14T18:00",
                    "reason": "Corrected time",
                },
            )
            self.assertTrue(res2["success"])
            self.assertEqual(ForgotCheckoutRequest.objects.filter(attendance_id=att_id).count(), 2)

    def test_7_offline_checkout_before_deadline_synced_later_succeeds_and_after_fails(self):
        """Offline checkout with client_event_time Mon 23:50 synced Tue 10:00 succeeds; Tue 00:10 fails 400."""
        mon_in = self._mon_0900()
        mon_2350 = datetime(2026, 12, 14, 23, 50, 0, tzinfo=BD_TZ)
        tue_0010 = datetime(2026, 12, 15, 0, 10, 0, tzinfo=BD_TZ)
        tue_1000 = datetime(2026, 12, 15, 10, 0, 0, tzinfo=BD_TZ)

        with patch("django.utils.timezone.now", return_value=mon_in), patch(
            "apps.attendance.transaction_service.notify_admins"
        ):
            ci = AttendanceTransactionService.check_in(
                self.user,
                {"latitude": 23.8103, "longitude": 90.4125, "accuracy": 20},
                validate_photo=False,
            )
        att_id = ci["session_id"]

        self.client.force_login(self.user)
        with patch("django.utils.timezone.now", return_value=tue_1000), patch(
            "apps.attendance.transaction_service.notify_admins"
        ):
            # Past-deadline offline checkout (client_event_time = Tue 00:10) -> rejected, NULL preserved
            bad_co_uuid = str(uuid.uuid4())
            bad_resp = self.client.post(
                reverse("attendance:bulk_sync"),
                data=json.dumps({
                    "items": [{
                        "uuid": bad_co_uuid,
                        "action": "check_out",
                        "payload": {
                            "session_id": att_id,
                            "latitude": 23.8103,
                            "longitude": 90.4125,
                            "accuracy": 20,
                            "client_event_time": tue_0010.isoformat(),
                        },
                    }]
                }),
                content_type="application/json",
            )
            self.assertEqual(bad_resp.status_code, 200)
            bad_item = bad_resp.json()["results"][0]
            self.assertEqual(bad_item["status"], "failed")
            self.assertEqual(bad_item["code"], "UNRESOLVED_PREVIOUS_SESSION")
            self.assertIsNone(Attendance.objects.get(pk=att_id).check_out_time)

            # Before-deadline offline checkout (client_event_time = Mon 23:50) -> succeeds at Tue 10:00
            ok_co_uuid = str(uuid.uuid4())
            ok_resp = self.client.post(
                reverse("attendance:bulk_sync"),
                data=json.dumps({
                    "items": [{
                        "uuid": ok_co_uuid,
                        "action": "check_out",
                        "payload": {
                            "session_id": att_id,
                            "latitude": 23.8103,
                            "longitude": 90.4125,
                            "accuracy": 20,
                            "client_event_time": mon_2350.isoformat(),
                        },
                    }]
                }),
                content_type="application/json",
            )
            self.assertEqual(ok_resp.status_code, 200)
            self.assertEqual(ok_resp.json()["synced"], 1)
            att = Attendance.objects.get(pk=att_id)
            self.assertEqual(att.check_out_time, mon_2350)

    def test_8_night_shift_2200_0600_checkout_0200_allowed(self):
        """Night shift 22:00-06:00, checkout 02:00 next day -> allowed (unchanged)."""
        night_in = datetime(2026, 12, 14, 22, 0, 0, tzinfo=BD_TZ)
        next_0200 = datetime(2026, 12, 15, 2, 0, 0, tzinfo=BD_TZ)

        with patch("django.utils.timezone.now", return_value=night_in), patch(
            "apps.attendance.transaction_service.notify_admins"
        ):
            AttendanceTransactionService.check_in(
                self.night_user,
                {"latitude": 23.8103, "longitude": 90.4125, "accuracy": 20},
                validate_photo=False,
            )

        with patch("django.utils.timezone.now", return_value=next_0200), patch(
            "apps.attendance.transaction_service.notify_admins"
        ):
            co = AttendanceTransactionService.check_out(
                self.night_user,
                {"latitude": 23.8103, "longitude": 90.4125, "accuracy": 20},
                validate_photo=False,
            )
            self.assertTrue(co["success"])
            self.assertEqual(co["total_hours"], 4.0)

    def test_9_monthly_report_monday_missed_shows_missing_checkout_zero_hours_zero_ot_and_unresolved_fallback(self):
        """Monthly report for Monday shows 'Missing Checkout', 0 hours, 0 OT; unresolved schedule closes at 23:59:59."""
        mon_in = self._mon_0900()
        tue_0830 = datetime(2026, 12, 15, 8, 30, 0, tzinfo=BD_TZ)

        with patch("django.utils.timezone.now", return_value=mon_in), patch(
            "apps.attendance.transaction_service.notify_admins"
        ):
            AttendanceTransactionService.check_in(
                self.user,
                {"latitude": 23.8103, "longitude": 90.4125, "accuracy": 20},
                validate_photo=False,
            )

        with patch("django.utils.timezone.now", return_value=tue_0830), patch(
            "django.utils.timezone.localtime", return_value=tue_0830
        ):
            monthly = get_monthly_report_data(
                year=2026,
                month=12,
                employee_queryset=EmployeeProfile.objects.filter(pk=self.emp.pk),
            )
            self.assertEqual(len(monthly["rows"]), 1)
            emp_row = monthly["rows"][0]
            self.assertEqual(emp_row["total_hours"], 0.0)
            self.assertEqual(emp_row["total_ot_minutes"], 0)
            mon_calc = emp_row["day_calcs"][date(2026, 12, 14)]
            self.assertTrue(mon_calc["is_missing_checkout"])
            self.assertEqual(mon_calc["total_hours"], 0.0)
            self.assertEqual(mon_calc["overtime_minutes"], 0)
            self.assertIn("Missing Checkout", mon_calc["status_display"])
            self.assertEqual(mon_calc["checkout_provenance_display"], "Missing Checkout")

        # Unresolved schedule fallback: same local date AND strictly before 23:59:59
        noshift_att = Attendance.objects.create(
            employee=self.noshift_emp,
            date=date(2026, 12, 14),
            check_in_time=datetime(2026, 12, 14, 10, 0, 0, tzinfo=BD_TZ),
            attendance_type="check_in",
            type="office",
            status="on_time",
        )
        self.assertTrue(
            is_session_open_for_event(
                noshift_att,
                datetime(2026, 12, 14, 23, 59, 58, tzinfo=BD_TZ),
                employee=self.noshift_emp,
            )
        )
        self.assertFalse(
            is_session_open_for_event(
                noshift_att,
                datetime(2026, 12, 14, 23, 59, 59, tzinfo=BD_TZ),
                employee=self.noshift_emp,
            )
        )
