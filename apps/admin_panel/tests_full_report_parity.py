import csv
import decimal
import io
from datetime import date, datetime, time, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

import openpyxl
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.admin_panel.analytics_service import get_attendance_analytics
from apps.admin_panel.dashboard_services import get_hr_dashboard_data
from apps.admin_panel.views import get_absent_records
from apps.attendance.models import (
    Attendance,
    AttendanceAuditLog,
    AttendanceCoverageRecord,
    AttendancePolicy,
)
from apps.attendance.reporting_service import (
    get_daily_report_data,
    get_monthly_report_data,
)
from apps.branches.models import Branch, Holiday, OfficeSchedule
from apps.employees.models import Department, Designation, Employee, EmployeeProfile, EmployeeStatus
from apps.leave.models import LeaveRequest, LeaveType

User = get_user_model()
BD_TZ = ZoneInfo("Asia/Dhaka")


class FullReportParityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        # Branch 1: Sat-Thu working (Friday weekly off), 09:00-18:00
        cls.branch = Branch.objects.create(
            name="Parity HQ",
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
                "overtime_after_minutes": 30,
                "working_days": ["saturday", "sunday", "monday", "tuesday", "wednesday", "thursday"],
            },
        )
        AttendancePolicy.objects.create(
            branch=cls.branch,
            late_grace_minutes=15,
            photo_required=False,
        )

        # Public holiday on Monday 2026-06-15 for this branch
        Holiday.objects.create(branch=cls.branch, date=date(2026, 6, 15), name="Mid-June Holiday")

        cls.dept = Department.objects.create(name="Engineering", is_global=True)
        cls.desig = Designation.objects.create(name="Engineer")
        cls.admin = User.objects.create_superuser(
            email="full_parity_adm@example.com", password="pass", role="admin"
        )
        cls.leave_type = LeaveType.objects.create(name="Annual", default_days_per_year=15, is_active=True)

        # Employee A: default blank weekly_holiday_policy -> follows branch (Sat working, Fri off)
        cls.u_a = User.objects.create_user(email="par_a@example.com", password="pass", role="staff")
        cls.m_a = Employee.objects.create(
            user=cls.u_a,
            employee_number="EMP-FULL-A",
            first_name="Alpha",
            last_name="Blank",
            phone="01711000101",
            branch=cls.branch,
            department=cls.dept,
            designation=cls.desig,
            joined_date=date(2026, 5, 1),
            weekly_holiday_policy="",
            status=EmployeeStatus.ACTIVE,
        )
        cls.emp_a = EmployeeProfile.objects.create(
            user=cls.u_a,
            master_employee=cls.m_a,
            employee_id="EMP-FULL-A",
            full_name="Alpha Blank",
            phone="01711000101",
            branch=cls.branch,
            joined_date=date(2026, 5, 1),
            overtime_enabled=True,
            is_active=True,
        )

        # Employee B: custom weekly_holiday_policy="sunday" -> Sunday off, Friday & Saturday working
        cls.u_b = User.objects.create_user(email="par_b@example.com", password="pass", role="staff")
        cls.m_b = Employee.objects.create(
            user=cls.u_b,
            employee_number="EMP-FULL-B",
            first_name="Beta",
            last_name="Custom",
            phone="01711000102",
            branch=cls.branch,
            department=cls.dept,
            designation=cls.desig,
            joined_date=date(2026, 5, 1),
            weekly_holiday_policy="sunday",
            status=EmployeeStatus.ACTIVE,
        )
        cls.emp_b = EmployeeProfile.objects.create(
            user=cls.u_b,
            master_employee=cls.m_b,
            employee_id="EMP-FULL-B",
            full_name="Beta Custom",
            phone="01711000102",
            branch=cls.branch,
            joined_date=date(2026, 5, 1),
            is_active=True,
        )

        # Employee C: overnight shift 22:00-06:00, blank holiday policy (Friday off)
        cls.u_c = User.objects.create_user(email="par_c@example.com", password="pass", role="staff")
        cls.m_c = Employee.objects.create(
            user=cls.u_c,
            employee_number="EMP-FULL-C",
            first_name="Gamma",
            last_name="Night",
            phone="01711000103",
            branch=cls.branch,
            department=cls.dept,
            designation=cls.desig,
            joined_date=date(2026, 5, 1),
            shift="22:00 - 06:00",
            weekly_holiday_policy="",
            status=EmployeeStatus.ACTIVE,
        )
        cls.emp_c = EmployeeProfile.objects.create(
            user=cls.u_c,
            master_employee=cls.m_c,
            employee_id="EMP-FULL-C",
            full_name="Gamma Night",
            phone="01711000103",
            branch=cls.branch,
            joined_date=date(2026, 5, 1),
            overtime_enabled=True,
            is_active=True,
        )

        # Complete coverage for June 1..30 across A, B, C
        for emp in (cls.emp_a, cls.emp_b, cls.emp_c):
            for day_num in range(1, 31):
                AttendanceCoverageRecord.objects.create(
                    employee=emp,
                    date=date(2026, 6, day_num),
                    coverage_state="complete",
                    attestation_source="test",
                )

    def _make_att(self, emp, d, in_t, out_t=None, status="on_time", shift_d=None, out_next_day=False):
        ci_dt = timezone.make_aware(datetime.combine(d, in_t), BD_TZ)
        co_dt = None
        hours = None
        if out_t is not None:
            co_d = d + timedelta(days=1) if out_next_day else d
            co_dt = timezone.make_aware(datetime.combine(co_d, out_t), BD_TZ)
            hours = round((co_dt - ci_dt).total_seconds() / 3600.0, 2)
        return Attendance.objects.create(
            employee=emp,
            date=d,
            shift_date=shift_d or d,
            attendance_type="check_in",
            type="office",
            status=status,
            check_in_time=ci_dt,
            check_out_time=co_dt,
            total_hours=hours,
        )

    def test_01_holiday_variants_leave_overnight_edit_and_pending_shift(self):
        # 1) Default blank policy: Saturday 2026-06-06 is working day -> Absent without punch
        # 2) Custom policy ("sunday"): Saturday 2026-06-06 is working day, Sunday 2026-06-07 is Holiday
        # 3) Branch holiday 2026-06-15 -> Holiday for all
        # 4) Holiday late: emp_a checks in Friday 2026-06-12 at 11:30 -> Worked on Holiday, late=0
        self._make_att(self.emp_a, date(2026, 6, 12), time(11, 30), time(14, 30), status="late")

        # 5) Weekend leave: emp_a approved leave Thu 2026-06-18 .. Sat 2026-06-20 (Fri 2026-06-19 off)
        LeaveRequest.objects.create(
            employee=self.emp_a,
            leave_type=self.leave_type,
            start_date=date(2026, 6, 18),
            end_date=date(2026, 6, 20),
            status="approved",
        )

        # 6) Overnight shift + Admin edit checkout:
        # Check-in 2026-06-08 22:00, check-out 2026-06-09 02:00 (4h)
        night_att = self._make_att(
            self.emp_c, date(2026, 6, 8), time(22, 0), time(2, 0),
            status="on_time", shift_d=date(2026, 6, 8), out_next_day=True,
        )

        self.client.force_login(self.admin)

        # Admin edits checkout to 2026-06-09 07:00 (9h -> 1h over 8h shift + recalculated)
        edit_resp = self.client.post(
            reverse("admin_panel:attendance_edit", args=[night_att.pk]),
            {
                "employee": self.emp_c.pk,
                "date": "2026-06-08",
                "check_in_time": "2026-06-08T22:00",
                "check_out_time": "2026-06-09T07:00",
                "status": "on_time",
                "ot_status": "none",
                "type": "office",
                "note": "Admin extended overnight checkout",
            },
        )
        self.assertEqual(edit_resp.status_code, 302)
        night_att.refresh_from_db()
        self.assertEqual(float(night_att.total_hours), 9.0)
        self.assertTrue(
            AttendanceAuditLog.objects.filter(attendance=night_att, action="admin_edit").exists()
        )

        # Frozen clock: Monday 2026-06-22 at 08:00 AM (before 09:00 shift start -> pending_shift)
        frozen_now = datetime(2026, 6, 22, 8, 0, tzinfo=BD_TZ)
        with patch("django.utils.timezone.now", return_value=frozen_now):
            # Pending shift on June 22 (08:00 AM): NOT absent anywhere
            d22_daily = get_daily_report_data(report_date=date(2026, 6, 22), employee_id=self.emp_a.id)
            self.assertEqual(d22_daily["absent"], 0)
            self.assertEqual(d22_daily["rows"][0]["status_display"], "Pending")
            self.assertEqual(get_absent_records(date_from=date(2026, 6, 22), date_to=date(2026, 6, 22), employee_id=self.emp_a.id), [])

            # Saturday June 6: emp_a blank policy -> working day -> Absent across daily & monthly & get_absent_records
            sat6 = date(2026, 6, 6)
            self.assertEqual(get_daily_report_data(report_date=sat6, employee_id=self.emp_a.id)["rows"][0]["status"], "absent")
            self.assertEqual(len(get_absent_records(date_from=sat6, date_to=sat6, employee_id=self.emp_a.id)), 1)

            # Sunday June 7: emp_b custom policy="sunday" -> Holiday across daily & absent
            sun7 = date(2026, 6, 7)
            self.assertEqual(get_daily_report_data(report_date=sun7, employee_id=self.emp_b.id)["rows"][0]["status"], "holiday")
            self.assertEqual(get_absent_records(date_from=sun7, date_to=sun7, employee_id=self.emp_b.id), [])

            # Monday June 15: branch holiday -> Holiday
            mon15 = date(2026, 6, 15)
            self.assertEqual(get_daily_report_data(report_date=mon15, employee_id=self.emp_a.id)["rows"][0]["status"], "holiday")

            # Friday June 12: emp_a worked on holiday (late check-in 11:30) -> Worked on Holiday, late=0
            fri12 = date(2026, 6, 12)
            fri_row = get_daily_report_data(report_date=fri12, employee_id=self.emp_a.id)["rows"][0]
            self.assertEqual(fri_row["status_display"], "Worked on Holiday")
            self.assertFalse(fri_row["is_late"])

            # Weekend leave June 18..20 for emp_a: June 19 (Fri) stays Holiday, June 18 & 20 are On Leave
            m_a_data = get_monthly_report_data(2026, 6, employee_id=self.emp_a.id)
            day_calcs_a = m_a_data["rows"][0]["day_calcs"]
            self.assertEqual(day_calcs_a[date(2026, 6, 18)]["status"], "on_leave")
            self.assertEqual(day_calcs_a[date(2026, 6, 19)]["status"], "holiday")
            self.assertEqual(day_calcs_a[date(2026, 6, 20)]["status"], "on_leave")
            self.assertEqual(m_a_data["rows"][0]["on_leave"], 2)

            # Overnight edited shift for emp_c on June 8: 9.0h under June 8, June 9 not present
            m_c_data = get_monthly_report_data(2026, 6, employee_id=self.emp_c.id)
            self.assertEqual(m_c_data["rows"][0]["day_calcs"][date(2026, 6, 8)]["total_hours"], 9.0)
            self.assertFalse(m_c_data["rows"][0]["day_calcs"][date(2026, 6, 9)]["is_present"])

    def test_02_full_june_cross_surface_parity_daily_monthly_employee_exports_dashboard(self):
        # Set up deterministic June 2026 attendance for emp_a (reference clock: 2026-06-30 23:00 BD_TZ):
        # June 2026: 30 days. Branch Sat-Thu working -> 4 Fridays (5, 12, 19, 26) + 1 branch holiday (15) = 5 Holidays.
        # 25 working days:
        #   - 20 Present (18 On Time + 2 Late on June 3 and June 10)
        #   - 2 On Leave (June 18, June 20; spanning Friday June 19 -> Friday remains Holiday)
        #   - 3 Absent (remaining working days: June 27, 28, 29)
        LeaveRequest.objects.create(
            employee=self.emp_a,
            leave_type=self.leave_type,
            start_date=date(2026, 6, 18),
            end_date=date(2026, 6, 20),
            status="approved",
        )
        present_days = [
            1, 2, 3, 4,
            6, 7, 8, 9, 10, 11,
            13, 14, 16, 17,
            21, 22, 23, 24, 25, 30,
        ]
        late_days = {3, 10}
        for d_num in present_days:
            d = date(2026, 6, d_num)
            is_l = d_num in late_days
            self._make_att(
                self.emp_a,
                d,
                time(9, 45) if is_l else time(9, 0),
                time(18, 0),
                status="late" if is_l else "on_time",
            )

        frozen_now = datetime(2026, 6, 30, 23, 0, tzinfo=BD_TZ)
        self.client.force_login(self.admin)

        with patch("django.utils.timezone.now", return_value=frozen_now):
            # 1. Daily service across full June range
            daily = get_daily_report_data(
                start_date=date(2026, 6, 1),
                end_date=date(2026, 6, 30),
                employee_id=self.emp_a.id,
            )
            daily_holidays = sum(1 for r in daily["rows"] if r["status"] == "holiday")
            daily_leaves = sum(1 for r in daily["rows"] if r["status"] == "on_leave")
            self.assertEqual(daily["present"], 20)
            self.assertEqual(daily["late"], 2)
            self.assertEqual(daily["absent"], 3)
            self.assertEqual(daily_leaves, 2)
            self.assertEqual(daily_holidays, 5)

            # 2. Monthly service & HTML view
            monthly = get_monthly_report_data(2026, 6, employee_id=self.emp_a.id)
            m_row = monthly["rows"][0]
            self.assertEqual(monthly["working_days"], 25)
            self.assertEqual(m_row["present"], 20)
            self.assertEqual(m_row["late"], 2)
            self.assertEqual(m_row["absent"], 3)
            self.assertEqual(m_row["on_leave"], 2)

            monthly_resp = self.client.get(
                reverse("admin_panel:reports_monthly"),
                {"month": "2026-06", "employee": str(self.emp_a.id)},
            )
            self.assertEqual(monthly_resp.status_code, 200)
            self.assertEqual(monthly_resp.context["total_present"], 20)
            self.assertEqual(monthly_resp.context["total_late"], 2)
            self.assertEqual(monthly_resp.context["total_absent"], 3)
            self.assertEqual(monthly_resp.context["total_on_leave"], 2)

            # 3. Employee individual monthly report view
            emp_resp = self.client.get(
                reverse("admin_panel:reports_employee_month", args=[self.emp_a.id, 2026, 6])
            )
            self.assertEqual(emp_resp.status_code, 200)
            self.assertEqual(emp_resp.context["present"], 20)
            self.assertEqual(emp_resp.context["late"], 2)
            self.assertEqual(emp_resp.context["absent"], 3)
            self.assertEqual(emp_resp.context["on_leave"], 2)
            self.assertEqual(sum(1 for r in emp_resp.context["table_rows"] if r["status"] == "holiday"), 5)

            # 4. Daily Range CSV export
            csv_resp = self.client.get(
                reverse("admin_panel:reports_export_csv"),
                {"date_from": "2026-06-01", "date_to": "2026-06-30", "employee": str(self.emp_a.id)},
            )
            self.assertEqual(csv_resp.status_code, 200)
            csv_rows = list(csv.reader(io.StringIO(csv_resp.content.decode("utf-8"))))
            status_col = [r[8] for r in csv_rows[1:] if len(r) > 8]
            self.assertEqual(sum(1 for s in status_col if s in ("On Time", "Late")), 20)
            self.assertEqual(sum(1 for s in status_col if s == "Late"), 2)
            self.assertEqual(sum(1 for s in status_col if s == "Absent"), 3)
            self.assertEqual(sum(1 for s in status_col if s == "On Leave"), 2)
            self.assertEqual(sum(1 for s in status_col if s == "Holiday"), 5)

            # 5. Daily Range XLSX export
            xlsx_resp = self.client.get(
                reverse("admin_panel:reports_export_excel"),
                {"date_from": "2026-06-01", "date_to": "2026-06-30", "employee": str(self.emp_a.id)},
            )
            self.assertEqual(xlsx_resp.status_code, 200)
            wb_d = openpyxl.load_workbook(io.BytesIO(xlsx_resp.content))
            ws_d = wb_d.active
            xl_statuses = [
                row[8] for row in ws_d.iter_rows(values_only=True)
                if len(row) > 8 and row[2] == "EMP-FULL-A"
            ]
            self.assertEqual(sum(1 for s in xl_statuses if s in ("On Time", "Late")), 20)
            self.assertEqual(sum(1 for s in xl_statuses if s == "Late"), 2)
            self.assertEqual(sum(1 for s in xl_statuses if s == "Absent"), 3)
            self.assertEqual(sum(1 for s in xl_statuses if s == "On Leave"), 2)
            self.assertEqual(sum(1 for s in xl_statuses if s == "Holiday"), 5)

            # 6. Monthly XLSX export summary row (Present, Absent, On Leave, Late)
            mx_resp = self.client.get(
                reverse("admin_panel:reports_export_monthly_xlsx"),
                {"month": "2026-06", "employee": str(self.emp_a.id)},
            )
            self.assertEqual(mx_resp.status_code, 200)
            wb_m = openpyxl.load_workbook(io.BytesIO(mx_resp.content))
            ws_m = wb_m.active
            start_sum_col = 3 + (30 * 2)  # 30 days in June -> col 63
            self.assertEqual(ws_m.cell(row=4, column=start_sum_col).value, 20)     # Present
            self.assertEqual(ws_m.cell(row=4, column=start_sum_col + 1).value, 3)  # Absent
            self.assertEqual(ws_m.cell(row=4, column=start_sum_col + 2).value, 2)  # On Leave
            self.assertEqual(ws_m.cell(row=4, column=start_sum_col + 3).value, 2)  # Late

            # 7. Daily PDF export renders cleanly
            pdf_resp = self.client.get(
                reverse("admin_panel:reports_export_pdf"),
                {"date_from": "2026-06-01", "date_to": "2026-06-30", "employee": str(self.emp_a.id)},
            )
            self.assertEqual(pdf_resp.status_code, 200)
            self.assertTrue(pdf_resp.content.startswith(b"%PDF"))

            # 8. Dashboard analytics, get_absent_records, and AdminAttendanceListView parity
            # Scope analytics to emp_a via branch+dept, checking single employee_id via summary/employee_rows
            analytics = get_attendance_analytics(
                self.admin,
                {
                    "range": "custom",
                    "start_date": "2026-06-01",
                    "end_date": "2026-06-30",
                    "branch": str(self.branch.id),
                },
            )
            emp_a_analytic = analytics["analytics_summary"]["emp_stats"][self.emp_a.id]
            self.assertEqual(emp_a_analytic["present"], 20)
            self.assertEqual(emp_a_analytic["late"], 2)
            self.assertEqual(emp_a_analytic["absent"], 3)
            self.assertEqual(emp_a_analytic["on_leave"], 2)

            abs_recs = get_absent_records(
                date_from="2026-06-01", date_to="2026-06-30", employee_id=self.emp_a.id
            )
            self.assertEqual(sum(1 for r in abs_recs if r.status == "absent"), 3)
            self.assertEqual(sum(1 for r in abs_recs if r.status == "on_leave"), 2)

            list_resp = self.client.get(
                reverse("admin_panel:attendance_list"),
                {"date_from": "2026-06-01", "date_to": "2026-06-30", "employee": str(self.emp_a.id)},
            )
            self.assertEqual(list_resp.status_code, 200)
            self.assertEqual(list_resp.context["total_present"], 20)
            self.assertEqual(list_resp.context["total_late"], 2)
            self.assertEqual(list_resp.context["total_absent"], 3)
            self.assertEqual(list_resp.context["total_on_leave"], 2)
