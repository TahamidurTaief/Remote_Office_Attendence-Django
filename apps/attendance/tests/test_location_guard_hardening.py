import json
import os
import uuid
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.attendance.lifecycle_service import AttendanceLifecycleService
from apps.attendance.models import Attendance, AttendanceLocation
from apps.branches.models import Branch, OfficeSchedule
from apps.employees.models import Department, Designation, Employee, EmployeeLocationSync, EmployeeProfile

User = get_user_model()
BD_TZ = ZoneInfo("Asia/Dhaka")


class LocationGuardAndTrackingHardeningTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch = Branch.objects.create(name="Loc HQ", latitude=23.8103, longitude=90.4125, radius_meters=500)
        OfficeSchedule.objects.update_or_create(
            branch=cls.branch,
            defaults={
                "office_start_time": datetime.strptime("09:00", "%H:%M").time(),
                "office_end_time": datetime.strptime("18:00", "%H:%M").time(),
                "late_after_minutes": 15,
                "working_days": ["saturday", "sunday", "monday", "tuesday", "wednesday", "thursday"],
            },
        )
        cls.dept = Department.objects.create(name="Ops")
        cls.desig = Designation.objects.create(name="Staff")

        cls.staff_user = User.objects.create_user(email="loc_staff@example.com", password="pass", role="staff")
        cls.master = Employee.objects.create(
            user=cls.staff_user,
            employee_number="LOC-01",
            first_name="Loc",
            last_name="Staff",
            department=cls.dept,
            designation=cls.desig,
            branch=cls.branch,
            joined_date=date(2026, 1, 1),
        )
        cls.profile = EmployeeProfile.objects.create(
            user=cls.staff_user,
            master_employee=cls.master,
            employee_id="LOC-01",
            full_name="Loc Staff",
            department="Ops",
            phone="01712345001",
            branch=cls.branch,
            is_active=True,
            joined_date=date(2026, 1, 1),
        )

    def test_1_location_scripts_loaded_only_on_staff_home_checkin_and_field_visit(self):
        self.client.force_login(self.staff_user)
        guard_pattern = r"location_guard(?:\.[0-9a-f]+)?\.js"
        tracker_pattern = r"location_tracker(?:\.[0-9a-f]+)?\.js"

        for url_name in ("staff:home", "staff:check_in", "staff:field_visit"):
            html = self.client.get(reverse(url_name)).content.decode("utf-8")
            self.assertRegex(html, guard_pattern, f"{url_name} must load location_guard.js")
            self.assertRegex(html, tracker_pattern, f"{url_name} must load location_tracker.js")

        # Attendance history & employee dashboard & app-shell must NOT load them
        att_html = self.client.get(reverse("staff:attendance")).content.decode("utf-8")
        self.assertNotRegex(att_html, guard_pattern)
        self.assertNotRegex(att_html, tracker_pattern)

        with open(os.path.join(settings.BASE_DIR, "templates", "cotton", "app-shell.html"), encoding="utf-8") as fh:
            shell_src = fh.read()
        self.assertNotRegex(shell_src, guard_pattern)
        self.assertNotRegex(shell_src, tracker_pattern)

        with open(os.path.join(settings.BASE_DIR, "templates", "dashboard", "employee_dashboard.html"), encoding="utf-8") as fh:
            dash_src = fh.read()
        self.assertNotRegex(dash_src, guard_pattern)
        self.assertNotRegex(dash_src, tracker_pattern)

    def test_2_location_guard_js_watch_lifecycle_and_mandatory_throttle(self):
        js_path = os.path.join(settings.BASE_DIR, "static", "js", "location_guard.js")
        with open(js_path, encoding="utf-8") as fh:
            src = fh.read()

        self.assertIn("pagehide", src)
        self.assertIn("visibilitychange", src)
        self.assertIn("clearWatch(this.watchId)", src)
        self.assertIn("ft_mandatory_loc_last_sent_at", src)
        self.assertIn("10 * 60 * 1000", src)
        self.assertIn("(nowMs - fixMs) >= 60000", src)

    def test_3_save_mandatory_location_validates_sync_uuid_400_and_role_403(self):
        # Unauthorized custom role -> 403
        unauth_user = User.objects.create_user(email="unauth_loc@example.com", password="pass", role="client")
        EmployeeProfile.objects.create(
            user=unauth_user,
            employee_id="LOC-UNAUTH",
            full_name="Unauth User",
            department="Ops",
            phone="01712345002",
            branch=self.branch,
            is_active=True,
            joined_date=date(2026, 1, 1),
        )
        self.client.force_login(unauth_user)
        now_iso = timezone.now().isoformat()
        resp_403 = self.client.post(
            reverse("attendance:save_mandatory_location"),
            data=json.dumps({
                "latitude": 23.8103,
                "longitude": 90.4125,
                "accuracy": 10,
                "location_captured_at": now_iso,
            }),
            content_type="application/json",
        )
        self.assertEqual(resp_403.status_code, 403)

        # Staff user with invalid sync_uuid -> 400 (never 500)
        self.client.force_login(self.staff_user)
        resp_400 = self.client.post(
            reverse("attendance:save_mandatory_location"),
            data=json.dumps({
                "latitude": 23.8103,
                "longitude": 90.4125,
                "accuracy": 10,
                "sync_uuid": "not-a-valid-uuid",
                "location_captured_at": now_iso,
            }),
            content_type="application/json",
        )
        self.assertEqual(resp_400.status_code, 400)

        # Staff user with valid UUID succeeds & is idempotent
        valid_uuid = str(uuid.uuid4())
        resp_ok = self.client.post(
            reverse("attendance:save_mandatory_location"),
            data=json.dumps({
                "latitude": 23.8103,
                "longitude": 90.4125,
                "accuracy": 12,
                "sync_uuid": valid_uuid,
                "location_captured_at": now_iso,
            }),
            content_type="application/json",
        )
        self.assertEqual(resp_ok.status_code, 200)
        self.assertEqual(EmployeeLocationSync.objects.filter(sync_uuid=valid_uuid).count(), 1)

    def test_4_save_location_uses_get_employee_and_skips_stale_old_open_session(self):
        # User linked via master_employee.legacy_profile only (EmployeeProfile.user is a different/unset link)
        user_master_only = User.objects.create_user(email="master_loc@example.com", password="pass", role="staff")
        master_only = Employee.objects.create(
            user=user_master_only,
            employee_number="LOC-M1",
            first_name="Master",
            last_name="Only",
            department=self.dept,
            designation=self.desig,
            branch=self.branch,
            joined_date=date(2026, 1, 1),
        )
        orphan_user = User.objects.create_user(email="orphan_loc@example.com", password="pass", role="staff")
        linked_profile = EmployeeProfile.objects.create(
            user=orphan_user,
            master_employee=master_only,
            employee_id="LOC-M1",
            full_name="Master Linked",
            department="Ops",
            phone="01712345003",
            branch=self.branch,
            is_active=True,
            joined_date=date(2026, 1, 1),
        )

        # Old open session from yesterday -> expired checkout window, must NOT receive location points
        yesterday = timezone.localdate() - timedelta(days=1)
        old_ci = timezone.now() - timedelta(days=1, hours=2)
        old_session = Attendance.objects.create(
            employee=linked_profile,
            date=yesterday,
            attendance_type="check_in",
            type="office",
            status="on_time",
            check_in_time=old_ci,
            check_out_time=None,
        )

        now_dt = timezone.now()
        post_data = {
            "latitude": "23.8103",
            "longitude": "90.4125",
            "accuracy": "15",
            "address": "Dhaka",
            "location_captured_at": now_dt.isoformat(),
        }

        res_no_active = AttendanceLifecycleService.save_location(user_master_only, post_data)
        self.assertFalse(res_no_active["success"])
        self.assertTrue(res_no_active.get("stop_tracking"))
        self.assertEqual(AttendanceLocation.objects.filter(attendance=old_session, event="auto_track").count(), 0)

        # Resolve yesterday's session, then create current active session today
        old_session.check_out_time = old_ci + timedelta(hours=8)
        old_session.save(update_fields=["check_out_time"])

        today = timezone.localdate()
        curr_session = Attendance.objects.create(
            employee=linked_profile,
            date=today,
            attendance_type="check_in",
            type="office",
            status="on_time",
            check_in_time=now_dt - timedelta(minutes=10),
            check_out_time=None,
        )
        res_ok = AttendanceLifecycleService.save_location(user_master_only, post_data)
        self.assertTrue(res_ok["success"])
        self.assertEqual(AttendanceLocation.objects.filter(attendance=curr_session, event="auto_track").count(), 1)
        self.assertEqual(AttendanceLocation.objects.filter(attendance=old_session, event="auto_track").count(), 0)
