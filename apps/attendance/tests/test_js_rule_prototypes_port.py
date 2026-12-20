from datetime import date, datetime, time, timedelta
from io import StringIO
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone

from apps.admin_panel.forms import AdminAttendanceForm
from apps.attendance.models import (
    Attendance,
    AttendanceCoverageRecord,
    AttendancePolicy,
    DailyAttendanceJobRun,
)
from apps.attendance.reporting_service import calculate_employee_day
from apps.attendance.schedule_utils import (
    get_branch_schedule,
    parse_weekly_holiday_policy,
    parse_weekly_holiday_policy_with_errors,
    resolve_employee_holiday,
    resolve_checkout_window,
)
from apps.attendance.sync_utils import detect_clock_skew, validate_client_time
from apps.branches.models import Branch, Holiday, OfficeSchedule
from apps.employees.models import Department, Designation, Employee, EmployeeProfile

User = get_user_model()
BD_TZ = ZoneInfo("Asia/Dhaka")


class PortedJSRulesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch = Branch.objects.create(
            name="Port HQ", latitude=23.81, longitude=90.41, radius_meters=200
        )
        OfficeSchedule.objects.update_or_create(
            branch=cls.branch,
            defaults={
                "office_start_time": time(9, 0),
                "office_end_time": time(18, 0),
                "late_after_minutes": 15,
                "working_days": [
                    "saturday",
                    "sunday",
                    "monday",
                    "tuesday",
                    "wednesday",
                    "thursday",
                ],
            },
        )
        AttendancePolicy.objects.update_or_create(
            branch=cls.branch,
            defaults={"late_grace_minutes": 15},
        )
        cls.dept = Department.objects.create(name="Eng")
        cls.desig = Designation.objects.create(name="Dev")
        cls.user = User.objects.create_user(
            email="port_emp@example.com", password="pass", role="staff"
        )
        cls.master = Employee.objects.create(
            user=cls.user,
            employee_number="PORT-01",
            first_name="Port",
            last_name="Emp",
            department=cls.dept,
            designation=cls.desig,
            branch=cls.branch,
            joined_date=date(2026, 1, 1),
            weekly_holiday_policy="",
        )
        cls.emp = EmployeeProfile.objects.create(
            user=cls.user,
            master_employee=cls.master,
            employee_id="PORT-01",
            full_name="Port Emp",
            department="Eng",
            phone="01711112222",
            branch=cls.branch,
            is_active=True,
            joined_date=date(2026, 1, 1),
        )

    def test_parse_weekly_holidays_js_examples(self):
        self.assertEqual(parse_weekly_holiday_policy("Fri; sat"), ["friday", "saturday"])
        self.assertEqual(parse_weekly_holiday_policy("friday,friday"), ["friday"])
        self.assertEqual(parse_weekly_holiday_policy("  "), [])
        self.assertEqual(parse_weekly_holiday_policy(None), [])

        days, errors = parse_weekly_holiday_policy_with_errors("Firday")
        self.assertEqual(days, [])
        self.assertEqual(errors, ["Firday"])

    def test_resolve_employee_holiday_js_examples(self):
        schedule = get_branch_schedule(self.emp)
        fri = date(2026, 12, 18)
        sat = date(2026, 12, 19)
        mon = date(2026, 12, 21)

        # policy [], branch working [sat..thu], Friday -> holiday; Saturday -> not holiday
        self.master.weekly_holiday_policy = ""
        self.assertTrue(resolve_employee_holiday(self.emp, fri, schedule=schedule))
        self.assertFalse(resolve_employee_holiday(self.emp, sat, schedule=schedule))

        # policy "   " -> falls back to branch working days
        self.master.weekly_holiday_policy = "   "
        self.assertFalse(resolve_employee_holiday(self.emp, sat, schedule=schedule))

        # policy [friday], Saturday -> not holiday
        self.master.weekly_holiday_policy = "friday"
        self.assertFalse(resolve_employee_holiday(self.emp, sat, schedule=schedule))

        # Public holiday on a working day -> holiday
        Holiday.objects.create(name="Victory Day Obs", date=mon, branch=None)
        self.assertTrue(resolve_employee_holiday(self.emp, mon, schedule=schedule))

    def test_calculate_employee_day_and_no_punch_js_examples(self):
        schedule = get_branch_schedule(self.emp)
        today = date(2026, 12, 20)
        thu = date(2026, 12, 17)
        fri = date(2026, 12, 18)
        sat = date(2026, 12, 19)

        # Thu, in 09:20, grace 15, start 09:00 -> Late
        att_thu = Attendance(
            employee=self.emp,
            date=thu,
            shift_date=thu,
            attendance_type="check_in",
            type="office",
            status="late",
            check_in_time=datetime(2026, 12, 17, 9, 20, tzinfo=BD_TZ),
            check_out_time=datetime(2026, 12, 17, 17, 0, tzinfo=BD_TZ),
        )
        res_thu = calculate_employee_day(
            self.emp, thu, [att_thu], schedule=schedule, is_holiday=False, today=today
        )
        self.assertTrue(res_thu["is_late"])
        self.assertEqual(res_thu["late_count"], 1)
        self.assertEqual(res_thu["present_count"], 1)

        # Fri off, works 10:30 -> Worked on Holiday, late_count 0
        att_fri = Attendance(
            employee=self.emp,
            date=fri,
            shift_date=fri,
            attendance_type="check_in",
            type="office",
            status="on_time",
            check_in_time=datetime(2026, 12, 18, 10, 30, tzinfo=BD_TZ),
            check_out_time=datetime(2026, 12, 18, 14, 0, tzinfo=BD_TZ),
        )
        res_fri_work = calculate_employee_day(
            self.emp, fri, [att_fri], schedule=schedule, is_holiday=True, today=today
        )
        self.assertTrue(res_fri_work["is_present"])
        self.assertEqual(res_fri_work["late_count"], 0)

        # Leave covers Thu-Sat (Fri off): Thu=leave, Fri=holiday, Sat=leave
        self.assertEqual(
            calculate_employee_day(
                self.emp, fri, [], schedule=schedule, is_holiday=True, is_on_leave=True, today=today
            )["on_leave_count"],
            0,
        )
        self.assertEqual(
            calculate_employee_day(
                self.emp, sat, [], schedule=schedule, is_holiday=False, is_on_leave=True, today=today
            )["on_leave_count"],
            1,
        )

        # Yesterday, coverage complete, no punch -> Absent
        cov_complete = {"state": "complete"}
        with patch("django.utils.timezone.now", return_value=datetime(2026, 12, 20, 8, 0, tzinfo=BD_TZ)):
            res_abs = calculate_employee_day(
                self.emp, sat, [], schedule=schedule, is_holiday=False, today=today, coverage=cov_complete
            )
        self.assertTrue(res_abs["is_absent"])

        # Yesterday, coverage missing, no punch -> Review, never Absent
        with patch("django.utils.timezone.now", return_value=datetime(2026, 12, 20, 8, 0, tzinfo=BD_TZ)):
            res_rev = calculate_employee_day(
                self.emp, sat, [], schedule=schedule, is_holiday=False, today=today, coverage=None
            )
        self.assertFalse(res_rev["is_absent"])
        self.assertTrue(res_rev["needs_review"])

        # Now 08:00, shift 09:00-18:00 -> Pending
        with patch("django.utils.timezone.now", return_value=datetime(2026, 12, 20, 8, 0, tzinfo=BD_TZ)):
            res_pend = calculate_employee_day(
                self.emp, today, [], schedule=schedule, is_holiday=False, today=today
            )
        self.assertFalse(res_pend["is_absent"])
        self.assertEqual(res_pend["schedule_state"], "pending_shift")

    def test_admin_attendance_form_js_examples(self):
        # 2026-12-01 22:00 -> 2026-12-02 02:00 => valid (4h)
        form_ok = AdminAttendanceForm(
            data={
                "employee": self.emp.pk,
                "date": "2026-12-01",
                "check_in_time": "2026-12-01 22:00",
                "check_out_time": "2026-12-02 02:00",
                "type": "office",
                "status": "on_time",
                "ot_status": "none",
            }
        )
        self.assertTrue(form_ok.is_valid(), form_ok.errors)

        # 09:00 -> 08:00 same day => error
        form_bad = AdminAttendanceForm(
            data={
                "employee": self.emp.pk,
                "date": "2026-12-01",
                "check_in_time": "2026-12-01 09:00",
                "check_out_time": "2026-12-01 08:00",
                "type": "office",
                "status": "on_time",
                "ot_status": "none",
            }
        )
        self.assertFalse(form_bad.is_valid())

        # Checkout missing (open session) => valid
        form_open = AdminAttendanceForm(
            data={
                "employee": self.emp.pk,
                "date": "2026-12-01",
                "check_in_time": "2026-12-01 22:00",
                "check_out_time": "",
                "type": "office",
                "status": "on_time",
                "ot_status": "none",
            }
        )
        self.assertTrue(form_open.is_valid(), form_open.errors)

    def test_shift_date_grouping_js_examples(self):
        # 22:00-06:00, punch Dec 2 02:00 -> Dec 1
        win1 = resolve_checkout_window(
            datetime(2026, 12, 2, 2, 0, tzinfo=BD_TZ),
            schedule_times=(time(22, 0), time(6, 0)),
            tz=BD_TZ,
        )
        self.assertEqual(win1["shift_date"], date(2026, 12, 1))

        # 09:00-18:00, punch Dec 2 08:00 -> Dec 2
        win2 = resolve_checkout_window(
            datetime(2026, 12, 2, 8, 0, tzinfo=BD_TZ),
            schedule_times=(time(9, 0), time(18, 0)),
            tz=BD_TZ,
        )
        self.assertEqual(win2["shift_date"], date(2026, 12, 2))

        # UTC crosses midnight (2026-12-01T23:30:00Z = Dec 2 05:30 Dhaka) -> Dec 1
        win_utc = resolve_checkout_window(
            datetime(2026, 12, 1, 23, 30, tzinfo=ZoneInfo("UTC")),
            schedule_times=(time(22, 0), time(6, 0)),
            tz=BD_TZ,
        )
        self.assertEqual(win_utc["shift_date"], date(2026, 12, 1))

    def test_clock_skew_flag_js_examples(self):
        # client 09:00, server 09:40 -> flagged, gap 2400s
        flagged, gap, _ = detect_clock_skew(
            datetime(2026, 12, 20, 9, 0, tzinfo=BD_TZ),
            datetime(2026, 12, 20, 9, 40, tzinfo=BD_TZ),
        )
        self.assertTrue(flagged)
        self.assertEqual(gap, 2400)

        # client 09:00, server 09:05 -> ok
        flagged_ok, gap_ok, _ = detect_clock_skew(
            datetime(2026, 12, 20, 9, 0, tzinfo=BD_TZ),
            datetime(2026, 12, 20, 9, 5, tzinfo=BD_TZ),
        )
        self.assertFalse(flagged_ok)
        self.assertEqual(gap_ok, 300)

        # gap exactly equals threshold -> ok
        flagged_eq, _, _ = detect_clock_skew(
            datetime(2026, 12, 20, 9, 0, tzinfo=BD_TZ),
            datetime(2026, 12, 20, 9, 10, tzinfo=BD_TZ),
        )
        self.assertFalse(flagged_eq)

        # client time missing -> None
        self.assertIsNone(validate_client_time(None))

    def test_run_daily_jobs_idempotency_and_today_rejection(self):
        yesterday = timezone.localdate() - timedelta(days=1)
        today = timezone.localdate()

        calls = []

        def fake_call(name, *args, **kwargs):
            calls.append(name)

        with patch(
            "apps.attendance.management.commands.run_daily_attendance_jobs.call_command",
            side_effect=fake_call,
        ):
            call_command("run_daily_attendance_jobs", date=yesterday.strftime("%Y-%m-%d"), stdout=StringIO())
            # Second run for same date skips duplicate work
            call_command("run_daily_attendance_jobs", date=yesterday.strftime("%Y-%m-%d"), stdout=StringIO())

        self.assertEqual(calls, ["reconcile_coverage", "mark_daily_absences"])
        self.assertEqual(DailyAttendanceJobRun.objects.filter(target_date=yesterday, status="success").count(), 1)

        with self.assertRaises(CommandError):
            call_command("run_daily_attendance_jobs", date=today.strftime("%Y-%m-%d"), stdout=StringIO())
