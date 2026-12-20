from datetime import date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.sessions.backends.db import SessionStore
from django.db import connection
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import TrustedDevice, UserSession
from apps.attendance.models import Attendance, AttendanceCoverageRecord, AttendancePolicy
from apps.attendance.reporting_service import (
    get_daily_report_data,
    get_monthly_report_data,
)
from apps.attendance.schedule_utils import (
    calculate_attendance_status,
    get_branch_schedule,
    is_check_in_late,
)
from apps.branches.models import Branch, Holiday, OfficeSchedule
from apps.employees.models import (
    Department,
    Designation,
    Employee,
    EmployeeProfile,
    EmployeeStatus,
)
from apps.leave.models import LeaveRequest, LeaveType
from apps.payroll.configuration_service import PayrollConfigurationService
from apps.payroll.models import (
    EmployeePayrollCalculation,
    EmployeeSalaryAssignment,
    PaymentMode,
    PayrollRun,
    PayrollRunStatus,
    SalaryComponent,
    SalaryComponentType,
    SalaryComponentValueType,
    SalaryStructure,
    SalaryStructureComponent,
)
from apps.payroll.services import PayrollService
from apps.tenants.models import Tenant

User = get_user_model()
BD_TZ = ZoneInfo("Asia/Dhaka")


class SessionWritesAndAuthTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch = Branch.objects.create(
            name="Session HQ",
            latitude=Decimal("23.810300"),
            longitude=Decimal("90.412500"),
            radius_meters=200,
        )
        cls.dept = Department.objects.create(name="Session Ops", is_global=True)
        cls.desig = Designation.objects.create(name="Session Staff")
        cls.user = User.objects.create_user(
            email="sess_staff@example.com",
            phone="01780000001",
            password="StrongPass!123",
            role="staff",
        )
        cls.master = Employee.objects.create(
            user=cls.user,
            employee_number="SESS-01",
            first_name="Session",
            last_name="Staff",
            phone="01780000001",
            branch=cls.branch,
            department=cls.dept,
            designation=cls.desig,
            joined_date=date(2026, 1, 1),
            status=EmployeeStatus.ACTIVE,
        )
        cls.profile = EmployeeProfile.objects.create(
            user=cls.user,
            master_employee=cls.master,
            employee_id="SESS-01",
            full_name="Session Staff",
            phone="01780000001",
            branch=cls.branch,
            is_active=True,
            joined_date=date(2026, 1, 1),
        )

    def test_session_settings_disable_per_request_writes_and_keep_long_age(self):
        self.assertFalse(settings.SESSION_SAVE_EVERY_REQUEST)
        self.assertGreaterEqual(settings.SESSION_COOKIE_AGE, 14 * 24 * 60 * 60)

    def test_empty_numeric_env_vars_fallback_to_defaults(self):
        from unittest.mock import patch
        from fieldtrack.settings import _parse_env_float, _parse_env_int

        with patch.dict("os.environ", {"EMAIL_PORT": "", "EMAIL_TIMEOUT": "  ", "SQLITE_TIMEOUT": ""}):
            self.assertEqual(_parse_env_int("EMAIL_PORT", 587), 587)
            self.assertEqual(_parse_env_int("EMAIL_TIMEOUT", 10), 10)
            self.assertEqual(_parse_env_float("SQLITE_TIMEOUT", 20.0), 20.0)

    def test_login_remember_zero_session_writes_existing_session_middleware_and_logout(self):
        client = Client()
        login_url = reverse("accounts:login")
        # Seed captcha in session before posting login
        get_resp = client.get(login_url)
        self.assertEqual(get_resp.status_code, 200)
        captcha_ans = client.session["captcha_ans"]

        resp = client.post(
            login_url,
            {
                "email": "sess_staff@example.com",
                "password": "StrongPass!123",
                "remember_device": "on",
                "captcha_ans": captcha_ans,
            },
        )
        self.assertEqual(resp.status_code, 302)
        self.assertIn("ft_trusted_device", resp.cookies)
        self.assertTrue(TrustedDevice.objects.filter(user=self.user).exists())

        session_key = client.session.session_key
        self.assertIsNotNone(session_key)
        user_sess = UserSession.objects.get(user=self.user, session_key=session_key, is_active=True)

        # Warmup GET on staff home; last_activity is recent (<60s), so subsequent GETs do zero DB writes
        home_url = reverse("staff:home")
        r1 = client.get(home_url)
        self.assertEqual(r1.status_code, 200)

        with CaptureQueriesContext(connection) as ctx:
            r2 = client.get(home_url)
        self.assertEqual(r2.status_code, 200)
        session_writes = [
            q["sql"]
            for q in ctx
            if "django_session" in q["sql"]
            and q["sql"].lstrip().startswith(("INSERT", "UPDATE", "DELETE"))
        ]
        self.assertEqual(session_writes, [])

        # Existing session created prior to change remains valid (no mass logout)
        pre_store = SessionStore(session_key=session_key)
        self.assertEqual(pre_store.get("_auth_user_id"), str(self.user.pk))

        # SessionDeviceMiddleware enforces idle timeout
        user_sess.last_activity = timezone.now() - timedelta(minutes=120)
        user_sess.save(update_fields=["last_activity"])
        # Use non-testserver SERVER_NAME to exercise production middleware branch
        r_idle = client.get(home_url, SERVER_NAME="trackme.signtechlimited.com")
        self.assertEqual(r_idle.status_code, 302)
        self.assertIn("logged_in_elsewhere", r_idle["Location"])
        user_sess.refresh_from_db()
        self.assertFalse(user_sess.is_active)

        # Fresh login + explicit logout deactivates UserSession and clears session
        client2 = Client()
        client2.get(login_url)
        client2.post(
            login_url,
            {
                "email": "sess_staff@example.com",
                "password": "StrongPass!123",
                "captcha_ans": client2.session["captcha_ans"],
            },
        )
        skey2 = client2.session.session_key
        self.assertTrue(UserSession.objects.filter(user=self.user, session_key=skey2, is_active=True).exists())
        out_resp = client2.post(reverse("accounts:logout"))
        self.assertEqual(out_resp.status_code, 302)
        self.assertFalse(UserSession.objects.filter(user=self.user, session_key=skey2, is_active=True).exists())


class LateArrivalEdgeCasesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.tenant = Tenant.objects.create(name="LateEdgeTenant", slug="late-edge-tenant")
        cls.branch = Branch.objects.create(
            name="Late Edge HQ",
            latitude=Decimal("23.810300"),
            longitude=Decimal("90.412500"),
            radius_meters=200,
        )
        OfficeSchedule.objects.update_or_create(
            branch=cls.branch,
            defaults={
                "office_start_time": time(9, 0),
                "office_end_time": time(18, 0),
                "late_after_minutes": 15,
                "working_days": ["saturday", "sunday", "monday", "tuesday", "wednesday", "thursday"],
            },
        )
        AttendancePolicy.objects.update_or_create(
            branch=cls.branch,
            defaults={"late_grace_minutes": 15},
        )
        cls.dept = Department.objects.create(name="Late Ops", is_global=True)
        cls.desig = Designation.objects.create(name="Operator")
        cls.admin = User.objects.create_superuser(email="late_edge_adm@example.com", password="pass", role="admin")

        cls.leave_type = LeaveType.objects.create(
            name="CasualHalfTest",
            default_days_per_year=10,
            deduction_percent=Decimal("0.00"),
        )
        basic_comp = SalaryComponent.objects.create(
            name="Basic", code="BASIC", type=SalaryComponentType.EARNING,
            value_type=SalaryComponentValueType.PERCENTAGE, value=Decimal("100.00"),
            is_active=True,
        )
        cls.structure = SalaryStructure.objects.create(name="Late Edge Struct", is_active=True)
        SalaryStructureComponent.objects.create(
            salary_structure=cls.structure,
            salary_component=basic_comp,
            value_type=SalaryComponentValueType.PERCENTAGE,
            value=Decimal("100.00"),
        )
        cls.cfg = PayrollConfigurationService.get_active_config(cls.tenant, create_if_missing=True)
        cls.cfg.late_deduction_enabled = True
        cls.cfg.late_days_per_deduction = 1
        cls.cfg.late_deduction_days = Decimal("1.00")
        cls.cfg.save()

    def _make_emp(self, code, email, shift="Day Shift"):
        user = User.objects.create_user(email=email, password="pass", role="staff")
        master = Employee.objects.create(
            user=user,
            employee_number=code,
            first_name=code,
            last_name="Emp",
            phone=f"0179{abs(hash(code)) % 10000000:07d}",
            branch=self.branch,
            department=self.dept,
            designation=self.desig,
            joined_date=date(2026, 1, 1),
            shift=shift,
            status=EmployeeStatus.ACTIVE,
        )
        prof = EmployeeProfile.objects.create(
            user=user,
            master_employee=master,
            employee_id=code,
            full_name=f"{code} Emp",
            phone=master.phone,
            branch=self.branch,
            is_active=True,
            joined_date=date(2026, 1, 1),
        )
        EmployeeSalaryAssignment.objects.create(
            employee=master,
            salary_structure=self.structure,
            gross_salary=Decimal("30000.00"),
            effective_from=date(2026, 1, 1),
            payment_mode=PaymentMode.BANK,
        )
        return master, prof

    def test_overnight_shift_2350_and_2200_threshold_on_shift_date(self):
        _, prof_2350 = self._make_emp("NS-2350", "ns2350@example.com", shift="Late Night (23:50 - 06:00)")
        sched_2350 = get_branch_schedule(prof_2350)

        # 23:50 start + 15m grace = 00:05 next day. Shift date = Dec 19 (Saturday)
        ci_2355 = datetime(2026, 12, 19, 23, 55, tzinfo=BD_TZ)
        ci_0010 = datetime(2026, 12, 20, 0, 10, tzinfo=BD_TZ)
        st_2355 = calculate_attendance_status(ci_2355, sched_2350)
        st_0010 = calculate_attendance_status(ci_0010, sched_2350)
        self.assertEqual(st_2355, "on_time")
        self.assertEqual(st_0010, "late")

        # 22:00-06:00, grace 15 -> 22:10 not late, 22:20 late, 00:10 next day late
        _, prof_2200 = self._make_emp("NS-2200", "ns2200@example.com", shift="Night Shift (22:00 - 06:00)")
        sched_2200 = get_branch_schedule(prof_2200)
        ci_2210 = datetime(2026, 12, 19, 22, 10, tzinfo=BD_TZ)
        ci_2220 = datetime(2026, 12, 19, 22, 20, tzinfo=BD_TZ)
        ci_2200_next = datetime(2026, 12, 20, 0, 10, tzinfo=BD_TZ)
        self.assertEqual(calculate_attendance_status(ci_2210, sched_2200), "on_time")
        self.assertEqual(calculate_attendance_status(ci_2220, sched_2200), "late")
        self.assertEqual(calculate_attendance_status(ci_2200_next, sched_2200), "late")

        # Verify reporting_service agrees even when stored Attendance rows carry legacy status
        d1 = date(2026, 11, 14)  # Saturday
        d2 = date(2026, 11, 15)  # Sunday
        Attendance.objects.create(
            employee=prof_2350, date=d1, shift_date=d1, attendance_type="check_in",
            check_in_time=datetime(2026, 11, 14, 23, 55, tzinfo=BD_TZ),
            check_out_time=datetime(2026, 11, 15, 6, 0, tzinfo=BD_TZ),
            status="late",  # legacy wrong status should be overridden by canonical rule
        )
        Attendance.objects.create(
            employee=prof_2350, date=date(2026, 11, 16), shift_date=d2, attendance_type="check_in",
            check_in_time=datetime(2026, 11, 16, 0, 10, tzinfo=BD_TZ),
            check_out_time=datetime(2026, 11, 16, 6, 0, tzinfo=BD_TZ),
            status="on_time",  # legacy wrong status should be overridden by canonical rule
        )
        daily_1 = get_daily_report_data(report_date=d1, employee_id=prof_2350.id)["rows"][0]
        daily_2 = get_daily_report_data(report_date=d2, employee_id=prof_2350.id)["rows"][0]
        self.assertFalse(daily_1["is_late"])
        self.assertTrue(daily_2["is_late"])

        monthly = get_monthly_report_data(2026, 11, employee_id=prof_2350.id)["rows"][0]
        self.assertEqual(monthly["late"], 1)
        self.assertFalse(monthly["day_calcs"][d1]["is_late"])
        self.assertTrue(monthly["day_calcs"][d2]["is_late"])

    def test_half_day_leave_and_holiday_parity_between_monthly_report_and_payroll(self):
        master, prof = self._make_emp("HD-LATE", "hdl@example.com")
        sched = get_branch_schedule(prof)

        # Nov 2026: 14=Sat, 15=Sun, 16=Mon, 17=Tue
        d_half_ok = date(2026, 11, 14)   # Half-day leave + check-in 11:00 (2h after 09:00) -> NOT late
        d_half_late = date(2026, 11, 15) # Half-day leave + check-in 14:30 (past 13:45 midpoint+grace) -> LATE
        d_holiday = date(2026, 11, 16)   # Public holiday + check-in 11:00 -> holiday_attendance, NOT late

        Holiday.objects.create(name="Edge Holiday", date=d_holiday, branch=self.branch)
        LeaveRequest.objects.create(
            employee=prof, leave_type=self.leave_type,
            start_date=d_half_ok, end_date=d_half_ok,
            number_of_days=Decimal("0.5"), reason="Morning off", status="approved",
        )
        LeaveRequest.objects.create(
            employee=prof, leave_type=self.leave_type,
            start_date=d_half_late, end_date=d_half_late,
            number_of_days=Decimal("0.5"), reason="Morning off", status="approved",
        )

        ci_half_ok = datetime(2026, 11, 14, 11, 0, tzinfo=BD_TZ)
        ci_half_late = datetime(2026, 11, 15, 14, 30, tzinfo=BD_TZ)
        ci_hol = datetime(2026, 11, 16, 11, 0, tzinfo=BD_TZ)

        self.assertEqual(calculate_attendance_status(ci_half_ok, sched), "on_time")
        self.assertEqual(calculate_attendance_status(ci_half_late, sched), "late")
        self.assertEqual(calculate_attendance_status(ci_hol, sched), "holiday_attendance")

        Attendance.objects.create(
            employee=prof, date=d_half_ok, shift_date=d_half_ok, attendance_type="check_in",
            check_in_time=ci_half_ok, check_out_time=datetime(2026, 11, 14, 18, 0, tzinfo=BD_TZ),
            status="late",  # even if saved late before leave approval
        )
        Attendance.objects.create(
            employee=prof, date=d_half_late, shift_date=d_half_late, attendance_type="check_in",
            check_in_time=ci_half_late, check_out_time=datetime(2026, 11, 15, 18, 0, tzinfo=BD_TZ),
            status="late",
        )
        Attendance.objects.create(
            employee=prof, date=d_holiday, shift_date=d_holiday, attendance_type="check_in",
            check_in_time=ci_hol, check_out_time=datetime(2026, 11, 16, 16, 0, tzinfo=BD_TZ),
            status="holiday_attendance",
        )
        for day_num in range(1, 31):
            d = date(2026, 11, day_num)
            if d not in (d_half_ok, d_half_late, d_holiday):
                AttendanceCoverageRecord.objects.create(employee=prof, date=d, coverage_state="complete")

        monthly_row = get_monthly_report_data(2026, 11, employee_id=prof.id)["rows"][0]
        self.assertFalse(monthly_row["day_calcs"][d_half_ok]["is_late"])
        self.assertTrue(monthly_row["day_calcs"][d_half_late]["is_late"])
        self.assertFalse(monthly_row["day_calcs"][d_holiday]["is_late"])
        self.assertEqual(monthly_row["late"], 1)

        run = PayrollRun.objects.create(
            name="Nov 2026 HalfDay Parity",
            period_start=date(2026, 11, 1),
            period_end=date(2026, 11, 30),
            status=PayrollRunStatus.DRAFT,
        )
        PayrollConfigurationService.attach_to_payroll_run(run, config=self.cfg)
        PayrollService.sync_payroll_inputs(run, user=self.admin)
        calc = EmployeePayrollCalculation.objects.get(payroll_run=run, employee=master)
        self.assertEqual(calc.source_total_late_days, monthly_row["late"])

        print(
            "\n[LATE EDGE CASE OUTPUT] "
            f"23:50-06:00@23:55 -> late={is_check_in_late(datetime(2026,12,19,23,55,tzinfo=BD_TZ), get_branch_schedule(self._make_emp('EX-1','ex1@example.com','(23:50 - 06:00)')[1]))} | "
            f"23:50-06:00@00:10 -> late={is_check_in_late(datetime(2026,12,20,0,10,tzinfo=BD_TZ), get_branch_schedule(self._make_emp('EX-2','ex2@example.com','(23:50 - 06:00)')[1]))} | "
            f"22:00-06:00@22:10 -> late={is_check_in_late(datetime(2026,12,19,22,10,tzinfo=BD_TZ), get_branch_schedule(self._make_emp('EX-3','ex3@example.com','(22:00 - 06:00)')[1]))} | "
            f"22:00-06:00@22:20 -> late={is_check_in_late(datetime(2026,12,19,22,20,tzinfo=BD_TZ), get_branch_schedule(self._make_emp('EX-4','ex4@example.com','(22:00 - 06:00)')[1]))} | "
            f"HalfDay+2h -> late={monthly_row['day_calcs'][d_half_ok]['is_late']} | "
            f"Holiday -> late={monthly_row['day_calcs'][d_holiday]['is_late']}"
        )
