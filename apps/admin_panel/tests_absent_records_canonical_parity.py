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
from apps.attendance.models import AttendanceCoverageRecord, AttendancePolicy
from apps.attendance.reporting_service import (
    get_daily_report_data,
    get_monthly_report_data,
    resolve_employee_day_evidence,
)
from apps.branches.models import Branch, OfficeSchedule
from apps.employees.models import Department, Designation, Employee, EmployeeProfile, EmployeeStatus
from apps.leave.models import LeaveRequest, LeaveType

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


class AbsentRecordsCanonicalParityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch_old = Branch.objects.create(
            name="Old Branch",
            latitude=decimal.Decimal("23.810300"),
            longitude=decimal.Decimal("90.412500"),
            radius_meters=200,
        )
        cls.branch_new = Branch.objects.create(
            name="Canonical Branch",
            latitude=decimal.Decimal("23.820300"),
            longitude=decimal.Decimal("90.422500"),
            radius_meters=200,
        )
        for b in (cls.branch_old, cls.branch_new):
            OfficeSchedule.objects.update_or_create(
                branch=b,
                defaults={
                    "office_start_time": time(9, 0),
                    "office_end_time": time(18, 0),
                    "working_days": ALL_WEEKDAYS,
                },
            )
            AttendancePolicy.objects.create(branch=b)

        cls.dept = Department.objects.create(name="Field Ops", is_global=True)
        cls.desig = Designation.objects.create(name="Officer")
        cls.admin = User.objects.create_superuser(
            email="abs_parity_admin@example.com", password="pass", role="admin"
        )
        cls.staff_user = User.objects.create_user(
            email="abs_parity_staff@example.com", password="pass", role="staff"
        )
        # master_employee.branch = branch_new (canonical); stale EmployeeProfile.branch = branch_old
        cls.master = Employee.objects.create(
            user=cls.staff_user,
            employee_number="EMP-PAR-01",
            first_name="Canonical",
            last_name="Worker",
            phone="01770000001",
            branch=cls.branch_new,
            department=cls.dept,
            designation=cls.desig,
            joined_date=date(2026, 12, 1),
            status=EmployeeStatus.ACTIVE,
        )
        cls.emp = EmployeeProfile.objects.create(
            user=cls.staff_user,
            master_employee=cls.master,
            employee_id="EMP-PAR-01",
            full_name="Canonical Worker",
            branch=cls.branch_old,
            joined_date=date(2026, 12, 1),
            is_active=True,
        )

    def test_before_shift_start_and_pending_shift_not_marked_absent(self):
        today = date(2026, 12, 20)
        AttendanceCoverageRecord.objects.create(
            employee=self.emp,
            date=today,
            coverage_state="complete",
            attestation_source="test",
        )
        self.client.force_login(self.admin)

        for hour in (8, 14):  # 08:00 AM (pre-shift) and 14:00 (mid-shift)
            frozen_now = datetime(2026, 12, 20, hour, 0, tzinfo=BD_TZ)
            with patch("django.utils.timezone.now", return_value=frozen_now):
                self.assertEqual(
                    get_absent_records(date_from=today, date_to=today, employee_id=self.emp.id),
                    [],
                )
                daily = get_daily_report_data(report_date=today, employee_id=self.emp.id)
                self.assertEqual(daily["absent"], 0)
                self.assertEqual(daily["rows"][0]["status"], "scheduled")
                self.assertEqual(daily["rows"][0]["status_display"], "Pending")

                hr = get_hr_dashboard_data(self.admin)
                self.assertEqual(hr["hr_absent_count"], 0)

                analytics = get_attendance_analytics(
                    self.admin,
                    {
                        "range": "custom",
                        "start_date": today.isoformat(),
                        "end_date": today.isoformat(),
                        "branch": str(self.branch_new.id),
                    },
                )
                self.assertEqual(analytics["analytics_summary"]["total_absent"], 0)

                list_resp = self.client.get(
                    reverse("admin_panel:attendance_list"),
                    {
                        "date_from": today.isoformat(),
                        "date_to": today.isoformat(),
                        "branch": str(self.branch_new.id),
                        "status": "absent",
                    },
                )
                self.assertEqual(list_resp.status_code, 200)
                self.assertEqual(list_resp.context["total_absent"], 0)
                self.assertEqual(len(list_resp.context["attendances"]), 0)

        # Fallback schedule with only office_start_time still pending before shift start
        class _StartOnlySchedule:
            office_start_time = time(9, 0)
            office_end_time = None

        pre_start = datetime(2026, 12, 20, 8, 30, tzinfo=BD_TZ)
        ev = resolve_employee_day_evidence(
            self.emp, today, [], schedule=_StartOnlySchedule(), today=today, now=pre_start
        )
        self.assertEqual(ev["schedule_state"], "pending_shift")

    def test_canonical_branch_filter_and_cross_surface_absent_parity(self):
        frozen_now = datetime(2026, 12, 20, 12, 0, tzinfo=BD_TZ)
        target_day = date(2026, 12, 19)
        leave_day = date(2026, 12, 18)

        AttendanceCoverageRecord.objects.create(
            employee=self.emp,
            date=target_day,
            coverage_state="complete",
            attestation_source="test",
        )
        lt = LeaveType.objects.create(name="Casual", default_days_per_year=10)
        LeaveRequest.objects.create(
            employee=self.emp,
            leave_type=lt,
            start_date=leave_day,
            end_date=leave_day,
            status="approved",
        )

        self.client.force_login(self.admin)
        with patch("django.utils.timezone.now", return_value=frozen_now):
            # Canonical branch (branch_new) returns 1 absent on target_day; stale branch_old returns 0
            canon_absent = get_absent_records(
                date_from=target_day, date_to=target_day, branch_id=self.branch_new.id
            )
            stale_absent = get_absent_records(
                date_from=target_day, date_to=target_day, branch_id=self.branch_old.id
            )
            self.assertEqual(len(canon_absent), 1)
            self.assertEqual(canon_absent[0].status, "absent")
            self.assertEqual(stale_absent, [])

            # Approved leave day maps cleanly to on_leave with LeaveType note
            leave_recs = get_absent_records(
                date_from=leave_day, date_to=leave_day, branch_id=self.branch_new.id
            )
            self.assertEqual(len(leave_recs), 1)
            self.assertEqual(leave_recs[0].status, "on_leave")
            self.assertIn("Casual", leave_recs[0].note)

            # Daily report parity
            daily_canon = get_daily_report_data(report_date=target_day, branch_id=self.branch_new.id)
            daily_stale = get_daily_report_data(report_date=target_day, branch_id=self.branch_old.id)
            self.assertEqual(daily_canon["absent"], 1)
            self.assertEqual(daily_stale["absent"], 0)

            # Monthly report parity
            monthly_canon = get_monthly_report_data(2026, 12, branch_id=self.branch_new.id)
            monthly_stale = get_monthly_report_data(2026, 12, branch_id=self.branch_old.id)
            self.assertEqual(len(monthly_canon["rows"]), 1)
            self.assertEqual(monthly_canon["rows"][0]["absent"], 1)
            self.assertEqual(len(monthly_stale["rows"]), 0)

            # Analytics dashboard parity
            analytics_canon = get_attendance_analytics(
                self.admin,
                {
                    "range": "custom",
                    "start_date": target_day.isoformat(),
                    "end_date": target_day.isoformat(),
                    "branch": str(self.branch_new.id),
                },
            )
            analytics_stale = get_attendance_analytics(
                self.admin,
                {
                    "range": "custom",
                    "start_date": target_day.isoformat(),
                    "end_date": target_day.isoformat(),
                    "branch": str(self.branch_old.id),
                },
            )
            self.assertEqual(analytics_canon["analytics_summary"]["total_absent"], 1)
            self.assertEqual(analytics_stale["analytics_summary"]["total_absent"], 0)

            # Attendance list view & Excel export parity
            list_canon = self.client.get(
                reverse("admin_panel:attendance_list"),
                {
                    "date_from": target_day.isoformat(),
                    "date_to": target_day.isoformat(),
                    "branch": str(self.branch_new.id),
                    "status": "absent",
                },
            )
            list_stale = self.client.get(
                reverse("admin_panel:attendance_list"),
                {
                    "date_from": target_day.isoformat(),
                    "date_to": target_day.isoformat(),
                    "branch": str(self.branch_old.id),
                    "status": "absent",
                },
            )
            self.assertEqual(list_canon.context["total_absent"], 1)
            self.assertEqual(len(list_canon.context["attendances"]), 1)
            self.assertEqual(list_stale.context["total_absent"], 0)
            self.assertEqual(len(list_stale.context["attendances"]), 0)

            export_canon = self.client.get(
                reverse("admin_panel:export_attendance"),
                {
                    "date_from": target_day.isoformat(),
                    "date_to": target_day.isoformat(),
                    "branch": str(self.branch_new.id),
                    "status": "absent",
                    "format": "xlsx",
                },
            )
            self.assertEqual(export_canon.status_code, 200)
            wb = openpyxl.load_workbook(io.BytesIO(export_canon.content))
            ws = wb.active
            data_rows = [
                row for row in ws.iter_rows(min_row=5, values_only=True) if any(row)
            ]
            self.assertTrue(any("EMP-PAR-01" in str(c) for r in data_rows for c in r))
