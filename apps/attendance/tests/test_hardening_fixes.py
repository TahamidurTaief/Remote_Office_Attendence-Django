import decimal
import json
from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.attendance.lifecycle_service import (
    AttendanceLifecycleError,
    AttendanceLifecycleService,
)
from apps.attendance.models import Attendance, AttendanceLocation, AttendancePolicy, ForgotCheckoutRequest
from apps.attendance.tests.rights import allow_attendance_approval
from apps.attendance.transaction_service import (
    AttendanceTransactionError,
    AttendanceTransactionService,
)
from apps.branches.models import Branch, OfficeSchedule
from apps.employees.models import Employee, EmployeeProfile
from apps.projects.models import Project, ProjectType

User = get_user_model()
BD_TZ = ZoneInfo("Asia/Dhaka")
FROZEN_NOW = datetime(2026, 11, 25, 14, 0, 0, tzinfo=BD_TZ)


class AttendanceHardeningTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch1 = Branch.objects.create(
            name="HQ Branch",
            latitude=decimal.Decimal("23.810300"),
            longitude=decimal.Decimal("90.412500"),
            radius_meters=200,
        )
        cls.branch2 = Branch.objects.create(
            name="Other Branch",
            latitude=decimal.Decimal("22.356900"),
            longitude=decimal.Decimal("91.783200"),
            radius_meters=200,
        )
        OfficeSchedule.objects.update_or_create(
            branch=cls.branch1,
            defaults={
                "office_start_time": datetime.strptime("09:00", "%H:%M").time(),
                "office_end_time": datetime.strptime("18:00", "%H:%M").time(),
                "late_after_minutes": 15,
            },
        )
        AttendancePolicy.objects.create(
            branch=cls.branch1,
            gps_required="required",
            max_gps_accuracy_meters=100,
            geofencing_policy="warning",
            allow_outside_geofence=True,
            photo_required=False,
            shift_lifecycle_enforced=True,
        )
        cls.user = User.objects.create_user(
            email="hardening_staff@example.com",
            password="password123",
            role="staff",
        )
        cls.master = Employee.objects.create(
            user=cls.user,
            employee_number="EMP-HRD-01",
            first_name="Hardening",
            last_name="Staff",
            joined_date=FROZEN_NOW.date() - timedelta(days=30),
        )
        cls.emp = EmployeeProfile.objects.create(
            user=cls.user,
            master_employee=cls.master,
            employee_id="EMP-HRD-01",
            full_name="Hardening Staff",
            phone="01711111111",
            branch=cls.branch1,
            is_active=True,
            joined_date=FROZEN_NOW.date() - timedelta(days=30),
        )
        cls.hr_user = User.objects.create_user(
            email="hardening_hr@example.com",
            password="password123",
            role="hr",
        )
        allow_attendance_approval(cls.hr_user)
        cls.ptype = ProjectType.objects.create(name="HVAC")
        cls.project_b1 = Project.objects.create(
            name="Branch 1 Project",
            client_name="Client A",
            location="Dhaka",
            project_type=cls.ptype,
            branch=cls.branch1,
            start_date=FROZEN_NOW.date(),
        )
        cls.project_b2 = Project.objects.create(
            name="Branch 2 Project",
            client_name="Client B",
            location="Chittagong",
            project_type=cls.ptype,
            branch=cls.branch2,
            start_date=FROZEN_NOW.date(),
        )

    def test_invalid_sync_uuid_returns_400(self):
        self.client.force_login(self.user)
        for url_name in ("attendance:check_in", "attendance:check_out", "attendance:location_sync"):
            resp = self.client.post(
                reverse(url_name),
                data=json.dumps({
                    "sync_uuid": "not-a-valid-uuid",
                    "latitude": 23.8103,
                    "longitude": 90.4125,
                    "accuracy": 20,
                }),
                content_type="application/json",
            )
            self.assertEqual(resp.status_code, 400, f"{url_name} returned {resp.status_code}")

    def test_project_authorization_enforced_on_checkin(self):
        with patch("django.utils.timezone.now", return_value=FROZEN_NOW), patch(
            "apps.attendance.transaction_service.notify_admins"
        ):
            with self.assertRaises(AttendanceTransactionError) as ctx:
                AttendanceTransactionService.check_in(
                    self.user,
                    {
                        "latitude": 23.8103,
                        "longitude": 90.4125,
                        "accuracy": 20,
                        "project_id": self.project_b2.id,
                    },
                    validate_photo=False,
                )
            self.assertEqual(ctx.exception.status_code, 403)

            res = AttendanceTransactionService.check_in(
                self.user,
                {
                    "latitude": 23.8103,
                    "longitude": 90.4125,
                    "accuracy": 20,
                    "project_id": self.project_b1.id,
                },
                validate_photo=False,
            )
            self.assertTrue(res["success"])

    def test_location_sync_overnight_and_validation(self):
        yesterday = FROZEN_NOW - timedelta(hours=16)
        Attendance.objects.create(
            employee=self.emp,
            date=yesterday.date(),
            check_in_time=yesterday,
            attendance_type="check_in",
            type="office",
            checkout_deadline_at=FROZEN_NOW + timedelta(hours=4),
        )
        self.client.force_login(self.user)

        # Invalid client_event_time rejected with 400
        bad_resp = self.client.post(
            reverse("attendance:location_sync"),
            data=json.dumps({
                "latitude": 23.8103,
                "longitude": 90.4125,
                "accuracy": 20,
                "client_event_time": "invalid-date",
            }),
            content_type="application/json",
        )
        self.assertEqual(bad_resp.status_code, 400)

        # Overnight active session still syncs location after midnight
        with patch("django.utils.timezone.now", return_value=FROZEN_NOW):
            ok_resp = self.client.post(
                reverse("attendance:location_sync"),
                data=json.dumps({
                    "latitude": 23.8103,
                    "longitude": 90.4125,
                    "accuracy": 20,
                }),
                content_type="application/json",
            )
            self.assertEqual(ok_resp.status_code, 200)
            self.assertTrue(ok_resp.json()["success"])

    def test_forgot_checkout_future_and_accuracy_none(self):
        att = Attendance.objects.create(
            employee=self.emp,
            date=(FROZEN_NOW - timedelta(days=1)).date(),
            check_in_time=FROZEN_NOW - timedelta(days=1),
            attendance_type="check_in",
            type="office",
        )
        with patch("django.utils.timezone.now", return_value=FROZEN_NOW):
            with self.assertRaises(AttendanceLifecycleError):
                AttendanceLifecycleService.submit_forgot_checkout(
                    self.user,
                    {
                        "attendance_id": att.id,
                        "reason": "Forgot",
                        "check_out_time": (FROZEN_NOW + timedelta(hours=2)).isoformat(),
                    },
                )

            req = ForgotCheckoutRequest.objects.create(
                attendance=att,
                reason="Forgot yesterday",
                check_out_time=FROZEN_NOW - timedelta(hours=16),
                status="pending_hr",
            )
            res = AttendanceLifecycleService.process_forgot_checkout(self.hr_user, req.id, "approve")
            self.assertTrue(res["success"])
            loc = AttendanceLocation.objects.get(attendance=att, event="check_out")
            self.assertIsNone(loc.accuracy)
