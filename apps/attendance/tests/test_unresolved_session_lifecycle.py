import decimal
import importlib
import io
from contextlib import redirect_stdout
from datetime import date, datetime, time, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.apps import apps as django_apps
from django.contrib.auth import get_user_model
from django.db import IntegrityError, connection, transaction
from django.test import TestCase, TransactionTestCase
from django.urls import reverse

from apps.attendance.models import Attendance, AttendancePolicy, ForgotCheckoutRequest
from apps.attendance.schedule_utils import get_current_active_session_info
from apps.attendance.transaction_service import (
    AttendanceTransactionError,
    AttendanceTransactionService,
)
from apps.branches.models import Branch, OfficeSchedule
from apps.employees.models import Employee, EmployeeProfile

User = get_user_model()
BD_TZ = ZoneInfo("Asia/Dhaka")


class UnresolvedSessionAndNightShiftTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch = Branch.objects.create(
            name="Dhaka HQ",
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
            shift_lifecycle_enforced=False,
        )

        cls.user = User.objects.create_user(
            email="day_staff@example.com",
            password="password123",
            role="staff",
        )
        cls.master = Employee.objects.create(
            user=cls.user,
            employee_number="EMP-DAY-01",
            first_name="Day",
            last_name="Staff",
            joined_date=date(2026, 10, 1),
        )
        cls.emp = EmployeeProfile.objects.create(
            user=cls.user,
            master_employee=cls.master,
            employee_id="EMP-DAY-01",
            full_name="Day Staff",
            phone="01710000001",
            branch=cls.branch,
            is_active=True,
            joined_date=date(2026, 10, 1),
        )

        cls.night_user = User.objects.create_user(
            email="night_staff@example.com",
            password="password123",
            role="staff",
        )
        cls.night_master = Employee.objects.create(
            user=cls.night_user,
            employee_number="EMP-NGT-01",
            first_name="Night",
            last_name="Staff",
            shift="Night Shift (22:00 - 06:00)",
            joined_date=date(2026, 10, 1),
        )
        cls.night_emp = EmployeeProfile.objects.create(
            user=cls.night_user,
            master_employee=cls.night_master,
            employee_id="EMP-NGT-01",
            full_name="Night Staff",
            phone="01710000002",
            branch=cls.branch,
            is_active=True,
            joined_date=date(2026, 10, 1),
        )

        cls.noshift_branch = Branch.objects.create(
            name="No Schedule Branch",
            latitude=decimal.Decimal("23.810300"),
            longitude=decimal.Decimal("90.412500"),
            radius_meters=200,
        )
        AttendancePolicy.objects.create(
            branch=cls.noshift_branch,
            gps_required="required",
            max_gps_accuracy_meters=100,
            photo_required=False,
            shift_lifecycle_enforced=False,
        )
        cls.noshift_user = User.objects.create_user(
            email="noshift@example.com",
            password="password123",
            role="staff",
        )
        cls.noshift_emp = EmployeeProfile.objects.create(
            user=cls.noshift_user,
            employee_id="EMP-NOSHF-01",
            full_name="No Shift",
            phone="01710000003",
            branch=cls.noshift_branch,
            is_active=True,
            joined_date=date(2026, 10, 1),
        )

    def test_forgot_checkout_yesterday_then_check_in_today_and_ui_surfaces(self):
        """Yesterday's open session blocks today's check-in (409) & checkout (400) and renders alert + forgot sheet."""
        yesterday_in = datetime(2026, 12, 18, 9, 5, 0, tzinfo=BD_TZ)
        today_now = datetime(2026, 12, 19, 9, 15, 0, tzinfo=BD_TZ)

        with patch("django.utils.timezone.now", return_value=yesterday_in), patch(
            "apps.attendance.transaction_service.notify_admins"
        ):
            ci_res = AttendanceTransactionService.check_in(
                self.user,
                {"latitude": 23.8103, "longitude": 90.4125, "accuracy": 20},
                validate_photo=False,
            )
            self.assertTrue(ci_res["success"])
            y_id = ci_res["session_id"]

        self.client.force_login(self.user)
        with patch("django.utils.timezone.now", return_value=today_now):
            # 1. check_in today returns 409 UNRESOLVED_PREVIOUS_SESSION
            resp_ci = self.client.post(
                reverse("attendance:check_in"),
                data={"latitude": "23.8103", "longitude": "90.4125", "accuracy": "20"},
            )
            self.assertEqual(resp_ci.status_code, 409)
            ci_payload = resp_ci.json()
            self.assertEqual(ci_payload["code"], "UNRESOLVED_PREVIOUS_SESSION")
            self.assertEqual(ci_payload["unresolved_session_id"], y_id)

            # 2. check_out today returns 400 UNRESOLVED_PREVIOUS_SESSION and does not close yesterday's session
            resp_co = self.client.post(
                reverse("attendance:check_out"),
                data={"latitude": "23.8103", "longitude": "90.4125", "accuracy": "20"},
            )
            self.assertEqual(resp_co.status_code, 400)
            co_payload = resp_co.json()
            self.assertEqual(co_payload["code"], "UNRESOLVED_PREVIOUS_SESSION")
            self.assertEqual(co_payload["unresolved_session_id"], y_id)
            self.assertIn("forgot-checkout", co_payload["error"].lower())
            self.assertIsNone(Attendance.objects.get(pk=y_id).check_out_time)

            # 3. UI surfaces show Cotton alert card + "Submit forgot checkout" button + sheet
            for url_name in ("staff:check_in", "staff:home", "staff:attendance_card"):
                page = self.client.get(reverse(url_name))
                self.assertEqual(page.status_code, 200, msg=url_name)
                self.assertContains(page, "You didn't check out on 18 Dec 2026")
                self.assertContains(page, "Submit forgot checkout")
                self.assertContains(page, f"openForgotCheckoutModal('{y_id}')")
                self.assertContains(page, 'id="forgot-checkout-bottomsheet"')

            # 4. Submitting forgot-checkout saves ForgotCheckoutRequest
            forgot_resp = self.client.post(
                reverse("attendance:submit_forgot_checkout"),
                data={
                    "attendance_id": str(y_id),
                    "check_out_time": "2026-12-18T18:00",
                    "reason": "Forgot to punch out",
                },
            )
            self.assertEqual(forgot_resp.status_code, 200)
            self.assertTrue(forgot_resp.json()["success"])
            self.assertEqual(ForgotCheckoutRequest.objects.filter(attendance_id=y_id).count(), 1)

    def test_night_shift_2200_to_0600_checkout_at_0200_without_lifecycle_flag(self):
        """Night shift 22:00-06:00 keeps active session after midnight and allows checkout at 02:00 on all branches."""
        ci_time = datetime(2026, 12, 18, 22, 5, 0, tzinfo=BD_TZ)
        at_0200 = datetime(2026, 12, 19, 2, 0, 0, tzinfo=BD_TZ)

        with patch("django.utils.timezone.now", return_value=ci_time), patch(
            "apps.attendance.transaction_service.notify_admins"
        ):
            ci = AttendanceTransactionService.check_in(
                self.night_user,
                {"latitude": 23.8103, "longitude": 90.4125, "accuracy": 20},
                validate_photo=False,
            )
            self.assertTrue(ci["success"])

        self.client.force_login(self.night_user)
        with patch("django.utils.timezone.now", return_value=at_0200), patch(
            "apps.attendance.transaction_service.notify_admins"
        ):
            info = get_current_active_session_info(self.night_emp, now=at_0200, policy=self.policy)
            self.assertIsNotNone(info["active_session"])
            self.assertEqual(info["active_session"].id, ci["session_id"])
            self.assertIsNone(info["unresolved_session"])

            # Home & check_in surfaces show Check Out
            home_resp = self.client.get(reverse("staff:home"))
            self.assertContains(home_resp, "Check Out")
            self.assertNotContains(home_resp, "You didn&#x27;t check out on")

            # Duplicate check_in at 02:00 returns 400 "You are already checked in"
            dup_resp = self.client.post(
                reverse("attendance:check_in"),
                data={"latitude": "23.8103", "longitude": "90.4125", "accuracy": "20"},
            )
            self.assertEqual(dup_resp.status_code, 400)
            self.assertIn("already checked in", dup_resp.json()["error"].lower())

            # Checkout at 02:00 succeeds
            co_resp = self.client.post(
                reverse("attendance:check_out"),
                data={"latitude": "23.8103", "longitude": "90.4125", "accuracy": "20"},
            )
            self.assertEqual(co_resp.status_code, 200)
            self.assertTrue(co_resp.json()["success"])
            att = Attendance.objects.get(pk=ci["session_id"])
            self.assertEqual(att.check_out_time, at_0200)

    def test_normal_day_checkin_duplicate_and_checkout(self):
        """Normal day shift 09:00-18:00 blocks same-day duplicate check-in (400) and allows checkout at 17:30."""
        ci_time = datetime(2026, 12, 19, 9, 5, 0, tzinfo=BD_TZ)
        co_time = datetime(2026, 12, 19, 17, 30, 0, tzinfo=BD_TZ)

        with patch("django.utils.timezone.now", return_value=ci_time), patch(
            "apps.attendance.transaction_service.notify_admins"
        ):
            ci = AttendanceTransactionService.check_in(
                self.user,
                {"latitude": 23.8103, "longitude": 90.4125, "accuracy": 20},
                validate_photo=False,
            )
            self.assertTrue(ci["success"])

            with self.assertRaises(AttendanceTransactionError) as cm:
                AttendanceTransactionService.check_in(
                    self.user,
                    {"latitude": 23.8103, "longitude": 90.4125, "accuracy": 20},
                    validate_photo=False,
                )
            self.assertEqual(cm.exception.status_code, 400)
            self.assertIn("already checked in", str(cm.exception).lower())

        with patch("django.utils.timezone.now", return_value=co_time), patch(
            "apps.attendance.transaction_service.notify_admins"
        ):
            co = AttendanceTransactionService.check_out(
                self.user,
                {"latitude": 23.8103, "longitude": 90.4125, "accuracy": 20},
                validate_photo=False,
            )
            self.assertTrue(co["success"])

    def test_no_shift_employee_same_date_vs_next_date(self):
        """No-shift employee is checked in on same date (400) and unresolved on next date (409)."""
        d1 = datetime(2026, 12, 18, 10, 0, 0, tzinfo=BD_TZ)
        d1_later = datetime(2026, 12, 18, 16, 0, 0, tzinfo=BD_TZ)
        d2 = datetime(2026, 12, 19, 10, 0, 0, tzinfo=BD_TZ)

        with patch("django.utils.timezone.now", return_value=d1), patch(
            "apps.attendance.transaction_service.notify_admins"
        ):
            ci = AttendanceTransactionService.check_in(
                self.noshift_user,
                {"latitude": 23.8103, "longitude": 90.4125, "accuracy": 20},
                validate_photo=False,
            )

        with patch("django.utils.timezone.now", return_value=d1_later):
            with self.assertRaises(AttendanceTransactionError) as cm_400:
                AttendanceTransactionService.check_in(
                    self.noshift_user,
                    {"latitude": 23.8103, "longitude": 90.4125, "accuracy": 20},
                    validate_photo=False,
                )
            self.assertEqual(cm_400.exception.status_code, 400)

        with patch("django.utils.timezone.now", return_value=d2):
            with self.assertRaises(AttendanceTransactionError) as cm_409:
                AttendanceTransactionService.check_in(
                    self.noshift_user,
                    {"latitude": 23.8103, "longitude": 90.4125, "accuracy": 20},
                    validate_photo=False,
                )
            self.assertEqual(cm_409.exception.status_code, 409)
            self.assertEqual(cm_409.exception.payload.get("unresolved_session_id"), ci["session_id"])

    def test_partial_unique_constraint_and_migration_duplicate_guard(self):
        """Partial UniqueConstraint rejects duplicate open check-in rows; migration logs & skips when duplicates exist."""
        d1 = datetime(2026, 12, 18, 9, 0, 0, tzinfo=BD_TZ)
        a1 = Attendance.objects.create(
            employee=self.emp,
            date=d1.date(),
            check_in_time=d1,
            attendance_type="check_in",
            type="office",
            status="on_time",
        )
        with self.assertRaises(IntegrityError), transaction.atomic():
            Attendance.objects.create(
                employee=self.emp,
                date=d1.date() + timedelta(days=1),
                check_in_time=d1 + timedelta(days=1),
                attendance_type="check_in",
                type="office",
                status="on_time",
            )
        a1.delete()


class MigrationDuplicateGuardTests(TransactionTestCase):
    def test_migration_logs_duplicates_prints_warning_and_skips_constraint(self):
        """Migration helper logs duplicate IDs, prints warning, preserves rows, and skips constraint."""
        branch = Branch.objects.create(
            name="Mig HQ",
            latitude=decimal.Decimal("23.810300"),
            longitude=decimal.Decimal("90.412500"),
            radius_meters=200,
        )
        user = User.objects.create_user(email="mig_staff@example.com", password="password123", role="staff")
        emp = EmployeeProfile.objects.create(
            user=user,
            employee_id="EMP-MIG-01",
            full_name="Mig Staff",
            phone="01710000099",
            branch=branch,
            is_active=True,
            joined_date=date(2026, 10, 1),
        )
        d1 = datetime(2026, 12, 18, 9, 0, 0, tzinfo=BD_TZ)
        a1 = Attendance.objects.create(
            employee=emp,
            date=d1.date(),
            check_in_time=d1,
            attendance_type="check_in",
            type="office",
            status="on_time",
        )
        mig = importlib.import_module("apps.attendance.migrations.0024_unique_open_checkin_per_employee")
        with connection.schema_editor() as editor:
            mig.remove_constraint_if_exists(django_apps, editor)
        try:
            a2 = Attendance.objects.create(
                employee=emp,
                date=d1.date() + timedelta(days=1),
                check_in_time=d1 + timedelta(days=1),
                attendance_type="check_in",
                type="office",
                status="on_time",
            )
            buf = io.StringIO()
            with self.assertLogs(mig.logger, level="WARNING") as logs, redirect_stdout(buf):
                with connection.schema_editor() as editor:
                    mig.apply_constraint_if_no_duplicates(django_apps, editor)
            self.assertIn(str(a1.id), logs.output[0])
            self.assertIn(str(a2.id), logs.output[0])
            self.assertIn("WARNING:", buf.getvalue())
            self.assertTrue(Attendance.objects.filter(pk=a1.id).exists())
            self.assertTrue(Attendance.objects.filter(pk=a2.id).exists())
            a2.delete()
            with connection.schema_editor() as editor:
                mig.apply_constraint_if_no_duplicates(django_apps, editor)
        finally:
            a1.delete()
