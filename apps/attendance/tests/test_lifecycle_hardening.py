import decimal
from datetime import date, datetime, time, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.attendance.lifecycle_service import (
    AttendanceLifecycleError,
    AttendanceLifecycleService,
)
from apps.attendance.models import (
    Attendance,
    AttendanceCorrectionRequest,
    AttendanceLocation,
    AttendancePolicy,
    ForgotCheckoutRequest,
)
from apps.attendance.tests.rights import allow_attendance_approval
from apps.branches.models import Branch, OfficeSchedule
from apps.employees.models import Employee, EmployeeProfile, EmployeeStatus

User = get_user_model()
BD_TZ = ZoneInfo("Asia/Dhaka")
FROZEN_NOW = datetime(2026, 12, 19, 12, 0, 0, tzinfo=BD_TZ)


class LifecycleHardeningTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch = Branch.objects.create(
            name="Lifecycle HQ",
            latitude=decimal.Decimal("23.810300"),
            longitude=decimal.Decimal("90.412500"),
            radius_meters=200,
        )
        OfficeSchedule.objects.update_or_create(
            branch=cls.branch,
            defaults={
                "office_start_time": time(9, 0),
                "office_end_time": time(18, 0),
                "late_after_minutes": 15,
                "early_checkout_before_minutes": 30,
                "working_days": ["saturday", "sunday", "monday", "tuesday", "wednesday", "thursday"],
            },
        )
        AttendancePolicy.objects.create(
            branch=cls.branch,
            gps_required="required",
            max_gps_accuracy_meters=100,
            photo_required=False,
        )

        # HR user who ALSO has an EmployeeProfile (to test non-superuser self-approval block)
        cls.hr_user = User.objects.create_user(
            email="hr_emp@example.com", password="pass", role="hr"
        )
        allow_attendance_approval(cls.hr_user)
        cls.hr_master = Employee.objects.create(
            user=cls.hr_user,
            employee_number="EMP-HR-01",
            first_name="HR",
            last_name="Self",
            phone="01740000001",
            branch=cls.branch,
            joined_date=date(2026, 10, 1),
            status=EmployeeStatus.ACTIVE,
        )
        cls.hr_emp = EmployeeProfile.objects.create(
            user=cls.hr_user,
            master_employee=cls.hr_master,
            employee_id="EMP-HR-01",
            full_name="HR Self",
            phone="01740000001",
            branch=cls.branch,
            is_active=True,
            joined_date=date(2026, 10, 1),
        )

        cls.staff_user = User.objects.create_user(
            email="staff_lc@example.com", password="pass", role="staff"
        )
        cls.staff_master = Employee.objects.create(
            user=cls.staff_user,
            employee_number="EMP-LC-01",
            first_name="LC",
            last_name="Staff",
            phone="01740000002",
            branch=cls.branch,
            joined_date=date(2026, 10, 1),
            status=EmployeeStatus.ACTIVE,
        )
        cls.staff_emp = EmployeeProfile.objects.create(
            user=cls.staff_user,
            master_employee=cls.staff_master,
            employee_id="EMP-LC-01",
            full_name="LC Staff",
            phone="01740000002",
            branch=cls.branch,
            is_active=True,
            overtime_enabled=True,
            joined_date=date(2026, 10, 1),
        )

        cls.super_hr = User.objects.create_superuser(
            email="super_lc@example.com", password="pass", role="admin"
        )

    def test_1_forgot_checkout_rejects_already_checked_out_and_stores_null_lat_lng(self):
        """Forgot-checkout rejects if already checked out; otherwise stores NULL lat/lng and maps/timeline skip nulls."""
        with patch("django.utils.timezone.now", return_value=FROZEN_NOW):
            d = date(2026, 12, 17)
            att = Attendance.objects.create(
                employee=self.staff_emp,
                date=d,
                attendance_type="check_in",
                type="office",
                check_in_time=datetime(2026, 12, 17, 9, 0, tzinfo=BD_TZ),
                status="on_time",
            )
            req = ForgotCheckoutRequest.objects.create(
                attendance=att,
                reason="Missed checkout",
                status="pending_hr",
                check_out_time=datetime(2026, 12, 17, 18, 0, tzinfo=BD_TZ),
            )

            # If session was already checked out before approval -> reject "Session already checked out."
            att.check_out_time = datetime(2026, 12, 17, 17, 30, tzinfo=BD_TZ)
            att.save(update_fields=["check_out_time"])
            with self.assertRaises(AttendanceLifecycleError) as cm:
                AttendanceLifecycleService.process_forgot_checkout(self.hr_user, req.pk, "approve")
            self.assertEqual(cm.exception.status_code, 400)
            self.assertIn("session already checked out", str(cm.exception).lower())
            req.refresh_from_db()
            self.assertEqual(req.status, "pending_hr")

            # Clear checkout and approve properly
            att.check_out_time = None
            att.save(update_fields=["check_out_time"])
            res = AttendanceLifecycleService.process_forgot_checkout(self.hr_user, req.pk, "approve")
            self.assertEqual(res["status"], "approved")

            loc = AttendanceLocation.objects.get(attendance=att, event="check_out")
            self.assertIsNone(loc.latitude)
            self.assertIsNone(loc.longitude)

            # Timeline & live_locations skip null coordinates without error
            self.client.force_login(self.staff_user)
            tl = self.client.get(reverse("attendance:employee_timeline") + f"?date={d.isoformat()}")
            self.assertEqual(tl.status_code, 200)
            self.assertNotContains(tl, "0.0,0.0")
            self.assertNotContains(tl, "None,None")

            self.client.force_login(self.super_hr)
            detail = self.client.get(reverse("admin_panel:attendance_detail", kwargs={"pk": att.pk}))
            self.assertEqual(detail.status_code, 200)
            self.assertContains(detail, "No coordinates")

    def test_2_live_locations_skips_null_coordinate_check_in_location(self):
        """live_locations endpoint skips AttendanceLocation rows with null latitude/longitude."""
        with patch("django.utils.timezone.now", return_value=FROZEN_NOW):
            att = Attendance.objects.create(
                employee=self.staff_emp,
                date=FROZEN_NOW.date(),
                attendance_type="check_in",
                type="office",
                check_in_time=FROZEN_NOW - timedelta(hours=2),
                status="on_time",
            )
            AttendanceLocation.objects.create(
                attendance=att,
                event="check_in",
                latitude=None,
                longitude=None,
                address="No coords",
                timestamp=FROZEN_NOW - timedelta(hours=2),
            )
            self.client.force_login(self.super_hr)
            resp = self.client.get(reverse("attendance:live_locations"))
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(resp.json()["employees"], [])

    def test_3_correction_validates_bounds_overlap_updates_date_and_recalculates(self):
        """Correction approval checks <=24h, >check_in, overlap, updates date on day move, and recalculates."""
        with patch("django.utils.timezone.now", return_value=FROZEN_NOW):
            d_orig = date(2026, 12, 16)
            d_moved = date(2026, 12, 15)
            other_same_day = Attendance.objects.create(
                employee=self.staff_emp,
                date=d_moved,
                attendance_type="check_in",
                type="office",
                check_in_time=datetime(2026, 12, 15, 14, 0, tzinfo=BD_TZ),
                check_out_time=datetime(2026, 12, 15, 18, 0, tzinfo=BD_TZ),
                total_hours=decimal.Decimal("4.00"),
                status="on_time",
            )
            att = Attendance.objects.create(
                employee=self.staff_emp,
                date=d_orig,
                attendance_type="check_in",
                type="office",
                check_in_time=datetime(2026, 12, 16, 9, 0, tzinfo=BD_TZ),
                check_out_time=datetime(2026, 12, 16, 18, 0, tzinfo=BD_TZ),
                total_hours=decimal.Decimal("9.00"),
                status="on_time",
            )

            # Duration > 24h rejected on approval
            c_over = AttendanceCorrectionRequest.objects.create(
                attendance=att,
                reason="Too long",
                check_in_time=datetime(2026, 12, 16, 9, 0, tzinfo=BD_TZ),
                check_out_time=datetime(2026, 12, 17, 10, 0, tzinfo=BD_TZ),
            )
            with self.assertRaises(AttendanceLifecycleError) as cm_24:
                AttendanceLifecycleService.process_attendance_correction(self.hr_user, c_over.pk, "approve")
            self.assertEqual(cm_24.exception.status_code, 400)
            c_over.delete()

            # Overlapping correction rejected
            c_ov = AttendanceCorrectionRequest.objects.create(
                attendance=att,
                reason="Overlap",
                check_in_time=datetime(2026, 12, 15, 13, 0, tzinfo=BD_TZ),
                check_out_time=datetime(2026, 12, 15, 16, 0, tzinfo=BD_TZ),
            )
            with self.assertRaises(AttendanceLifecycleError) as cm_ov:
                AttendanceLifecycleService.process_attendance_correction(self.hr_user, c_ov.pk, "approve")
            self.assertEqual(cm_ov.exception.status_code, 400)
            self.assertIn(str(other_same_day.pk), str(cm_ov.exception))
            c_ov.delete()

            # Valid correction moving check_in to previous day (non-overlapping: 09:30 -> 13:00 on Dec 15)
            c_ok = AttendanceCorrectionRequest.objects.create(
                attendance=att,
                reason="Actually Dec 15 morning",
                check_in_time=datetime(2026, 12, 15, 9, 30, tzinfo=BD_TZ),
                check_out_time=datetime(2026, 12, 15, 13, 0, tzinfo=BD_TZ),
            )
            res = AttendanceLifecycleService.process_attendance_correction(self.hr_user, c_ok.pk, "approve")
            self.assertEqual(res["status"], "approved")
            att.refresh_from_db()
            self.assertEqual(att.date, d_moved)
            self.assertEqual(att.total_hours, decimal.Decimal("3.50"))
            self.assertTrue(att.is_early_checkout)
            self.assertEqual(att.status, "late")

    def test_4_self_approval_blocked_for_non_superuser_and_allowed_for_superuser(self):
        """Non-superuser HR cannot approve own forgot-checkout or correction (403); superuser can."""
        with patch("django.utils.timezone.now", return_value=FROZEN_NOW):
            d = date(2026, 12, 14)
            hr_att = Attendance.objects.create(
                employee=self.hr_emp,
                date=d,
                attendance_type="check_in",
                type="office",
                check_in_time=datetime(2026, 12, 14, 9, 0, tzinfo=BD_TZ),
                status="on_time",
            )
            f_req = ForgotCheckoutRequest.objects.create(
                attendance=hr_att,
                reason="Own forgot",
                status="pending_hr",
                check_out_time=datetime(2026, 12, 14, 18, 0, tzinfo=BD_TZ),
            )
            with self.assertRaises(AttendanceLifecycleError) as cm_f:
                AttendanceLifecycleService.process_forgot_checkout(self.hr_user, f_req.pk, "approve")
            self.assertEqual(cm_f.exception.status_code, 403)

            c_req = AttendanceCorrectionRequest.objects.create(
                attendance=hr_att,
                reason="Own corr",
                check_in_time=datetime(2026, 12, 14, 9, 10, tzinfo=BD_TZ),
                check_out_time=datetime(2026, 12, 14, 18, 0, tzinfo=BD_TZ),
            )
            with self.assertRaises(AttendanceLifecycleError) as cm_c:
                AttendanceLifecycleService.process_attendance_correction(self.hr_user, c_req.pk, "approve")
            self.assertEqual(cm_c.exception.status_code, 403)

            # Superuser (even if linked to employee) is allowed
            self.hr_emp.user = self.super_hr
            self.hr_emp.save(update_fields=["user"])
            res = AttendanceLifecycleService.process_forgot_checkout(self.super_hr, f_req.pk, "approve")
            self.assertEqual(res["status"], "approved")

    def test_5_future_and_before_checkin_times_rejected(self):
        """Forgot-checkout and correction reject future times and check_out <= check_in on submit and approve."""
        with patch("django.utils.timezone.now", return_value=FROZEN_NOW):
            d = date(2026, 12, 13)
            att = Attendance.objects.create(
                employee=self.staff_emp,
                date=d,
                attendance_type="check_in",
                type="office",
                check_in_time=datetime(2026, 12, 13, 9, 0, tzinfo=BD_TZ),
                status="on_time",
            )

            # Submit forgot-checkout in future or before check-in
            with self.assertRaises(AttendanceLifecycleError):
                AttendanceLifecycleService.submit_forgot_checkout(
                    self.staff_user,
                    {
                        "attendance_id": att.id,
                        "reason": "Future",
                        "check_out_time": (FROZEN_NOW + timedelta(hours=1)).isoformat(),
                    },
                )
            with self.assertRaises(AttendanceLifecycleError):
                AttendanceLifecycleService.submit_forgot_checkout(
                    self.staff_user,
                    {
                        "attendance_id": att.id,
                        "reason": "Before",
                        "check_out_time": datetime(2026, 12, 13, 8, 30, tzinfo=BD_TZ).isoformat(),
                    },
                )

            # Submit correction in future or with check_out <= existing check_in
            with self.assertRaises(AttendanceLifecycleError):
                AttendanceLifecycleService.submit_attendance_correction(
                    self.staff_user,
                    {
                        "attendance_id": att.id,
                        "reason": "Future in",
                        "check_in_time": (FROZEN_NOW + timedelta(hours=1)).isoformat(),
                    },
                    {},
                )
            with self.assertRaises(AttendanceLifecycleError):
                AttendanceLifecycleService.submit_attendance_correction(
                    self.staff_user,
                    {
                        "attendance_id": att.id,
                        "reason": "Before existing check_in",
                        "check_out_time": datetime(2026, 12, 13, 8, 0, tzinfo=BD_TZ).isoformat(),
                    },
                    {},
                )

            # Even if a request row existed in DB with future time, approval rejects it
            bad_f = ForgotCheckoutRequest.objects.create(
                attendance=att,
                reason="Stale future",
                status="pending_hr",
                check_out_time=FROZEN_NOW + timedelta(hours=2),
            )
            with self.assertRaises(AttendanceLifecycleError):
                AttendanceLifecycleService.process_forgot_checkout(self.hr_user, bad_f.pk, "approve")

            bad_c = AttendanceCorrectionRequest.objects.create(
                attendance=att,
                reason="Future out",
                check_out_time=FROZEN_NOW + timedelta(hours=2),
            )
            with self.assertRaises(AttendanceLifecycleError):
                AttendanceLifecycleService.process_attendance_correction(self.hr_user, bad_c.pk, "approve")
