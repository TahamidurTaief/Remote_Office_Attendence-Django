import decimal
from datetime import date, datetime, time, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.attendance.models import (
    Attendance,
    AttendanceCoverageRecord,
    AttendanceLocation,
    AttendancePolicy,
)
from apps.attendance.reporting_service import OptimizedSchedule, get_daily_report_data
from apps.branches.models import Branch, OfficeSchedule
from apps.employees.models import Department, Designation, Employee, EmployeeProfile, EmployeeStatus

User = get_user_model()
BD_TZ = ZoneInfo("Asia/Dhaka")
ALL_WEEKDAYS = [
    "saturday",
    "sunday",
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
]


class DailyReportRangeAndQueryCountTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch = Branch.objects.create(
            name="Perf HQ",
            latitude=decimal.Decimal("23.810300"),
            longitude=decimal.Decimal("90.412500"),
            radius_meters=200,
        )
        OfficeSchedule.objects.update_or_create(
            branch=cls.branch,
            defaults={
                "office_start_time": time(9, 0),
                "office_end_time": time(18, 0),
                "working_days": ALL_WEEKDAYS,
            },
        )
        AttendancePolicy.objects.create(branch=cls.branch)
        cls.dept = Department.objects.create(name="Eng", is_global=True)
        cls.desig = Designation.objects.create(name="Dev")
        cls.admin = User.objects.create_superuser(
            email="perf_adm@example.com", password="pass", role="admin"
        )

        cls.employees = []
        for idx in range(10):
            u = User.objects.create_user(
                email=f"perf_emp_{idx}@example.com", password="pass", role="staff"
            )
            m = Employee.objects.create(
                user=u,
                employee_number=f"EMP-PRF-{idx:02d}",
                first_name=f"Perf{idx}",
                last_name="Dev",
                phone=f"017550000{idx:02d}",
                branch=cls.branch,
                department=cls.dept,
                designation=cls.desig,
                joined_date=date(2026, 12, 1),
                status=EmployeeStatus.ACTIVE,
            )
            p = EmployeeProfile.objects.create(
                user=u,
                master_employee=m,
                employee_id=f"EMP-PRF-{idx:02d}",
                full_name=f"Perf{idx} Dev",
                phone=f"017550000{idx:02d}",
                branch=cls.branch,
                joined_date=date(2026, 12, 1),
                is_active=True,
            )
            cls.employees.append(p)

            # Seed attendance + location + coverage across dates
            d_present = date(2026, 12, 15)
            ci_dt = timezone.make_aware(datetime.combine(d_present, time(9, 5)), BD_TZ)
            att = Attendance.objects.create(
                employee=p,
                date=d_present,
                shift_date=d_present,
                attendance_type="check_in",
                type="office",
                status="on_time",
                check_in_time=ci_dt,
                check_out_time=ci_dt + timedelta(hours=8),
                total_hours=8.0,
            )
            AttendanceLocation.objects.create(
                attendance=att,
                event="check_in",
                latitude=decimal.Decimal("23.810300"),
                longitude=decimal.Decimal("90.412500"),
                address="HQ Gate",
                timestamp=ci_dt,
            )
            for day_num in range(15, 20):
                AttendanceCoverageRecord.objects.create(
                    employee=p,
                    date=date(2026, 12, day_num),
                    coverage_state="complete",
                    attestation_source="test",
                )

    def test_optimized_schedule_built_once_per_employee_not_days_times_employees(self):
        small_qs = EmployeeProfile.objects.filter(id__in=[e.id for e in self.employees[:3]])
        with patch(
            "apps.attendance.reporting_service.OptimizedSchedule",
            wraps=OptimizedSchedule,
        ) as sched_spy:
            result = get_daily_report_data(
                start_date=date(2026, 12, 15),
                end_date=date(2026, 12, 19),
                employee_queryset=small_qs,
            )

        self.assertEqual(len(result["rows"]), 15)
        self.assertEqual(sched_spy.call_count, 3)

    def test_query_count_constant_when_employee_count_grows(self):
        qs_2 = EmployeeProfile.objects.filter(id__in=[e.id for e in self.employees[:2]])
        qs_10 = EmployeeProfile.objects.filter(id__in=[e.id for e in self.employees[:10]])

        with CaptureQueriesContext(connection) as ctx_2:
            res_2 = get_daily_report_data(
                start_date=date(2026, 12, 15),
                end_date=date(2026, 12, 19),
                employee_queryset=qs_2,
            )
        with CaptureQueriesContext(connection) as ctx_10:
            res_10 = get_daily_report_data(
                start_date=date(2026, 12, 15),
                end_date=date(2026, 12, 19),
                employee_queryset=qs_10,
            )

        self.assertEqual(len(res_2["rows"]), 10)
        self.assertEqual(len(res_10["rows"]), 50)
        self.assertEqual(len(ctx_10), len(ctx_2))

    def test_daily_report_view_renders_date_column_and_date_grouping_with_cotton(self):
        self.client.force_login(self.admin)
        resp = self.client.get(
            reverse("admin_panel:reports_daily"),
            {
                "date_from": "2026-12-18",
                "date_to": "2026-12-19",
                "employee": str(self.employees[0].id),
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, 'class="ft-table"')
        self.assertContains(resp, 'class="ft-badge')
        self.assertContains(resp, "<th")
        self.assertContains(resp, ">Date</th>")
        self.assertContains(resp, 'data-date-group="2026-12-18"')
        self.assertContains(resp, 'data-date-group="2026-12-19"')
        self.assertContains(resp, "18 Dec 2026")
        self.assertContains(resp, "19 Dec 2026")
