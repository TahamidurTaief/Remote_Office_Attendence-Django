import csv
import io
from datetime import date, time
from decimal import Decimal
from unittest.mock import patch
from zoneinfo import ZoneInfo

import openpyxl
from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase
from django.utils import timezone

from apps.admin_panel import views as admin_views
from apps.admin_panel.analytics_service import get_attendance_analytics
from apps.admin_panel.views import (
    EmployeeReportView,
    ExportLeaveReportCSVView,
    ExportLeaveReportPDFView,
    MonthlyReportView,
    export_leave_monthly_xlsx,
    get_absent_records,
)
from apps.attendance import reporting_service, schedule_utils
from apps.attendance.models import Attendance
from apps.attendance.reporting_service import (
    calculate_employee_day,
    get_daily_report_data,
    get_monthly_report_data,
)
from apps.branches.models import Branch, Holiday, OfficeSchedule
from apps.employees.models import Department, Designation, Employee, EmployeeProfile
from apps.leave.models import LeaveRequest, LeaveType

User = get_user_model()
BD_TZ = ZoneInfo("Asia/Dhaka")


class HolidayAuthorityParityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch_sat = Branch.objects.create(
            name="Sat-Thu Branch", latitude=23.81, longitude=90.41, radius_meters=200
        )
        OfficeSchedule.objects.update_or_create(
            branch=cls.branch_sat,
            defaults={
                "office_start_time": time(9, 0),
                "office_end_time": time(18, 0),
                "working_days": ["saturday", "sunday", "monday", "tuesday", "wednesday", "thursday"],
            },
        )
        cls.branch_sun = Branch.objects.create(
            name="Sun-Thu Branch", latitude=23.82, longitude=90.42, radius_meters=200
        )
        OfficeSchedule.objects.update_or_create(
            branch=cls.branch_sun,
            defaults={
                "office_start_time": time(9, 0),
                "office_end_time": time(18, 0),
                "working_days": ["sunday", "monday", "tuesday", "wednesday", "thursday"],
            },
        )
        # Public holiday on 16 Dec 2026 (Wednesday) for branch_sat
        Holiday.objects.create(name="Victory Day", date=date(2026, 12, 16), branch=cls.branch_sat)

        cls.dept = Department.objects.create(name="Ops", is_global=True)
        cls.desig = Designation.objects.create(name="Analyst")
        cls.admin = User.objects.create_superuser(
            email="hol_parity_adm@example.com", password="pass", role="admin"
        )
        cls.factory = RequestFactory()

        u1 = User.objects.create_user(email="hol_u1@example.com", password="pass", role="staff")
        cls.m1 = Employee.objects.create(
            user=u1,
            employee_number="HOL-01",
            first_name="Fri",
            last_name="Off",
            phone="01760000001",
            branch=cls.branch_sat,
            department=cls.dept,
            designation=cls.desig,
            joined_date=date(2026, 1, 1),
            weekly_holiday_policy="Friday",
        )
        cls.p1 = EmployeeProfile.objects.create(
            user=u1,
            master_employee=cls.m1,
            employee_id="HOL-01",
            full_name="Fri Off",
            phone="01760000001",
            branch=cls.branch_sat,
            is_active=True,
            joined_date=date(2026, 1, 1),
        )

        u2 = User.objects.create_user(email="hol_u2@example.com", password="pass", role="staff")
        cls.m2 = Employee.objects.create(
            user=u2,
            employee_number="HOL-02",
            first_name="Sun",
            last_name="Branch",
            phone="01760000002",
            branch=cls.branch_sun,
            department=cls.dept,
            designation=cls.desig,
            joined_date=date(2026, 1, 1),
            weekly_holiday_policy="",
        )
        cls.p2 = EmployeeProfile.objects.create(
            user=u2,
            master_employee=cls.m2,
            employee_id="HOL-02",
            full_name="Sun Branch",
            phone="01760000002",
            branch=cls.branch_sun,
            is_active=True,
            joined_date=date(2026, 1, 1),
        )

    def test_duplicate_working_day_helpers_removed(self):
        self.assertFalse(hasattr(admin_views, "_get_working_day_set"))
        self.assertFalse(hasattr(admin_views, "_get_working_days"))
        self.assertFalse(hasattr(reporting_service, "_get_working_day_set"))
        self.assertFalse(hasattr(reporting_service, "_get_working_days"))
        self.assertFalse(hasattr(schedule_utils, "get_working_day_set"))
        self.assertFalse(hasattr(schedule_utils, "get_monthly_working_days"))

    def test_friday_and_16_dec_agree_across_daily_monthly_absent_dashboard_and_leave_exports(self):
        # 2026-12-16 = Wednesday (16 Dec branch holiday), 2026-12-18 = Friday (weekly holiday),
        # 2026-12-17 = Thursday (working day)
        hol_16 = date(2026, 12, 16)
        fri_18 = date(2026, 12, 18)
        thu_17 = date(2026, 12, 17)

        # Employee without leave in same branch, to verify Dec 16 & Dec 18 holiday status
        u3 = User.objects.create_user(email="hol_u3@example.com", password="pass", role="staff")
        m3 = Employee.objects.create(
            user=u3, employee_number="HOL-03", first_name="No", last_name="Leave",
            phone="01760000003", branch=self.branch_sat, department=self.dept, designation=self.desig,
            joined_date=date(2026, 1, 1), weekly_holiday_policy="Friday",
        )
        p3 = EmployeeProfile.objects.create(
            user=u3, master_employee=m3, employee_id="HOL-03", full_name="No Leave",
            phone="01760000003", branch=self.branch_sat, is_active=True, joined_date=date(2026, 1, 1),
        )

        frozen = timezone.make_aware(
            timezone.datetime(2026, 12, 20, 12, 0, 0), BD_TZ
        )
        with patch("django.utils.timezone.now", return_value=frozen):
            # 1. Daily report for Dec 16 & Dec 18 -> Holiday, never Absent
            d16 = get_daily_report_data(report_date=hol_16, employee_id=p3.id)["rows"][0]
            d18 = get_daily_report_data(report_date=fri_18, employee_id=p3.id)["rows"][0]
            self.assertEqual(d16["status"], "holiday")
            self.assertEqual(d18["status"], "holiday")

            # 2. get_absent_records -> empty on Dec 16 and Dec 18
            self.assertEqual(get_absent_records(date_from=hol_16, date_to=hol_16, employee_id=p3.id), [])
            self.assertEqual(get_absent_records(date_from=fri_18, date_to=fri_18, employee_id=p3.id), [])

            # 3. Monthly report -> same holiday status on Dec 16 and Dec 18, working_days = 26
            # Dec 2026: 31 days - 4 Fridays (4, 11, 18, 25) - 1 (Dec 16) = 26
            monthly = get_monthly_report_data(2026, 12, employee_id=p3.id)
            m_row = monthly["rows"][0]
            self.assertEqual(m_row["day_calcs"][hol_16]["status"], "holiday")
            self.assertEqual(m_row["day_calcs"][fri_18]["status"], "holiday")
            self.assertEqual(monthly["working_days"], 26)

            # 4. Dashboard analytics on Dec 16 and Dec 18 -> 0 absent and 0 eligible working days (both holidays)
            for hol_d in (hol_16, fri_18):
                analytics_hol = get_attendance_analytics(
                    self.admin,
                    {
                        "range": "custom",
                        "start_date": hol_d.isoformat(),
                        "end_date": hol_d.isoformat(),
                        "branch": str(self.branch_sat.id),
                    },
                )
                self.assertEqual(analytics_hol["analytics_summary"]["total_absent"], 0)
                self.assertEqual(analytics_hol["analytics_summary"]["eligible_working_days"], 0)

            # 5. Leave spanning Dec 15..Dec 18 (Tue, Wed 16-Dec holiday, Thu working, Fri holiday) -> 2 working days
            lt = LeaveType.objects.create(name="AnnualHol", default_days_per_year=15)
            LeaveRequest.objects.create(
                employee=self.p1,
                leave_type=lt,
                start_date=date(2026, 12, 15),
                end_date=date(2026, 12, 18),
                reason="Dec trip",
                status="approved",
            )

            # Leave CSV, PDF, and Monthly XLSX exports -> all count 2 working days (Tue 15 & Thu 17)
            req_csv = self.factory.get(f"/admin-panel/reports/leave/export/csv/?employee={self.p1.id}")
            req_csv.user = self.admin
            csv_resp = ExportLeaveReportCSVView.as_view()(req_csv)
            parsed = list(csv.reader(io.StringIO(csv_resp.content.decode("utf-8"))))
            self.assertEqual(parsed[1][7], "2")

            req_pdf = self.factory.get(f"/admin-panel/reports/leave/export/pdf/?employee={self.p1.id}")
            req_pdf.user = self.admin
            pdf_resp = ExportLeaveReportPDFView.as_view()(req_pdf)
            self.assertEqual(pdf_resp.status_code, 200)

            req_xlsx = self.factory.get(
                f"/admin-panel/reports/leave/export/monthly-xlsx/?year=2026&month=12&employee={self.p1.id}"
            )
            req_xlsx.user = self.admin
            xlsx_resp = export_leave_monthly_xlsx(req_xlsx)
            wb = openpyxl.load_workbook(io.BytesIO(xlsx_resp.content))
            ws = wb.active
            # Row 4: [SN, Name, Emp ID, Branch, AnnualHol, Approved Days, Pending]
            self.assertEqual(ws.cell(row=4, column=5).value, 2)
            self.assertEqual(ws.cell(row=4, column=6).value, 2)

    def test_employee_report_weekday_headers_and_calendar_cells_use_same_authority(self):
        # Employee overrides branch Sat-Thu to Sunday off (working Mon..Sat including Friday!)
        self.m1.weekly_holiday_policy = "Sunday"
        self.m1.save(update_fields=["weekly_holiday_policy"])
        self.addCleanup(lambda: Employee.objects.filter(pk=self.m1.pk).update(weekly_holiday_policy="Friday"))

        req = self.factory.get("/admin-panel/reports/employee/?year=2026&month=12")
        req.user = self.admin
        resp = EmployeeReportView.as_view()(req, pk=self.p1.id)
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        # Working days card lists Mon..Sat (Friday is working, Sunday is not)
        self.assertIn("Monday, Tuesday, Wednesday, Thursday, Friday, Saturday", html)

        # Verify context directly via view logic: calendar cells for Sundays have is_weekend=True, Fridays False
        monthly = get_monthly_report_data(2026, 12, employee_id=self.p1.id)
        day_calcs = monthly["rows"][0]["day_calcs"]
        self.assertTrue(day_calcs[date(2026, 12, 6)]["is_holiday"])   # Sunday
        self.assertFalse(day_calcs[date(2026, 12, 4)]["is_holiday"])  # Friday

    def test_monthly_working_days_kpi_branch_filter_vs_varies_without_branch_filter(self):
        # Branch sat (p1): 26 working days in Dec 2026; Branch sun (p2): 23 working days in Dec 2026
        frozen = timezone.make_aware(timezone.datetime(2026, 12, 20, 12, 0, 0), BD_TZ)
        with patch("django.utils.timezone.now", return_value=frozen):
            branch_filtered = get_monthly_report_data(2026, 12, branch_id=self.branch_sat.id)
            self.assertEqual(branch_filtered["working_days"], 26)
            self.assertFalse(branch_filtered["working_days_varies"])

            unfiltered = get_monthly_report_data(2026, 12)
            self.assertEqual(unfiltered["working_days"], "Varies")
            self.assertTrue(unfiltered["working_days_varies"])
            self.assertEqual(unfiltered["working_days_avg"], 24.5)
            self.assertEqual(unfiltered["working_days_label"], "Avg 24.5 (23-26 days)")

            req = self.factory.get("/admin-panel/reports/monthly/?year=2026&month=12")
            req.user = self.admin
            resp = MonthlyReportView.as_view()(req)
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, "Varies")
            self.assertContains(resp, "Avg 24.5 (23-26 days)")

    def test_holiday_attendance_skips_late_and_leave_skips_holiday_and_not_joined_badge(self):
        # 1. Friday (2026-12-18) 10:30 AM check-in -> "Worked on Holiday", late_count == 0
        fri = date(2026, 12, 18)
        ci_dt = timezone.make_aware(timezone.datetime(2026, 12, 18, 10, 30, 0), BD_TZ)
        co_dt = timezone.make_aware(timezone.datetime(2026, 12, 18, 17, 0, 0), BD_TZ)
        Attendance.objects.create(
            employee=self.p1,
            date=fri,
            attendance_type="check_in",
            type="office",
            status="holiday_attendance",
            check_in_time=ci_dt,
            check_out_time=co_dt,
            total_hours=Decimal("6.50"),
        )
        frozen = timezone.make_aware(timezone.datetime(2026, 12, 20, 12, 0, 0), BD_TZ)
        with patch("django.utils.timezone.now", return_value=frozen):
            daily_fri = get_daily_report_data(report_date=fri, employee_id=self.p1.id)["rows"][0]
            self.assertEqual(daily_fri["status_display"], "Worked on Holiday")
            self.assertFalse(daily_fri["is_late"])

            monthly_fri = get_monthly_report_data(2026, 12, employee_id=self.p1.id)["rows"][0]
            self.assertEqual(monthly_fri["late"], 0)
            self.assertEqual(monthly_fri["day_calcs"][fri]["status_display"], "Worked on Holiday")
            self.assertEqual(monthly_fri["day_calcs"][fri]["late_count"], 0)

        # 2. Thu-Sat (2026-12-17..2026-12-19) leave where Fri 18 is holiday -> leave count == 2, Friday == Holiday
        u_lv = User.objects.create_user(email="hol_lv@example.com", password="pass", role="staff")
        m_lv = Employee.objects.create(
            user=u_lv, employee_number="HOL-LV", first_name="Leave", last_name="Span",
            phone="01760000099", branch=self.branch_sat, department=self.dept, designation=self.desig,
            joined_date=date(2026, 12, 10), weekly_holiday_policy="Friday",
        )
        p_lv = EmployeeProfile.objects.create(
            user=u_lv, master_employee=m_lv, employee_id="HOL-LV", full_name="Leave Span",
            phone="01760000099", branch=self.branch_sat, is_active=True, joined_date=date(2026, 12, 10),
        )
        lt = LeaveType.objects.create(name="CasualSpan", default_days_per_year=10)
        lr = LeaveRequest.objects.create(
            employee=p_lv, leave_type=lt,
            start_date=date(2026, 12, 17), end_date=date(2026, 12, 19),
            reason="Thu-Sat", status="approved",
        )
        self.assertEqual(lr.number_of_days, Decimal("2.0"))

        with patch("django.utils.timezone.now", return_value=frozen):
            m_lv_row = get_monthly_report_data(2026, 12, employee_id=p_lv.id)["rows"][0]
            self.assertEqual(m_lv_row["on_leave"], 2)
            self.assertEqual(m_lv_row["day_calcs"][date(2026, 12, 17)]["status"], "on_leave")
            self.assertEqual(m_lv_row["day_calcs"][date(2026, 12, 18)]["status"], "holiday")
            self.assertEqual(m_lv_row["day_calcs"][date(2026, 12, 18)]["on_leave_count"], 0)
            self.assertEqual(m_lv_row["day_calcs"][date(2026, 12, 19)]["status"], "on_leave")

            # 3. Pre-joining date (2026-12-05 < joined_date 2026-12-10) -> "Not joined" + distinct color + legend
            pre_dc = m_lv_row["day_calcs"][date(2026, 12, 5)]
            self.assertEqual(pre_dc["status"], "not_employed")
            self.assertEqual(pre_dc["status_display"], "Not joined")
            self.assertEqual(pre_dc["calendar_color"], "not_joined")

            req_emp = self.factory.get("/admin-panel/reports/employee/?year=2026&month=12")
            req_emp.user = self.admin
            emp_html = EmployeeReportView.as_view()(req_emp, pk=p_lv.id).content.decode("utf-8")
            self.assertIn("Not joined", emp_html)
            self.assertIn("border-indigo-300", emp_html)
            self.assertIn("ft-badge", emp_html)
