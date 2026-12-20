from datetime import date, datetime

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.attendance.models import AttendancePolicy
from apps.branches.models import Branch, OfficeSchedule
from apps.employees.models import Department, Designation, Employee, EmployeeProfile

User = get_user_model()


class SessionAndCheckInScheduleParityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch = Branch.objects.create(name="Parity HQ", latitude=23.81, longitude=90.41, radius_meters=500)
        OfficeSchedule.objects.update_or_create(
            branch=cls.branch,
            defaults={
                "office_start_time": datetime.strptime("09:00", "%H:%M").time(),
                "office_end_time": datetime.strptime("18:00", "%H:%M").time(),
                "late_after_minutes": 30,
                "working_days": ["saturday", "sunday", "monday", "tuesday", "wednesday", "thursday"],
            },
        )
        AttendancePolicy.objects.update_or_create(
            branch=cls.branch,
            defaults={
                "late_grace_minutes": 5,
            },
        )
        cls.dept = Department.objects.create(name="Ops")
        cls.desig = Designation.objects.create(name="Staff")

    def test_1_session_settings_30_days_and_no_save_every_request(self):
        self.assertEqual(settings.SESSION_COOKIE_AGE, 30 * 24 * 60 * 60)
        self.assertFalse(settings.SESSION_SAVE_EVERY_REQUEST)

    def test_2_check_in_page_uses_dynamic_schedule_employee_shift_and_policy_grace(self):
        user = User.objects.create_user(email="shift_parity@example.com", password="pass", role="staff")
        master = Employee.objects.create(
            user=user,
            employee_number="PAR-01",
            first_name="Parity",
            last_name="Staff",
            department=self.dept,
            designation=self.desig,
            branch=self.branch,
            shift="Custom Shift (10:00 AM - 07:00 PM)",
            joined_date=date(2026, 1, 1),
        )
        EmployeeProfile.objects.create(
            user=user,
            master_employee=master,
            employee_id="PAR-01",
            full_name="Parity Staff",
            department="Ops",
            phone="01755550001",
            branch=self.branch,
            is_active=True,
            joined_date=date(2026, 1, 1),
        )

        self.client.force_login(user)
        resp = self.client.get(reverse("staff:check_in"))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")

        self.assertEqual(resp.context["shift_info"], "10:00 AM – 07:00 PM")
        self.assertEqual(resp.context["grace_period"], 5)
        self.assertIn("Shift: 10:00 AM – 07:00 PM", html)
        self.assertIn("5 min grace period", html)
