import decimal
from datetime import date, datetime, time
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.admin_panel.analytics_service import get_attendance_analytics
from apps.attendance.models import Attendance, AttendanceLocation, AttendancePolicy
from apps.attendance.reporting_service import get_daily_report_data, get_monthly_report_data
from apps.attendance.schedule_utils import get_current_active_session_info
from apps.attendance.transaction_service import AttendanceTransactionService
from apps.branches.models import Branch, OfficeSchedule
from apps.employees.models import Department, Designation, Employee, EmployeeProfile, EmployeeStatus

User = get_user_model()
BD_TZ = ZoneInfo("Asia/Dhaka")


class NightShiftGroupingAndDayDetailTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch = Branch.objects.create(
            name="Night Ops HQ",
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
        cls.policy = AttendancePolicy.objects.create(
            branch=cls.branch,
            gps_required="required",
            max_gps_accuracy_meters=100,
            photo_required=False,
            shift_lifecycle_enforced=False,
        )
        cls.dept = Department.objects.create(name="Ops", is_global=True)
        cls.desig = Designation.objects.create(name="Operator")
        cls.admin = User.objects.create_superuser(email="ns_admin@example.com", password="pass", role="admin")

        cls.night_user = User.objects.create_user(email="ns_staff@example.com", password="pass", role="staff")
        cls.night_master = Employee.objects.create(
            user=cls.night_user,
            employee_number="EMP-NS-01",
            first_name="Night",
            last_name="Worker",
            phone="01770000001",
            branch=cls.branch,
            department=cls.dept,
            designation=cls.desig,
            joined_date=date(2026, 10, 1),
            shift="Night Shift (22:00 - 06:00)",
            status=EmployeeStatus.ACTIVE,
        )
        cls.night_emp = EmployeeProfile.objects.create(
            user=cls.night_user,
            master_employee=cls.night_master,
            employee_id="EMP-NS-01",
            full_name="Night Worker",
            phone="01770000001",
            branch=cls.branch,
            is_active=True,
            joined_date=date(2026, 10, 1),
        )

        cls.day_user = User.objects.create_user(email="day_multi@example.com", password="pass", role="staff")
        cls.day_master = Employee.objects.create(
            user=cls.day_user,
            employee_number="EMP-DM-01",
            first_name="Day",
            last_name="Multi",
            phone="01770000002",
            branch=cls.branch,
            department=cls.dept,
            designation=cls.desig,
            joined_date=date(2026, 10, 1),
            status=EmployeeStatus.ACTIVE,
        )
        cls.day_emp = EmployeeProfile.objects.create(
            user=cls.day_user,
            master_employee=cls.day_master,
            employee_id="EMP-DM-01",
            full_name="Day Multi",
            phone="01770000002",
            branch=cls.branch,
            is_active=True,
            joined_date=date(2026, 10, 1),
        )

    def test_night_shift_post_midnight_checkin_and_0200_checkout_group_on_shift_date(self):
        """With lifecycle policy OFF, 22:00-06:00 post-midnight check-in & 02:00 checkout group on shift_date."""
        # Shift started Saturday Dec 19 at 22:00; employee checks in at Dec 20 00:15 and checks out at 02:00
        ci_dt = datetime(2026, 12, 20, 0, 15, 0, tzinfo=BD_TZ)
        co_dt = datetime(2026, 12, 20, 2, 0, 0, tzinfo=BD_TZ)

        with patch("django.utils.timezone.now", return_value=ci_dt), patch(
            "apps.attendance.transaction_service.notify_admins"
        ):
            ci_res = AttendanceTransactionService.check_in(
                self.night_user,
                {"latitude": 23.8103, "longitude": 90.4125, "accuracy": 20},
                validate_photo=False,
            )
        att = Attendance.objects.get(pk=ci_res["session_id"])
        self.assertEqual(att.date, date(2026, 12, 20))
        self.assertEqual(att.shift_date, date(2026, 12, 19))

        with patch("django.utils.timezone.now", return_value=co_dt), patch(
            "apps.attendance.transaction_service.notify_admins"
        ):
            info = get_current_active_session_info(self.night_emp, now=co_dt, policy=self.policy)
            self.assertIsNotNone(info["active_session"])
            self.assertEqual(info["active_session"].id, att.id)
            self.assertEqual(info["unresolved_past_count"], 0)

            co_res = AttendanceTransactionService.check_out(
                self.night_user,
                {"latitude": 23.8103, "longitude": 90.4125, "accuracy": 20},
                validate_photo=False,
            )
            self.assertTrue(co_res["success"])

        frozen = datetime(2026, 12, 21, 12, 0, 0, tzinfo=BD_TZ)
        with patch("django.utils.timezone.now", return_value=frozen):
            daily_dec19 = get_daily_report_data(report_date=date(2026, 12, 19), employee_id=self.night_emp.id)["rows"][0]
            daily_dec20 = get_daily_report_data(report_date=date(2026, 12, 20), employee_id=self.night_emp.id)["rows"][0]
            self.assertTrue(daily_dec19["is_present"])
            self.assertFalse(daily_dec19["is_missing_checkout"])
            self.assertEqual(daily_dec19["check_out_time_str"], "02:00:00 AM")
            self.assertFalse(daily_dec20["is_present"])

            monthly_row = get_monthly_report_data(2026, 12, employee_id=self.night_emp.id)["rows"][0]
            self.assertTrue(monthly_row["day_calcs"][date(2026, 12, 19)]["is_present"])
            self.assertFalse(monthly_row["day_calcs"][date(2026, 12, 20)]["is_present"])

            analytics_19 = get_attendance_analytics(
                self.admin,
                {"range": "custom", "start_date": "2026-12-19", "end_date": "2026-12-19"},
            )
            self.assertEqual(analytics_19["analytics_summary"]["total_present"], 1)

    def test_day_detail_uses_last_session_checkout_location_and_shows_per_session_rows(self):
        """EmployeeDayDetailView uses last completed session co_loc and renders per-session in/out locations."""
        d = date(2026, 12, 17)
        s1 = Attendance.objects.create(
            employee=self.day_emp,
            date=d,
            attendance_type="check_in",
            type="office",
            status="on_time",
            check_in_time=datetime(2026, 12, 17, 9, 0, tzinfo=BD_TZ),
            check_out_time=datetime(2026, 12, 17, 13, 0, tzinfo=BD_TZ),
            total_hours=decimal.Decimal("4.00"),
        )
        AttendanceLocation.objects.create(
            attendance=s1, event="check_in", latitude=23.81, longitude=90.41, address="Gate A In",
            timestamp=datetime(2026, 12, 17, 9, 0, tzinfo=BD_TZ),
        )
        AttendanceLocation.objects.create(
            attendance=s1, event="check_out", latitude=23.81, longitude=90.41, address="Gate B Out",
            timestamp=datetime(2026, 12, 17, 13, 0, tzinfo=BD_TZ),
        )

        s2 = Attendance.objects.create(
            employee=self.day_emp,
            date=d,
            attendance_type="check_in",
            type="office",
            status="on_time",
            check_in_time=datetime(2026, 12, 17, 14, 0, tzinfo=BD_TZ),
            check_out_time=datetime(2026, 12, 17, 18, 0, tzinfo=BD_TZ),
            total_hours=decimal.Decimal("4.00"),
        )
        AttendanceLocation.objects.create(
            attendance=s2, event="check_in", latitude=23.82, longitude=90.42, address="Site C In",
            timestamp=datetime(2026, 12, 17, 14, 0, tzinfo=BD_TZ),
        )
        AttendanceLocation.objects.create(
            attendance=s2, event="check_out", latitude=23.82, longitude=90.42, address="Site D Out",
            timestamp=datetime(2026, 12, 17, 18, 0, tzinfo=BD_TZ),
        )

        self.client.force_login(self.admin)
        frozen = datetime(2026, 12, 20, 12, 0, tzinfo=BD_TZ)
        with patch("django.utils.timezone.now", return_value=frozen):
            resp = self.client.get(
                reverse("admin_panel:reports_employee_day", kwargs={"pk": self.day_emp.id, "date_str": "2026-12-17"})
            )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["ci_loc"].address, "Gate A In")
        self.assertEqual(resp.context["co_loc"].address, "Site D Out")
        html = resp.content.decode("utf-8")
        self.assertIn("Gate A In", html)
        self.assertIn("Gate B Out", html)
        self.assertIn("Site C In", html)
        self.assertIn("Site D Out", html)
