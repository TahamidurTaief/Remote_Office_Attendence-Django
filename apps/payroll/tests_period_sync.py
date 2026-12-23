from datetime import date, datetime, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from fieldtrack.testing import migrate_to_latest
from apps.attendance.models import Attendance, AttendanceCoverageRecord, OvertimeRequest
from apps.branches.models import Branch, OfficeSchedule
from apps.employees.models import Department, Designation, Employee, EmployeeProfile, EmployeeStatus, EmploymentHistory
from apps.leave.models import LeaveRequest, LeaveType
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

User = get_user_model()


class PayrollPeriodSyncTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_superuser(email="period_sync_adm@example.com", password="pass")
        cls.branch = Branch.objects.create(name="Pay Branch", latitude=23.81, longitude=90.41, radius_meters=200)
        OfficeSchedule.objects.update_or_create(
            branch=cls.branch,
            defaults={
                "office_start_time": datetime.strptime("09:00", "%H:%M").time(),
                "office_end_time": datetime.strptime("18:00", "%H:%M").time(),
                "late_after_minutes": 15,
                "working_days": ["saturday", "sunday", "monday", "tuesday", "wednesday", "thursday"],
            },
        )
        cls.dept = Department.objects.create(name="Finance")
        cls.desig = Designation.objects.create(name="Exec")
        cls.comp = SalaryComponent.objects.create(
            name="Basic", code="PAY_BASIC", type=SalaryComponentType.EARNING, value_type=SalaryComponentValueType.FIXED, value=Decimal("30000.00")
        )
        cls.struct = SalaryStructure.objects.create(name="PayStd")
        SalaryStructureComponent.objects.create(
            salary_structure=cls.struct, salary_component=cls.comp, value_type=SalaryComponentValueType.FIXED, value=Decimal("30000.00")
        )

    def _make_emp(self, code, joined_date):
        u = User.objects.create_user(email=f"{code.lower()}@example.com", password="pass", role="staff")
        m = Employee.objects.create(
            user=u,
            employee_number=code,
            first_name="Pay",
            last_name=code,
            department=self.dept,
            designation=self.desig,
            branch=self.branch,
            status=EmployeeStatus.ACTIVE,
            joined_date=joined_date,
            weekly_holiday_policy="",
        )
        p = EmployeeProfile.objects.create(
            user=u,
            master_employee=m,
            employee_id=code,
            full_name=f"Pay {code}",
            department="Finance",
            phone=f"015{abs(hash(code)) % 100000000:08d}",
            branch=self.branch,
            is_active=True,
            joined_date=joined_date,
        )
        EmployeeSalaryAssignment.objects.create(
            employee=m,
            salary_structure=self.struct,
            gross_salary=Decimal("30000.00"),
            payment_mode=PaymentMode.BANK,
            effective_from=joined_date,
        )
        return m, p

    def _attest_coverage(self, prof, start_date, end_date):
        d = start_date
        while d <= end_date:
            AttendanceCoverageRecord.objects.get_or_create(
                employee=prof, date=d, defaults={"coverage_state": "complete"}
            )
            d += timedelta(days=1)

    def test_1_partial_month_period_excludes_out_of_period_attendance_and_ot(self):
        today = timezone.localdate()
        # Use a fixed past 5-day window inside a single month
        p_end = today - timedelta(days=2)
        p_start = p_end - timedelta(days=4)
        outside_day = p_start - timedelta(days=3)
        if outside_day.weekday() == 4:
            outside_day -= timedelta(days=1)

        master, prof = self._make_emp("PAY-1", joined_date=outside_day - timedelta(days=10))
        # Attendance & OT outside payroll period must NOT be counted
        ci_out = timezone.make_aware(datetime.combine(outside_day, datetime.strptime("09:00", "%H:%M").time()))
        Attendance.objects.create(employee=prof, date=outside_day, attendance_type="check_in", type="office", status="on_time", check_in_time=ci_out, check_out_time=ci_out + timedelta(hours=8), total_hours=8.0)
        OvertimeRequest.objects.create(employee=prof, date=outside_day, ot_minutes=120, status="approved")

        # 1 present day inside period
        in_day = p_start
        if in_day.weekday() == 4:
            in_day += timedelta(days=1)
        ci_in = timezone.make_aware(datetime.combine(in_day, datetime.strptime("09:00", "%H:%M").time()))
        Attendance.objects.create(employee=prof, date=in_day, attendance_type="check_in", type="office", status="on_time", check_in_time=ci_in, check_out_time=ci_in + timedelta(hours=8), total_hours=8.0)

        self._attest_coverage(prof, p_start, p_end)
        run = PayrollRun.objects.create(name="Partial", period_start=p_start, period_end=p_end, status=PayrollRunStatus.DRAFT)
        calcs = PayrollService.sync_payroll_inputs(run, user=self.admin)
        c = next(x for x in calcs if x.employee_id == master.id)
        self.assertEqual(c.source_total_present_days, Decimal("1.00"))
        self.assertEqual(c.source_total_approved_ot_hours, Decimal("0.00"))

    def test_2_cross_month_leave_boundary(self):
        # Fixed cross-month period: 2026-10-29 (Thu) to 2026-11-02 (Mon)
        p_start = date(2026, 10, 29)
        p_end = date(2026, 11, 2)

        master, prof = self._make_emp("PAY-2", joined_date=date(2026, 10, 1))
        lt = LeaveType.objects.create(name="Unpaid", deduction_percent=Decimal("100.00"))
        # 3-day leave (Oct 27..Oct 29): only Oct 29 (Thu) overlaps [p_start, p_end]
        LeaveRequest.objects.create(employee=prof, leave_type=lt, start_date=date(2026, 10, 27), end_date=date(2026, 10, 29), number_of_days=Decimal("3.0"), reason="Trip", status="approved")

        self._attest_coverage(prof, p_start, p_end)
        run = PayrollRun.objects.create(name="CrossMonth", period_start=p_start, period_end=p_end, status=PayrollRunStatus.DRAFT)
        calcs = PayrollService.sync_payroll_inputs(run, user=self.admin)
        c = next(x for x in calcs if x.employee_id == master.id)
        self.assertEqual(c.source_total_approved_leave_days, Decimal("1.00"))

    def test_3_eligibility_and_invalid_period_rejection(self):
        today = timezone.localdate()
        p_end = today - timedelta(days=2)
        p_start = p_end - timedelta(days=4)

        # Invalid period rejected before mutation
        bad_run = PayrollRun.objects.create(name="Bad", period_start=p_end, period_end=p_start, status=PayrollRunStatus.DRAFT)
        with self.assertRaises(ValidationError):
            PayrollService.sync_payroll_inputs(bad_run, user=self.admin)

        # Exited before period_start -> 0 eligible days -> excluded
        master, _ = self._make_emp("PAY-3", joined_date=p_start - timedelta(days=20))
        EmploymentHistory.objects.create(
            employee=master, field_changed="status", old_value="Active", new_value="Resigned", effective_date=p_start - timedelta(days=5)
        )
        run = PayrollRun.objects.create(name="EmptyElig", period_start=p_start, period_end=p_end, status=PayrollRunStatus.DRAFT)
        calcs = PayrollService.sync_payroll_inputs(run, user=self.admin)
        self.assertFalse(any(c.employee_id == master.id for c in calcs))

    def test_4_idempotency_and_approved_only_ot_decimal(self):
        today = timezone.localdate()
        p_end = today - timedelta(days=2)
        p_start = p_end - timedelta(days=2)
        master, prof = self._make_emp("PAY-4", joined_date=p_start - timedelta(days=10))
        d = p_start if p_start.weekday() != 4 else p_start + timedelta(days=1)
        OvertimeRequest.objects.create(employee=prof, date=d, ot_minutes=90, status="approved")
        d2 = d + timedelta(days=1) if d < p_end else d - timedelta(days=1)
        OvertimeRequest.objects.create(employee=prof, date=d2, ot_minutes=60, status="pending")  # must be ignored

        self._attest_coverage(prof, p_start, p_end)
        run = PayrollRun.objects.create(name="Idem", period_start=p_start, period_end=p_end, status=PayrollRunStatus.DRAFT)
        c1 = next(c for c in PayrollService.sync_payroll_inputs(run, user=self.admin) if c.employee_id == master.id)
        c2 = next(c for c in PayrollService.sync_payroll_inputs(run, user=self.admin) if c.employee_id == master.id)
        self.assertEqual(EmployeePayrollCalculation.objects.filter(payroll_run=run, employee=master).count(), 1)
        self.assertEqual(c1.net_payable, c2.net_payable)
        self.assertEqual(c2.source_total_approved_ot_hours, Decimal("1.50"))

    def test_5_locked_guard_and_bounded_queries(self):
        today = timezone.localdate()
        p_end = today - timedelta(days=2)
        p_start = p_end - timedelta(days=3)
        _, prof5 = self._make_emp("PAY-5", joined_date=p_start - timedelta(days=10))
        self._attest_coverage(prof5, p_start, p_end)

        run = PayrollRun.objects.create(name="Lock", period_start=p_start, period_end=p_end, status=PayrollRunStatus.DRAFT)
        with CaptureQueriesContext(connection) as ctx:
            PayrollService.sync_payroll_inputs(run, user=self.admin)
        self.assertLessEqual(len(ctx), 50)

        before_count = EmployeePayrollCalculation.objects.filter(payroll_run=run).count()
        run.status = PayrollRunStatus.APPROVED_LOCKED
        run.save()
        with self.assertRaises(ValidationError):
            PayrollService.sync_payroll_inputs(run, user=self.admin)
        self.assertEqual(EmployeePayrollCalculation.objects.filter(payroll_run=run).count(), before_count)


class PayrollLeaveWeightingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_superuser(email="lw_adm@example.com", password="pass")
        cls.branch = Branch.objects.create(name="LeaveWt Branch", latitude=23.81, longitude=90.41, radius_meters=200)
        OfficeSchedule.objects.update_or_create(
            branch=cls.branch,
            defaults={
                "office_start_time": datetime.strptime("09:00", "%H:%M").time(),
                "office_end_time": datetime.strptime("18:00", "%H:%M").time(),
                "late_after_minutes": 15,
                "working_days": ["saturday", "sunday", "monday", "tuesday", "wednesday", "thursday"],
            },
        )
        cls.dept = Department.objects.create(name="LeaveWtDept")
        cls.desig = Designation.objects.create(name="LeaveWtDesig")
        cls.comp = SalaryComponent.objects.create(
            name="Basic", code="LW_BASIC", type=SalaryComponentType.EARNING, value_type=SalaryComponentValueType.FIXED, value=Decimal("30000.00")
        )
        cls.struct = SalaryStructure.objects.create(name="LeaveWtStd")
        SalaryStructureComponent.objects.create(
            salary_structure=cls.struct, salary_component=cls.comp, value_type=SalaryComponentValueType.FIXED, value=Decimal("30000.00")
        )

    def _make_emp(self, code, joined_date):
        u = User.objects.create_user(email=f"{code.lower()}@example.com", password="pass", role="staff")
        m = Employee.objects.create(
            user=u,
            employee_number=code,
            first_name="Leave",
            last_name=code,
            department=self.dept,
            designation=self.desig,
            branch=self.branch,
            status=EmployeeStatus.ACTIVE,
            joined_date=joined_date,
            weekly_holiday_policy="",
        )
        p = EmployeeProfile.objects.create(
            user=u,
            master_employee=m,
            employee_id=code,
            full_name=f"Leave {code}",
            department="LeaveWtDept",
            phone=f"014{abs(hash(code)) % 100000000:08d}",
            branch=self.branch,
            is_active=True,
            joined_date=joined_date,
        )
        EmployeeSalaryAssignment.objects.create(
            employee=m,
            salary_structure=self.struct,
            gross_salary=Decimal("30000.00"),
            payment_mode=PaymentMode.BANK,
            effective_from=joined_date,
        )
        return m, p

    def _attest_coverage(self, prof, start_date, end_date):
        d = start_date
        while d <= end_date:
            AttendanceCoverageRecord.objects.get_or_create(
                employee=prof, date=d, defaults={"coverage_state": "complete"}
            )
            d += timedelta(days=1)

    def _two_past_workdays(self):
        # Fixed past working days: Mon 2026-11-16 and Tue 2026-11-17
        return date(2026, 11, 16), date(2026, 11, 17)

    def test_1_half_day_and_full_plus_half_day_leave_weights_and_deduction(self):
        d1, d2 = self._two_past_workdays()
        m1, p1 = self._make_emp("LW-1", joined_date=d1 - timedelta(days=5))
        m2, p2 = self._make_emp("LW-2", joined_date=d1 - timedelta(days=5))
        lt_unpaid = LeaveType.objects.create(name="UnpaidHalf", deduction_percent=Decimal("100.00"))

        lr1 = LeaveRequest.objects.create(employee=p1, leave_type=lt_unpaid, start_date=d1, end_date=d1, number_of_days=Decimal("0.5"), reason="Half", status="approved")
        LeaveRequest.objects.filter(pk=lr1.pk).update(number_of_days=Decimal("0.5"))
        ci2 = timezone.make_aware(datetime.combine(d2, datetime.strptime("09:00", "%H:%M").time()))
        Attendance.objects.create(employee=p1, date=d2, attendance_type="check_in", type="office", status="on_time", check_in_time=ci2, check_out_time=ci2 + timedelta(hours=8), total_hours=8.0)

        LeaveRequest.objects.create(employee=p2, leave_type=lt_unpaid, start_date=d1, end_date=d1, number_of_days=Decimal("1.0"), reason="Full", status="approved")
        lr2_half = LeaveRequest.objects.create(employee=p2, leave_type=lt_unpaid, start_date=d2, end_date=d2, number_of_days=Decimal("0.5"), reason="Half", status="approved")
        LeaveRequest.objects.filter(pk=lr2_half.pk).update(number_of_days=Decimal("0.5"))

        run = PayrollRun.objects.create(name="HalfWtRun", period_start=d1, period_end=d2, status=PayrollRunStatus.DRAFT)
        calcs = PayrollService.sync_payroll_inputs(run, user=self.admin)
        c1 = next(c for c in calcs if c.employee_id == m1.id)
        c2 = next(c for c in calcs if c.employee_id == m2.id)

        self.assertEqual(c1.source_total_approved_leave_days, Decimal("0.50"))
        self.assertEqual(c1.unpaid_absent_days, Decimal("0.50"))
        self.assertEqual(c1.absence_deduction, Decimal("500.00"))

        self.assertEqual(c2.source_total_approved_leave_days, Decimal("1.50"))
        self.assertEqual(c2.unpaid_absent_days, Decimal("1.50"))
        self.assertEqual(c2.absence_deduction, Decimal("1500.00"))

    def test_2_half_day_outside_period_excluded(self):
        d1, d2 = self._two_past_workdays()
        outside = d1 - timedelta(days=2)
        if outside.weekday() == 4:
            outside -= timedelta(days=1)
        master, prof = self._make_emp("LW-3", joined_date=outside - timedelta(days=5))
        lt = LeaveType.objects.create(name="PaidHalf", deduction_percent=Decimal("100.00"))
        lr_out = LeaveRequest.objects.create(employee=prof, leave_type=lt, start_date=outside, end_date=outside, number_of_days=Decimal("0.5"), reason="Out", status="approved")
        LeaveRequest.objects.filter(pk=lr_out.pk).update(number_of_days=Decimal("0.5"))

        self._attest_coverage(prof, d2, d2)
        run = PayrollRun.objects.create(name="OutHalfRun", period_start=d2, period_end=d2, status=PayrollRunStatus.DRAFT)
        calcs = PayrollService.sync_payroll_inputs(run, user=self.admin)
        c = next(x for x in calcs if x.employee_id == master.id)
        self.assertEqual(c.source_total_approved_leave_days, Decimal("0.00"))
        self.assertEqual(c.absence_deduction, Decimal("1000.00"))  # Only d2 absent (30000/30), 0 from outside half-day

    def test_3_attendance_conflict_excludes_half_day_leave_weight(self):
        _, d2 = self._two_past_workdays()
        master, prof = self._make_emp("LW-4", joined_date=d2 - timedelta(days=5))
        lt_unpaid = LeaveType.objects.create(name="ConflictHalf", deduction_percent=Decimal("100.00"))
        LeaveRequest.objects.create(employee=prof, leave_type=lt_unpaid, start_date=d2, end_date=d2, number_of_days=Decimal("0.5"), reason="Half", status="approved")
        ci = timezone.make_aware(datetime.combine(d2, datetime.strptime("09:00", "%H:%M").time()))
        Attendance.objects.create(employee=prof, date=d2, attendance_type="check_in", type="office", status="on_time", check_in_time=ci, check_out_time=ci + timedelta(hours=8), total_hours=8.0)

        run = PayrollRun.objects.create(name="ConflictHalfRun", period_start=d2, period_end=d2, status=PayrollRunStatus.DRAFT)
        calcs = PayrollService.sync_payroll_inputs(run, user=self.admin)
        c = next(x for x in calcs if x.employee_id == master.id)
        self.assertEqual(c.source_total_present_days, Decimal("1.00"))
        self.assertEqual(c.source_total_approved_leave_days, Decimal("0.00"))
        self.assertEqual(c.unpaid_absent_days, Decimal("0.00"))

    def test_4_overlapping_approved_leaves_rejected_atomically(self):
        _, d2 = self._two_past_workdays()
        master, prof = self._make_emp("LW-5", joined_date=d2 - timedelta(days=5))
        lt = LeaveType.objects.create(name="OverlapLt", deduction_percent=Decimal("0.00"))
        LeaveRequest.objects.create(employee=prof, leave_type=lt, start_date=d2, end_date=d2, number_of_days=Decimal("0.5"), reason="First", status="approved")

        run = PayrollRun.objects.create(name="OverlapRun", period_start=d2, period_end=d2, status=PayrollRunStatus.DRAFT)
        PayrollService.sync_payroll_inputs(run, user=self.admin)
        existing_count = EmployeePayrollCalculation.objects.filter(payroll_run=run).count()

        LeaveRequest.objects.create(employee=prof, leave_type=lt, start_date=d2, end_date=d2, number_of_days=Decimal("0.5"), reason="Second", status="approved")
        calcs = PayrollService.sync_payroll_inputs(run, user=self.admin)
        run.refresh_from_db()
        self.assertEqual(len(calcs), 0)
        self.assertEqual(EmployeePayrollCalculation.objects.filter(payroll_run=run).count(), 0)
        skipped = (run.sync_summary or {}).get("skipped_employees", [])
        self.assertEqual(len(skipped), 1)
        self.assertEqual(skipped[0]["employee_number"], "LW-5")
        self.assertEqual(skipped[0]["reason"], "overlapping leave")


class PayrollSkipBrokenEmployeesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch = Branch.objects.create(name="Skip Branch", latitude=23.81, longitude=90.41, radius_meters=200)
        OfficeSchedule.objects.update_or_create(
            branch=cls.branch,
            defaults={
                "office_start_time": datetime.strptime("09:00", "%H:%M").time(),
                "office_end_time": datetime.strptime("18:00", "%H:%M").time(),
                "late_after_minutes": 15,
                "working_days": ["saturday", "sunday", "monday", "tuesday", "wednesday", "thursday"],
            },
        )
        cls.dept = Department.objects.create(name="SkipDept")
        cls.desig = Designation.objects.create(name="SkipDesig")
        cls.comp = SalaryComponent.objects.create(
            name="Basic", code="SK_BASIC", type=SalaryComponentType.EARNING, value_type=SalaryComponentValueType.FIXED, value=Decimal("30000.00")
        )
        cls.struct = SalaryStructure.objects.create(name="SkipStd")
        SalaryStructureComponent.objects.create(
            salary_structure=cls.struct, salary_component=cls.comp, value_type=SalaryComponentValueType.FIXED, value=Decimal("30000.00")
        )
        cls.admin = User.objects.create_superuser(email="skipadmin@example.com", password="pass")

    def _make_emp(self, code, full_name, joined_date=date(2026, 10, 1)):
        u = User.objects.create_user(email=f"{code.lower()}@example.com", password="pass", role="staff")
        first, *rest = full_name.split(" ", 1)
        last = rest[0] if rest else ""
        m = Employee.objects.create(
            user=u,
            employee_number=code,
            first_name=first,
            last_name=last,
            department=self.dept,
            designation=self.desig,
            branch=self.branch,
            status=EmployeeStatus.ACTIVE,
            joined_date=joined_date,
            weekly_holiday_policy="",
        )
        p = EmployeeProfile.objects.create(
            user=u,
            master_employee=m,
            employee_id=code,
            full_name=full_name,
            department="SkipDept",
            phone=f"016{abs(hash(code)) % 100000000:08d}",
            branch=self.branch,
            is_active=True,
            joined_date=joined_date,
        )
        EmployeeSalaryAssignment.objects.create(
            employee=m,
            salary_structure=self.struct,
            gross_salary=Decimal("30000.00"),
            payment_mode=PaymentMode.BANK,
            effective_from=joined_date,
        )
        return m, p

    def _attest_coverage(self, prof, start_date, end_date):
        d = start_date
        while d <= end_date:
            AttendanceCoverageRecord.objects.get_or_create(
                employee=prof, date=d, defaults={"coverage_state": "complete"}
            )
            d += timedelta(days=1)

    def test_1_skip_one_bad_employee_calculates_others_and_prints_summary(self):
        p_start, p_end = date(2026, 11, 11), date(2026, 11, 12)
        m_clean, p_clean = self._make_emp("SK-1", "Karim Clean")
        m_bad, p_bad = self._make_emp("SK-2", "Rahim Missing")

        self._attest_coverage(p_clean, p_start, p_end)
        # Rahim has coverage on Nov 11, missing on Nov 12 -> history_unavailable on 12 Nov
        self._attest_coverage(p_bad, p_start, p_start)

        run = PayrollRun.objects.create(name="Skip One Run", period_start=p_start, period_end=p_end, status=PayrollRunStatus.DRAFT)
        calcs = PayrollService.sync_payroll_inputs(run, user=self.admin)
        run.refresh_from_db()

        self.assertEqual(len(calcs), 1)
        self.assertEqual(calcs[0].employee_id, m_clean.id)
        skipped = (run.sync_summary or {}).get("skipped_employees", [])
        self.assertEqual(len(skipped), 1)
        self.assertEqual(skipped[0]["name"], "Rahim Missing")
        self.assertEqual(skipped[0]["reason"], "history unavailable")
        self.assertEqual(skipped[0]["first_bad_date_display"], "12 Nov")

        summary = f"{len(calcs)} synced, {len(skipped)} skipped | {skipped[0]['name']}: {skipped[0]['summary']}"
        print(f"\n[SYNC SUMMARY EXAMPLE] {summary}")

    def test_2_all_employees_skipped_zero_synced_no_crash(self):
        p_start, p_end = date(2026, 11, 11), date(2026, 11, 12)
        self._make_emp("SK-ALL-1", "Bad One")
        self._make_emp("SK-ALL-2", "Bad Two")

        run = PayrollRun.objects.create(name="All Skip Run", period_start=p_start, period_end=p_end, status=PayrollRunStatus.DRAFT)
        self.client.force_login(self.admin)
        from django.urls import reverse
        resp = self.client.post(reverse("payroll:payroll_run_sync", kwargs={"pk": run.pk}), follow=True)
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "0 synced, 2 skipped")
        self.assertEqual(EmployeePayrollCalculation.objects.filter(payroll_run=run).count(), 0)

    def test_3_previously_calculated_employee_skipped_now_deleted_from_draft_and_bank_sheet(self):
        p_start, p_end = date(2026, 11, 11), date(2026, 11, 12)
        m_clean, p_clean = self._make_emp("SK-BANK-1", "Clean Emp")
        m_rahim, p_rahim = self._make_emp("SK-BANK-2", "Rahim Prev")
        self._attest_coverage(p_clean, p_start, p_end)
        self._attest_coverage(p_rahim, p_start, p_end)

        run = PayrollRun.objects.create(name="Bank Cleanse Run", period_start=p_start, period_end=p_end, status=PayrollRunStatus.DRAFT)
        PayrollService.sync_payroll_inputs(run, user=self.admin)
        self.assertEqual(EmployeePayrollCalculation.objects.filter(payroll_run=run, employee=m_rahim).count(), 1)

        # Now Rahim loses coverage for Nov 12 -> skipped on re-sync -> old DRAFT calc deleted
        AttendanceCoverageRecord.objects.filter(employee=p_rahim, date=p_end).delete()
        PayrollService.sync_payroll_inputs(run, user=self.admin)
        self.assertEqual(EmployeePayrollCalculation.objects.filter(payroll_run=run, employee=m_rahim).count(), 0)

        self.client.force_login(self.admin)
        from django.urls import reverse
        bank_resp = self.client.get(reverse("payroll:bank_report", kwargs={"pk": run.pk}))
        self.assertEqual(bank_resp.status_code, 200)
        self.assertNotContains(bank_resp, "Rahim Prev")
        self.assertContains(bank_resp, "Clean Emp")

    def test_4_approve_blocked_with_skipped_unless_note_written(self):
        p_start, p_end = date(2026, 11, 11), date(2026, 11, 12)
        _, p_clean = self._make_emp("SK-APP-1", "Clean Approvable")
        self._make_emp("SK-APP-2", "Skipped Emp")
        self._attest_coverage(p_clean, p_start, p_end)

        run = PayrollRun.objects.create(name="Approve Gate Run", period_start=p_start, period_end=p_end, status=PayrollRunStatus.DRAFT)
        PayrollService.sync_payroll_inputs(run, user=self.admin)
        PayrollService.transition_payroll_status(run, PayrollRunStatus.REVIEW, self.admin)

        with self.assertRaises(ValidationError):
            PayrollService.transition_payroll_status(run, PayrollRunStatus.APPROVED_LOCKED, self.admin, note="")

        PayrollService.transition_payroll_status(run, PayrollRunStatus.APPROVED_LOCKED, self.admin, note="Approved without skipped emp")
        run.refresh_from_db()
        self.assertEqual(run.status, PayrollRunStatus.APPROVED_LOCKED)

    def test_5_logs_warning_when_no_coverage_record_for_yesterday(self):
        p_start, p_end = date(2026, 11, 11), date(2026, 11, 12)
        _, p_clean = self._make_emp("SK-LOG-1", "Clean Logger")
        self._attest_coverage(p_clean, p_start, p_end)
        yesterday = timezone.localdate() - timedelta(days=1)
        AttendanceCoverageRecord.objects.filter(date=yesterday).delete()

        run = PayrollRun.objects.create(name="Warn Log Run", period_start=p_start, period_end=p_end, status=PayrollRunStatus.DRAFT)
        with self.assertLogs("apps.payroll.services", level="WARNING") as cm:
            PayrollService.sync_payroll_inputs(run, user=self.admin)
        self.assertTrue(any("AttendanceCoverageRecord" in msg for msg in cm.output))


class PayrollProrationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch = Branch.objects.create(name="Prorate Branch", latitude=23.81, longitude=90.41, radius_meters=200)
        OfficeSchedule.objects.update_or_create(
            branch=cls.branch,
            defaults={
                "office_start_time": datetime.strptime("09:00", "%H:%M").time(),
                "office_end_time": datetime.strptime("18:00", "%H:%M").time(),
                "late_after_minutes": 15,
                "working_days": ["saturday", "sunday", "monday", "tuesday", "wednesday", "thursday"],
            },
        )
        cls.dept = Department.objects.create(name="ProrateDept")
        cls.desig = Designation.objects.create(name="ProrateDesig")
        cls.comp = SalaryComponent.objects.create(
            name="Basic", code="PR_BASIC", type=SalaryComponentType.EARNING, value_type=SalaryComponentValueType.FIXED, value=Decimal("30000.00")
        )
        cls.struct = SalaryStructure.objects.create(name="ProrateStd")
        SalaryStructureComponent.objects.create(
            salary_structure=cls.struct, salary_component=cls.comp, value_type=SalaryComponentValueType.FIXED, value=Decimal("30000.00")
        )
        cls.admin = User.objects.create_superuser(email="prorateadmin@example.com", password="pass")

    def _make_emp(self, code, joined_date):
        u = User.objects.create_user(email=f"{code.lower()}@example.com", password="pass", role="staff")
        m = Employee.objects.create(
            user=u,
            employee_number=code,
            first_name="Prorate",
            last_name=code,
            department=self.dept,
            designation=self.desig,
            branch=self.branch,
            status=EmployeeStatus.ACTIVE,
            joined_date=joined_date,
            weekly_holiday_policy="",
        )
        p = EmployeeProfile.objects.create(
            user=u,
            master_employee=m,
            employee_id=code,
            full_name=f"Prorate {code}",
            department="ProrateDept",
            phone=f"013{abs(hash(code)) % 100000000:08d}",
            branch=self.branch,
            is_active=True,
            joined_date=joined_date,
        )
        EmployeeSalaryAssignment.objects.create(
            employee=m,
            salary_structure=self.struct,
            gross_salary=Decimal("30000.00"),
            payment_mode=PaymentMode.BANK,
            effective_from=joined_date,
        )
        return m, p

    def _attest_coverage(self, prof, start_date, end_date):
        d = start_date
        while d <= end_date:
            AttendanceCoverageRecord.objects.get_or_create(
                employee=prof, date=d, defaults={"coverage_state": "complete"}
            )
            d += timedelta(days=1)

    def _mark_present(self, prof, start_date, end_date):
        d = start_date
        while d <= end_date:
            if d.weekday() != 4:
                ci = timezone.make_aware(datetime.combine(d, datetime.strptime("09:00", "%H:%M").time()))
                Attendance.objects.create(
                    employee=prof, date=d, attendance_type="check_in", type="office",
                    status="on_time", check_in_time=ci, check_out_time=ci + timedelta(hours=8), total_hours=8.0,
                )
            d += timedelta(days=1)

    def test_1_joiner_nov_19_prorated_12_of_30_and_payslip_display(self):
        p_start, p_end = date(2026, 11, 1), date(2026, 11, 30)
        m, p = self._make_emp("PR-JOIN-19", joined_date=date(2026, 11, 19))
        self._attest_coverage(p, p_start, p_end)
        self._mark_present(p, date(2026, 11, 19), p_end)

        run = PayrollRun.objects.create(
            name="Nov Joiner", period_start=p_start, period_end=p_end, status=PayrollRunStatus.DRAFT,
            configuration_snapshot={"proration_method": "calendar_days"},
        )
        calcs = PayrollService.sync_payroll_inputs(run, user=self.admin)
        c = next(x for x in calcs if x.employee_id == m.id)

        self.assertEqual(c.total_earnings, Decimal("12000.00"))
        self.assertEqual(c.net_payable, Decimal("12000.00"))
        self.assertEqual(c.structure_snapshot["employed_days"], 12)
        self.assertEqual(c.structure_snapshot["policy_snapshot"]["proration_factor"], "0.4")

        self.client.force_login(self.admin)
        from django.urls import reverse
        resp = self.client.get(reverse("payroll:payslip_detail", kwargs={"pk": c.pk}))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Prorated: 12/30 days")

        print(f"\n[PRORATION EXAMPLE] gross={c.gross_salary}, employed_days={c.structure_snapshot['employed_days']}/30, prorated_earnings={c.total_earnings}")

    def test_2_leaver_resigned_nov_10_prorated_10_of_30(self):
        p_start, p_end = date(2026, 11, 1), date(2026, 11, 30)
        m, p = self._make_emp("PR-LEAVE-10", joined_date=date(2026, 1, 1))
        EmploymentHistory.objects.create(
            employee=m, field_changed="status", old_value="Active", new_value="Resigned", effective_date=date(2026, 11, 10)
        )
        self._attest_coverage(p, p_start, p_end)
        self._mark_present(p, p_start, date(2026, 11, 10))

        run = PayrollRun.objects.create(
            name="Nov Leaver", period_start=p_start, period_end=p_end, status=PayrollRunStatus.DRAFT,
            configuration_snapshot={"proration_method": "calendar_days"},
        )
        calcs = PayrollService.sync_payroll_inputs(run, user=self.admin)
        c = next(x for x in calcs if x.employee_id == m.id)
        self.assertEqual(c.structure_snapshot["employed_days"], 10)
        self.assertEqual(c.total_earnings, Decimal("10000.00"))

    def test_3_joined_and_resigned_same_month_5_to_20_nov_16_days(self):
        p_start, p_end = date(2026, 11, 1), date(2026, 11, 30)
        m, p = self._make_emp("PR-BOTH-16", joined_date=date(2026, 11, 5))
        EmploymentHistory.objects.create(
            employee=m, field_changed="status", old_value="Active", new_value="Resigned", effective_date=date(2026, 11, 20)
        )
        self._attest_coverage(p, p_start, p_end)
        self._mark_present(p, date(2026, 11, 5), date(2026, 11, 20))

        run = PayrollRun.objects.create(
            name="Nov Join+Leave", period_start=p_start, period_end=p_end, status=PayrollRunStatus.DRAFT,
            configuration_snapshot={"proration_method": "calendar_days"},
        )
        calcs = PayrollService.sync_payroll_inputs(run, user=self.admin)
        c = next(x for x in calcs if x.employee_id == m.id)
        self.assertEqual(c.structure_snapshot["employed_days"], 16)
        self.assertEqual(c.total_earnings, Decimal("16000.00"))

    def test_4_proration_none_gives_full_gross_and_absence_only_for_employed_days(self):
        p_start, p_end = date(2026, 11, 1), date(2026, 11, 30)
        m1, p1 = self._make_emp("PR-NONE-1", joined_date=date(2026, 11, 19))
        self._attest_coverage(p1, p_start, p_end)
        self._mark_present(p1, date(2026, 11, 19), p_end)

        run_none = PayrollRun.objects.create(
            name="Nov None", period_start=p_start, period_end=p_end, status=PayrollRunStatus.DRAFT,
            configuration_snapshot={"proration_method": "none"},
        )
        calcs_none = PayrollService.sync_payroll_inputs(run_none, user=self.admin)
        c_none = next(x for x in calcs_none if x.employee_id == m1.id)
        self.assertEqual(c_none.total_earnings, Decimal("30000.00"))
        self.assertEqual(c_none.absence_deduction, Decimal("0.00"))

        # With calendar_days proration and 1 absent day during employed period (21 Nov Saturday absent)
        run_none.delete()
        Attendance.objects.filter(employee=p1, date=date(2026, 11, 21)).delete()
        run_abs = PayrollRun.objects.create(
            name="Nov Prorate+Abs", period_start=p_start, period_end=p_end, status=PayrollRunStatus.DRAFT,
            configuration_snapshot={"proration_method": "calendar_days"},
        )
        calcs_abs = PayrollService.sync_payroll_inputs(run_abs, user=self.admin)
        c_abs = next(x for x in calcs_abs if x.employee_id == m1.id)
        self.assertEqual(c_abs.total_earnings, Decimal("12000.00"))
        self.assertEqual(c_abs.unpaid_absent_days, Decimal("1.00"))
        self.assertEqual(c_abs.absence_deduction, Decimal("1000.00"))
        self.assertEqual(c_abs.net_payable, Decimal("11000.00"))


class PayrollDuplicateRunTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_superuser(email="dupadmin@example.com", password="pass")

    def test_1_create_nov_2026_then_duplicate_blocked_with_link_and_dec_works(self):
        from django.urls import reverse
        self.client.force_login(self.admin)

        # Create Nov 2026 -> succeeds
        resp1 = self.client.post(reverse("payroll:payroll_run_create"), {"month": "11", "year": "2026"})
        self.assertEqual(resp1.status_code, 302)
        nov_run = PayrollRun.objects.get(period_start=date(2026, 11, 1), period_end=date(2026, 11, 30))

        # Create Nov 2026 again -> blocked, error + link, no new row
        resp2 = self.client.post(reverse("payroll:payroll_run_create"), {"month": "11", "year": "2026"}, follow=True)
        self.assertEqual(resp2.status_code, 200)
        self.assertEqual(PayrollRun.objects.filter(period_start=date(2026, 11, 1), period_end=date(2026, 11, 30)).count(), 1)
        self.assertContains(resp2, "November 2026 payroll already exists")
        self.assertContains(resp2, reverse("payroll:payroll_run_detail", kwargs={"pk": nov_run.pk}))

        print("\n[DUPLICATE RUN ERROR EXAMPLE] November 2026 payroll already exists")

        # Create Dec 2026 -> works
        resp3 = self.client.post(reverse("payroll:payroll_run_create"), {"month": "12", "year": "2026"})
        self.assertEqual(resp3.status_code, 302)
        self.assertTrue(PayrollRun.objects.filter(period_start=date(2026, 12, 1), period_end=date(2026, 12, 31)).exists())

    def test_2_reversed_draft_run_still_blocks_duplicate(self):
        from django.urls import reverse
        self.client.force_login(self.admin)
        run = PayrollRun.objects.create(
            name="Oct 2026 Payroll", period_start=date(2026, 10, 1), period_end=date(2026, 10, 31), status=PayrollRunStatus.REVIEW
        )
        # Reversed back to DRAFT
        run.status = PayrollRunStatus.DRAFT
        run.save()

        resp = self.client.post(reverse("payroll:payroll_run_create"), {"month": "10", "year": "2026"}, follow=True)
        self.assertContains(resp, "October 2026 payroll already exists")
        self.assertEqual(PayrollRun.objects.filter(period_start=date(2026, 10, 1), period_end=date(2026, 10, 31)).count(), 1)

    def test_3_concurrent_create_integrity_error_handled_gracefully(self):
        from unittest.mock import patch
        from django.db import IntegrityError
        from django.urls import reverse

        self.client.force_login(self.admin)
        existing = PayrollRun.objects.create(
            name="Sep 2026 Payroll", period_start=date(2026, 9, 1), period_end=date(2026, 9, 30), status=PayrollRunStatus.DRAFT
        )
        # Simulate race condition: pre-check returns None, then create raises IntegrityError
        with patch.object(PayrollRun.objects, "filter") as mock_filter, \
             patch.object(PayrollRun.objects, "create", side_effect=IntegrityError("UNIQUE constraint failed")):
            mock_filter.return_value.first.side_effect = [None, existing]
            resp = self.client.post(reverse("payroll:payroll_run_create"), {"month": "9", "year": "2026"}, follow=True)

        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "September 2026 payroll already exists")
        self.assertEqual(PayrollRun.objects.filter(period_start=date(2026, 9, 1), period_end=date(2026, 9, 30)).count(), 1)

    def test_4_migration_duplicate_check_aborts_with_list_and_no_data_loss(self):
        import importlib
        from types import SimpleNamespace
        from unittest.mock import MagicMock

        mig = importlib.import_module("apps.payroll.migrations.0008_payrollrun_unique_payroll_run_period")
        fake_run_1 = SimpleNamespace(id=101, name="Nov Run A", status="draft")
        fake_run_2 = SimpleNamespace(id=102, name="Nov Run B", status="review")

        mock_dupes = MagicMock()
        mock_dupes.exists.return_value = True
        mock_dupes.__iter__.return_value = iter([{"period_start": date(2026, 11, 1), "period_end": date(2026, 11, 30), "cnt": 2}])

        mock_model = MagicMock()
        mock_model.objects.values.return_value.annotate.return_value.filter.return_value = mock_dupes
        mock_model.objects.filter.return_value.order_by.return_value = [fake_run_1, fake_run_2]

        mock_apps = MagicMock()
        mock_apps.get_model.return_value = mock_model

        with self.assertRaises(RuntimeError) as cm:
            mig.check_duplicate_payroll_runs(mock_apps, None)

        msg = str(cm.exception)
        self.assertIn("2026-11-01..2026-11-30", msg)
        self.assertIn("#101 (Nov Run A)", msg)
        self.assertIn("#102 (Nov Run B)", msg)
        mock_model.objects.filter.return_value.delete.assert_not_called()


class PayrollStaleCleanupTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch = Branch.objects.create(name="Stale Branch", latitude=23.81, longitude=90.41, radius_meters=200)
        OfficeSchedule.objects.update_or_create(
            branch=cls.branch,
            defaults={
                "office_start_time": datetime.strptime("09:00", "%H:%M").time(),
                "office_end_time": datetime.strptime("18:00", "%H:%M").time(),
                "late_after_minutes": 15,
                "working_days": ["saturday", "sunday", "monday", "tuesday", "wednesday", "thursday"],
            },
        )
        cls.dept = Department.objects.create(name="StaleDept")
        cls.desig = Designation.objects.create(name="StaleDesig")
        cls.comp = SalaryComponent.objects.create(
            name="Basic", code="ST_BASIC", type=SalaryComponentType.EARNING, value_type=SalaryComponentValueType.FIXED, value=Decimal("30000.00")
        )
        cls.bonus_comp = SalaryComponent.objects.create(
            name="Bonus", code="ST_BONUS", type=SalaryComponentType.EARNING, value_type=SalaryComponentValueType.FIXED, value=Decimal("2000.00")
        )
        cls.struct = SalaryStructure.objects.create(name="StaleStd")
        SalaryStructureComponent.objects.create(
            salary_structure=cls.struct, salary_component=cls.comp, value_type=SalaryComponentValueType.FIXED, value=Decimal("30000.00")
        )
        cls.admin = User.objects.create_superuser(email="staleadmin@example.com", password="pass")

    def _make_emp(self, code, joined_date):
        u = User.objects.create_user(email=f"{code.lower()}@example.com", password="pass", role="staff")
        m = Employee.objects.create(
            user=u,
            employee_number=code,
            first_name="Stale",
            last_name=code,
            department=self.dept,
            designation=self.desig,
            branch=self.branch,
            status=EmployeeStatus.ACTIVE,
            joined_date=joined_date,
            weekly_holiday_policy="",
        )
        p = EmployeeProfile.objects.create(
            user=u,
            master_employee=m,
            employee_id=code,
            full_name=f"Stale {code}",
            department="StaleDept",
            phone=f"012{abs(hash(code)) % 100000000:08d}",
            branch=self.branch,
            is_active=True,
            joined_date=joined_date,
        )
        EmployeeSalaryAssignment.objects.create(
            employee=m,
            salary_structure=self.struct,
            gross_salary=Decimal("30000.00"),
            payment_mode=PaymentMode.BANK,
            effective_from=joined_date,
        )
        return m, p

    def _attest_coverage(self, prof, start_date, end_date):
        d = start_date
        while d <= end_date:
            AttendanceCoverageRecord.objects.get_or_create(
                employee=prof, date=d, defaults={"coverage_state": "complete"}
            )
            d += timedelta(days=1)

    def test_1_stale_employee_removed_with_audit_and_noop_resync_writes_no_audit(self):
        from apps.payroll.models import PayrollWorkflowAudit
        p_start, p_end = date(2026, 11, 11), date(2026, 11, 12)
        m1, p1 = self._make_emp("ST-1", joined_date=date(2026, 10, 1))
        m2, p2 = self._make_emp("ST-2", joined_date=date(2026, 10, 1))
        self._attest_coverage(p1, p_start, p_end)
        self._attest_coverage(p2, p_start, p_end)

        run = PayrollRun.objects.create(name="Stale Cleanup Run", period_start=p_start, period_end=p_end, status=PayrollRunStatus.DRAFT)
        PayrollService.sync_payroll_inputs(run, user=self.admin)
        self.assertEqual(EmployeePayrollCalculation.objects.filter(payroll_run=run).count(), 2)
        self.assertEqual(PayrollWorkflowAudit.objects.filter(payroll_run=run).count(), 0)

        # Nothing changed -> re-sync -> 2 rows, no audit note
        PayrollService.sync_payroll_inputs(run, user=self.admin)
        self.assertEqual(EmployeePayrollCalculation.objects.filter(payroll_run=run).count(), 2)
        self.assertEqual(PayrollWorkflowAudit.objects.filter(payroll_run=run).count(), 0)

        # Fix ST-2's join date to next month -> ineligible for Nov -> removed on re-sync
        m2.joined_date = date(2026, 12, 1)
        m2.save()
        p2.joined_date = date(2026, 12, 1)
        p2.save()

        calcs = PayrollService.sync_payroll_inputs(run, user=self.admin)
        self.assertEqual(len(calcs), 1)
        self.assertEqual(calcs[0].employee_id, m1.id)
        self.assertEqual(EmployeePayrollCalculation.objects.filter(payroll_run=run).count(), 1)
        self.assertFalse(EmployeePayrollCalculation.objects.filter(payroll_run=run, employee=m2).exists())

        audit = PayrollWorkflowAudit.objects.filter(payroll_run=run).latest("action_at")
        self.assertIn("Removed 1 stale calculations: ST-2", audit.note)
        print(f"\n[REMOVED STALE EXAMPLE] {audit.note}")

    def test_2_removed_employee_adjustment_preserved_and_reported_in_sync_message(self):
        from django.urls import reverse
        from apps.payroll.models import PayrollAdjustment
        p_start, p_end = date(2026, 11, 11), date(2026, 11, 12)
        m1, p1 = self._make_emp("ST-ADJ-1", joined_date=date(2026, 10, 1))
        m2, p2 = self._make_emp("ST-ADJ-2", joined_date=date(2026, 10, 1))
        self._attest_coverage(p1, p_start, p_end)
        self._attest_coverage(p2, p_start, p_end)

        run = PayrollRun.objects.create(name="Stale Adj Run", period_start=p_start, period_end=p_end, status=PayrollRunStatus.DRAFT)
        PayrollService.sync_payroll_inputs(run, user=self.admin)
        adj = PayrollAdjustment.objects.create(
            employee=m2, payroll_run=run, component=self.bonus_comp,
            amount=Decimal("2000.00"), type=SalaryComponentType.EARNING,
            reason="Performance bonus", created_by=self.admin,
        )

        # Make ST-ADJ-2 ineligible
        m2.joined_date = date(2026, 12, 1)
        m2.save()
        p2.joined_date = date(2026, 12, 1)
        p2.save()

        self.client.force_login(self.admin)
        resp = self.client.post(reverse("payroll:payroll_run_sync", kwargs={"pk": run.pk}), follow=True)
        self.assertEqual(resp.status_code, 200)
        # Adjustment row must NOT be deleted
        self.assertTrue(PayrollAdjustment.objects.filter(pk=adj.pk).exists())
        from django.contrib.messages import get_messages
        msgs = [m.message for m in get_messages(resp.wsgi_request)]
        self.assertTrue(any("Adjustments for removed employees: ST-ADJ-2" in m for m in msgs))

    def test_3_halfway_failure_rolls_back_and_locked_run_untouched(self):
        from unittest.mock import patch
        p_start, p_end = date(2026, 11, 11), date(2026, 11, 12)
        _, p1 = self._make_emp("ST-ERR-1", joined_date=date(2026, 10, 1))
        m2, p2 = self._make_emp("ST-ERR-2", joined_date=date(2026, 10, 1))
        self._attest_coverage(p1, p_start, p_end)
        self._attest_coverage(p2, p_start, p_end)

        run = PayrollRun.objects.create(name="Stale Rollback Run", period_start=p_start, period_end=p_end, status=PayrollRunStatus.DRAFT)
        PayrollService.sync_payroll_inputs(run, user=self.admin)
        self.assertEqual(EmployeePayrollCalculation.objects.filter(payroll_run=run).count(), 2)

        with patch.object(PayrollService, "run_payroll_for_employee", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                PayrollService.sync_payroll_inputs(run, user=self.admin)
        # Nothing deleted on halfway failure
        self.assertEqual(EmployeePayrollCalculation.objects.filter(payroll_run=run).count(), 2)

        # Locked / Disbursed runs never touched
        for locked_status in (PayrollRunStatus.APPROVED_LOCKED, PayrollRunStatus.DISBURSED):
            run.status = locked_status
            run.save()
            with self.assertRaises(ValidationError):
                PayrollService.sync_payroll_inputs(run, user=self.admin)
            self.assertEqual(EmployeePayrollCalculation.objects.filter(payroll_run=run).count(), 2)


class PayrollBankMFSReportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch = Branch.objects.create(name="Bank Branch", latitude=23.81, longitude=90.41, radius_meters=200)
        cls.dept = Department.objects.create(name="BankDept")
        cls.desig = Designation.objects.create(name="BankDesig")
        cls.comp = SalaryComponent.objects.create(
            name="Basic", code="BK_BASIC", type=SalaryComponentType.EARNING, value_type=SalaryComponentValueType.FIXED, value=Decimal("30000.00")
        )
        cls.struct = SalaryStructure.objects.create(name="BankStd")
        SalaryStructureComponent.objects.create(
            salary_structure=cls.struct, salary_component=cls.comp, value_type=SalaryComponentValueType.FIXED, value=Decimal("30000.00")
        )
        cls.admin = User.objects.create_superuser(email="bankadmin@example.com", password="pass")
        cls.staff = User.objects.create_user(email="bankstaff@example.com", password="pass", role="staff")
        from apps.tenants.context import get_default_tenant
        cls.tenant = get_default_tenant()

    def _make_emp(self, code, full_name):
        u = User.objects.create_user(email=f"{code.lower()}@example.com", password="pass", role="staff")
        first, *rest = full_name.split(" ", 1)
        last = rest[0] if rest else ""
        m = Employee.objects.create(
            user=u,
            employee_number=code,
            first_name=first,
            last_name=last,
            department=self.dept,
            designation=self.desig,
            branch=self.branch,
            status=EmployeeStatus.ACTIVE,
            joined_date=date(2026, 1, 1),
            weekly_holiday_policy="",
        )
        EmployeeSalaryAssignment.objects.create(
            employee=m,
            salary_structure=self.struct,
            gross_salary=Decimal("30000.00"),
            payment_mode=PaymentMode.BANK,
            effective_from=date(2026, 1, 1),
        )
        return m

    def test_1_bank_and_mfs_sheets_masked_view_and_full_export(self):
        import io
        import openpyxl
        from django.urls import reverse
        from apps.payroll.models import MFSProvider, PaymentType, PayrollPaymentDestination
        from apps.payroll.reports import _resolve_bank_and_mfs_rows

        m_rahim = self._make_emp("BK-1", "Rahim Bank")
        dest_rahim = PayrollPaymentDestination.objects.create(
            tenant=self.tenant,
            employee=m_rahim,
            payment_type=PaymentType.BANK,
            bank_name="Dutch-Bangla",
            branch_name="Mirpur",
            routing_number="090261234",
            account_holder_name="Rahim Bank",
            account_number_last4="7890",
        )
        dest_rahim.set_account_number("1234567890")
        dest_rahim.save()

        m_sumi = self._make_emp("BK-2", "Sumi MFS")
        dest_sumi = PayrollPaymentDestination.objects.create(
            tenant=self.tenant,
            employee=m_sumi,
            payment_type=PaymentType.MFS,
            mfs_provider=MFSProvider.BKASH,
            wallet_number_last4="5678",
        )
        dest_sumi.set_wallet_number("01712345678")
        dest_sumi.save()

        m_missing = self._make_emp("BK-3", "Missing Dest")

        run = PayrollRun.objects.create(name="Bank Sheet Run", period_start=date(2026, 11, 1), period_end=date(2026, 11, 30))
        c_rahim = PayrollService.run_payroll_for_employee(run, m_rahim)
        c_sumi = PayrollService.run_payroll_for_employee(run, m_sumi)
        c_missing = PayrollService.run_payroll_for_employee(run, m_missing)

        # On-screen view: masked numbers, MISSING at top, no fake City Bank Ltd., Sumi on MFS table
        self.client.force_login(self.admin)
        view_resp = self.client.get(reverse("payroll:bank_report", kwargs={"pk": run.pk}))
        self.assertEqual(view_resp.status_code, 200)
        self.assertNotContains(view_resp, "City Bank Ltd.")
        self.assertNotContains(view_resp, "1234567890")
        self.assertContains(view_resp, "••••7890")
        self.assertContains(view_resp, "MISSING")
        self.assertContains(view_resp, "bKash")
        self.assertContains(view_resp, "••••5678")

        # Excel export: full numbers, MISSING in red at top, separate MFS Transfer sheet
        xl_resp = self.client.get(reverse("payroll:bank_report_export", kwargs={"pk": run.pk, "format": "excel"}))
        self.assertEqual(xl_resp.status_code, 200)
        wb = openpyxl.load_workbook(io.BytesIO(xl_resp.content))
        self.assertIn("Bank Transfer", wb.sheetnames)
        self.assertIn("MFS Transfer", wb.sheetnames)

        ws_bank = wb["Bank Transfer"]
        # Row 5 must be MISSING employee (sorted to top)
        self.assertEqual(ws_bank.cell(row=5, column=2).value, "BK-3")
        self.assertEqual(ws_bank.cell(row=5, column=5).value, "MISSING")
        self.assertEqual(ws_bank.cell(row=5, column=5).font.color.rgb[-6:], "DC2626")
        # Row 6 is Rahim
        self.assertEqual(ws_bank.cell(row=6, column=5).value, "Dutch-Bangla")
        self.assertEqual(ws_bank.cell(row=6, column=6).value, "Mirpur")
        self.assertEqual(ws_bank.cell(row=6, column=7).value, "090261234")
        self.assertEqual(ws_bank.cell(row=6, column=9).value, "1234567890")

        ws_mfs = wb["MFS Transfer"]
        self.assertEqual(ws_mfs.cell(row=4, column=2).value, "BK-2")
        self.assertEqual(ws_mfs.cell(row=4, column=5).value, "bKash")
        self.assertEqual(ws_mfs.cell(row=4, column=6).value, "01712345678")

        # CSV export: print one CSV row example
        csv_resp = self.client.get(reverse("payroll:bank_report_export", kwargs={"pk": run.pk, "format": "csv"}))
        self.assertEqual(csv_resp.status_code, 200)
        csv_text = csv_resp.content.decode("utf-8")
        self.assertIn("1234567890", csv_text)
        self.assertIn("01712345678", csv_text)
        rahim_line = next(line for line in csv_text.splitlines() if "BK-1" in line)
        print(f"\n[CSV ROW EXAMPLE] {rahim_line}")

        # PDF export succeeds
        pdf_resp = self.client.get(reverse("payroll:bank_report_export", kwargs={"pk": run.pk, "format": "pdf"}))
        self.assertEqual(pdf_resp.status_code, 200)

        # Non-export user cannot decrypt full numbers
        bank_rows_staff, _ = _resolve_bank_and_mfs_rows([c_rahim], include_full_numbers=True, user=self.staff)
        self.assertEqual(bank_rows_staff[0]["account_number"], "••••7890")

        # Employee changed bank after calculation -> uses snapshot bank/branch + warning
        dest_rahim.bank_name = "BRAC Bank"
        dest_rahim.branch_name = "Gulshan"
        dest_rahim.save()
        bank_rows_changed, _ = _resolve_bank_and_mfs_rows([c_rahim], include_full_numbers=False)
        self.assertEqual(bank_rows_changed[0]["bank_name"], "Dutch-Bangla")
        self.assertEqual(bank_rows_changed[0]["branch_name"], "Mirpur")
        self.assertEqual(bank_rows_changed[0]["warning"], "destination changed since calculation")


class PayslipDraftVisibilityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch = Branch.objects.create(name="Payslip Branch", latitude=23.81, longitude=90.41, radius_meters=200)
        cls.dept = Department.objects.create(name="PayslipDept")
        cls.desig = Designation.objects.create(name="PayslipDesig")
        cls.comp = SalaryComponent.objects.create(
            name="Basic", code="PS_BASIC", type=SalaryComponentType.EARNING, value_type=SalaryComponentValueType.FIXED, value=Decimal("30000.00")
        )
        cls.struct = SalaryStructure.objects.create(name="PayslipStd")
        SalaryStructureComponent.objects.create(
            salary_structure=cls.struct, salary_component=cls.comp, value_type=SalaryComponentValueType.FIXED, value=Decimal("30000.00")
        )

        cls.staff_user = User.objects.create_user(email="rahim.ps@example.com", password="pass", role="staff")
        cls.rahim = Employee.objects.create(
            user=cls.staff_user,
            employee_number="PS-EMP-1",
            first_name="Rahim",
            last_name="Staff",
            department=cls.dept,
            designation=cls.desig,
            branch=cls.branch,
            status=EmployeeStatus.ACTIVE,
            joined_date=date(2026, 1, 1),
            weekly_holiday_policy="",
        )
        EmployeeSalaryAssignment.objects.create(
            employee=cls.rahim,
            salary_structure=cls.struct,
            gross_salary=Decimal("30000.00"),
            payment_mode=PaymentMode.BANK,
            effective_from=date(2026, 1, 1),
        )

        cls.mgr_user = User.objects.create_superuser(email="hrmgr.ps@example.com", password="pass")
        cls.mgr_emp = Employee.objects.create(
            user=cls.mgr_user,
            employee_number="PS-MGR-1",
            first_name="HR",
            last_name="Manager",
            department=cls.dept,
            designation=cls.desig,
            branch=cls.branch,
            status=EmployeeStatus.ACTIVE,
            joined_date=date(2026, 1, 1),
            weekly_holiday_policy="",
        )
        EmployeeSalaryAssignment.objects.create(
            employee=cls.mgr_emp,
            salary_structure=cls.struct,
            gross_salary=Decimal("50000.00"),
            payment_mode=PaymentMode.BANK,
            effective_from=date(2026, 1, 1),
        )

    def test_1_draft_and_review_hidden_from_employee_and_visible_after_approve_and_hidden_on_reverse(self):
        from django.urls import reverse

        nov_run = PayrollRun.objects.create(
            name="Nov 2026 Payroll", period_start=date(2026, 11, 1), period_end=date(2026, 11, 30), status=PayrollRunStatus.REVIEW
        )
        calc = PayrollService.run_payroll_for_employee(nov_run, self.rahim)
        PayrollService.run_payroll_for_employee(nov_run, self.mgr_emp)

        self.client.force_login(self.staff_user)
        # REVIEW: hidden from My Payslips, 404 on detail & PDF
        list_resp = self.client.get(reverse("payroll:my_payslips"))
        self.assertEqual(list_resp.status_code, 200)
        self.assertNotContains(list_resp, "November 2026")
        self.assertEqual(self.client.get(reverse("payroll:payslip_detail", kwargs={"pk": calc.pk})).status_code, 404)
        self.assertEqual(self.client.get(reverse("payroll:payslip_pdf", kwargs={"pk": calc.pk})).status_code, 404)

        # Approve -> visible and PDF downloads
        PayrollService.transition_payroll_status(nov_run, PayrollRunStatus.APPROVED_LOCKED, self.mgr_user)
        list_resp_ok = self.client.get(reverse("payroll:my_payslips"))
        self.assertContains(list_resp_ok, "November 2026")
        visible_periods = [p.payroll_run.period_start.strftime("%B %Y") for p in list_resp_ok.context["payslips"]]
        print(f"\n[VISIBLE PAYSLIPS EXAMPLE] {visible_periods}")

        self.assertEqual(self.client.get(reverse("payroll:payslip_detail", kwargs={"pk": calc.pk})).status_code, 200)
        pdf_resp = self.client.get(reverse("payroll:payslip_pdf", kwargs={"pk": calc.pk}))
        self.assertEqual(pdf_resp.status_code, 200)
        self.assertEqual(pdf_resp["Content-Type"], "application/pdf")

        # Reversed back to DRAFT -> disappears again and 404s
        PayrollService.reverse_payroll_run(nov_run, self.mgr_user, note="Fix OT")
        list_resp_rev = self.client.get(reverse("payroll:my_payslips"))
        self.assertNotContains(list_resp_rev, "November 2026")
        self.assertEqual(self.client.get(reverse("payroll:payslip_detail", kwargs={"pk": calc.pk})).status_code, 404)

    def test_2_hr_manager_who_is_also_employee_sees_own_draft_with_badge(self):
        from django.urls import reverse

        draft_run = PayrollRun.objects.create(
            name="Dec 2026 Payroll", period_start=date(2026, 12, 1), period_end=date(2026, 12, 31), status=PayrollRunStatus.DRAFT
        )
        calc = PayrollService.run_payroll_for_employee(draft_run, self.mgr_emp)

        self.client.force_login(self.mgr_user)
        list_resp = self.client.get(reverse("payroll:my_payslips"))
        self.assertEqual(list_resp.status_code, 200)
        self.assertContains(list_resp, "December 2026")
        self.assertContains(list_resp, "DRAFT – not final")

        detail_resp = self.client.get(reverse("payroll:payslip_detail", kwargs={"pk": calc.pk}))
        self.assertEqual(detail_resp.status_code, 200)
        self.assertContains(detail_resp, "DRAFT – not final")


class MyPayslipsLinkingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch = Branch.objects.create(name="Link Branch", latitude=23.81, longitude=90.41, radius_meters=200)
        cls.dept = Department.objects.create(name="LinkDept")
        cls.desig = Designation.objects.create(name="LinkDesig")
        cls.comp = SalaryComponent.objects.create(
            name="Basic", code="LK_BASIC", type=SalaryComponentType.EARNING, value_type=SalaryComponentValueType.FIXED, value=Decimal("40000.00")
        )
        cls.struct = SalaryStructure.objects.create(name="LinkStd")
        SalaryStructureComponent.objects.create(
            salary_structure=cls.struct, salary_component=cls.comp, value_type=SalaryComponentValueType.FIXED, value=Decimal("40000.00")
        )

    def _make_emp(self, code, user, personal_email="", phone="01799999999", gross=Decimal("40000.00")):
        m = Employee.objects.create(
            user=user,
            employee_number=code,
            first_name="Emp",
            last_name=code,
            personal_email=personal_email,
            phone=phone,
            department=self.dept,
            designation=self.desig,
            branch=self.branch,
            status=EmployeeStatus.ACTIVE,
            joined_date=date(2026, 1, 1),
            weekly_holiday_policy="",
        )
        EmployeeSalaryAssignment.objects.create(
            employee=m,
            salary_structure=self.struct,
            gross_salary=gross,
            payment_mode=PaymentMode.BANK,
            effective_from=date(2026, 1, 1),
        )
        return m

    def test_1_unlinked_user_matching_email_or_shared_phone_sees_empty_state_no_leak(self):
        from django.urls import reverse

        victim_user = User.objects.create_user(email="victim@example.com", password="pass", role="staff")
        victim_emp = self._make_emp(
            "LK-VICTIM", victim_user, personal_email="shared.email@example.com", phone="01788888888", gross=Decimal("75000.00")
        )
        self._make_emp(
            "LK-OTHER", None, personal_email="other@example.com", phone="01788888888", gross=Decimal("60000.00")
        )

        run = PayrollRun.objects.create(
            name="Link Run", period_start=date(2026, 11, 1), period_end=date(2026, 11, 30), status=PayrollRunStatus.DRAFT
        )
        PayrollService.run_payroll_for_employee(run, victim_emp)
        PayrollRun.objects.filter(pk=run.pk).update(status=PayrollRunStatus.APPROVED_LOCKED)

        # Unlinked user whose email matches victim.personal_email and phone matches shared phone
        unlinked_user = User.objects.create_user(
            email="shared.email@example.com", phone="01788888888", password="pass", role="staff"
        )
        self.client.force_login(unlinked_user)
        with self.assertLogs("apps.payroll.views", level="WARNING") as cm:
            resp = self.client.get(reverse("payroll:my_payslips"))

        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(cm.output), 1)
        self.assertContains(resp, "Your account is not linked to an employee record. Contact HR.")
        self.assertNotContains(resp, "75,000")
        self.assertNotContains(resp, "November 2026")
        print("\n[UNLINKED MY PAYSLIPS EXAMPLE] Your account is not linked to an employee record. Contact HR.")

        # Linked user sees their own payslip
        self.client.force_login(victim_user)
        resp_linked = self.client.get(reverse("payroll:my_payslips"))
        self.assertEqual(resp_linked.status_code, 200)
        self.assertContains(resp_linked, "November 2026")
        self.assertContains(resp_linked, "75,000")

    def test_2_mismatched_master_and_profile_uses_master_and_logs_warning(self):
        from django.urls import reverse

        u = User.objects.create_user(email="mismatch@example.com", password="pass", role="staff")
        emp_master = self._make_emp("LK-M1", u, gross=Decimal("45000.00"))
        emp_other = self._make_emp("LK-M2", None, gross=Decimal("99000.00"))
        EmployeeProfile.objects.create(
            user=u,
            master_employee=emp_other,
            employee_id="LK-PROF",
            full_name="Mismatch User",
            phone="01711223344",
            branch=self.branch,
            is_active=True,
            joined_date=date(2026, 1, 1),
        )

        run = PayrollRun.objects.create(
            name="Mismatch Run", period_start=date(2026, 12, 1), period_end=date(2026, 12, 31), status=PayrollRunStatus.DRAFT
        )
        PayrollService.run_payroll_for_employee(run, emp_master)
        PayrollService.run_payroll_for_employee(run, emp_other)
        PayrollRun.objects.filter(pk=run.pk).update(status=PayrollRunStatus.APPROVED_LOCKED)

        self.client.force_login(u)
        with self.assertLogs("apps.payroll.views", level="WARNING") as cm:
            resp = self.client.get(reverse("payroll:my_payslips"))

        self.assertEqual(resp.status_code, 200)
        self.assertTrue(any("mismatched employee links" in msg for msg in cm.output))
        self.assertContains(resp, "45,000")
        self.assertNotContains(resp, "99,000")


class PayrollSyncSummaryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_superuser(email="syncsum_adm@example.com", password="pass")
        cls.branch = Branch.objects.create(name="SyncSum Branch", latitude=23.81, longitude=90.41, radius_meters=200)
        OfficeSchedule.objects.update_or_create(
            branch=cls.branch,
            defaults={
                "office_start_time": datetime.strptime("09:00", "%H:%M").time(),
                "office_end_time": datetime.strptime("18:00", "%H:%M").time(),
                "late_after_minutes": 15,
                "working_days": ["saturday", "sunday", "monday", "tuesday", "wednesday", "thursday"],
            },
        )
        cls.dept = Department.objects.create(name="SyncSumDept")
        cls.desig = Designation.objects.create(name="SyncSumDesig")
        cls.comp = SalaryComponent.objects.create(
            name="Basic", code="SS_BASIC", type=SalaryComponentType.EARNING,
            value_type=SalaryComponentValueType.FIXED, value=Decimal("30000.00"),
        )
        cls.struct = SalaryStructure.objects.create(name="SyncSumStd")
        SalaryStructureComponent.objects.create(
            salary_structure=cls.struct, salary_component=cls.comp,
            value_type=SalaryComponentValueType.FIXED, value=Decimal("30000.00"),
        )

    def _make_emp(self, code):
        u = User.objects.create_user(email=f"{code.lower()}@example.com", password="pass", role="staff")
        m = Employee.objects.create(
            user=u, employee_number=code, first_name="Sync", last_name=code,
            department=self.dept, designation=self.desig, branch=self.branch,
            status=EmployeeStatus.ACTIVE, joined_date=date(2026, 1, 1),
        )
        p = EmployeeProfile.objects.create(
            user=u, master_employee=m, employee_id=code, full_name=f"Sync {code}",
            phone=f"0179{code[-4:].zfill(7)}", branch=self.branch, is_active=True,
            joined_date=date(2026, 1, 1),
        )
        EmployeeSalaryAssignment.objects.create(
            employee=m, salary_structure=self.struct, gross_salary=Decimal("30000.00"),
            effective_from=date(2026, 1, 1), payment_mode=PaymentMode.BANK,
        )
        return m, p

    def test_1_sync_requires_acting_user_and_changes_no_data(self):
        self._make_emp("SS-01")
        run = PayrollRun.objects.create(
            name="No User Run", period_start=date(2026, 10, 1), period_end=date(2026, 10, 1), status=PayrollRunStatus.DRAFT
        )
        with self.assertRaisesMessage(ValueError, "sync requires the acting user"):
            PayrollService.sync_payroll_inputs(run)
        with self.assertRaisesMessage(ValueError, "sync requires the acting user"):
            PayrollService.sync_payroll_inputs(run, user=None)

        run.refresh_from_db()
        self.assertEqual(run.sync_summary, {})
        self.assertEqual(run.configuration_snapshot, {})
        self.assertEqual(EmployeePayrollCalculation.objects.filter(payroll_run=run).count(), 0)

    def test_2_sync_writes_only_to_sync_summary_and_leaves_configuration_snapshot_empty(self):
        m_ok, p_ok = self._make_emp("SS-02")
        m_skip, _p_skip = self._make_emp("SS-03")
        d = date(2026, 10, 5)
        AttendanceCoverageRecord.objects.create(
            employee=p_ok, date=d, coverage_state="complete", attestation_source="ingestion_reconciler"
        )
        # m_skip has no coverage on d -> skipped in sync_summary

        run = PayrollRun.objects.create(
            name="Sync Summary Run", period_start=d, period_end=d, status=PayrollRunStatus.DRAFT
        )
        calcs = PayrollService.sync_payroll_inputs(run, user=self.admin)
        run.refresh_from_db()

        self.assertEqual(len(calcs), 1)
        self.assertEqual(calcs[0].employee_id, m_ok.id)
        self.assertEqual(run.configuration_snapshot, {})
        self.assertEqual(run.sync_summary["synced_by"], self.admin.pk)
        self.assertIn("last_synced_at", run.sync_summary)
        self.assertEqual(len(run.sync_summary["skipped_employees"]), 1)
        self.assertEqual(run.sync_summary["skipped_employees"][0]["employee_number"], "SS-03")
        self.assertEqual(run.sync_summary["removed_stale_employees"], [])
        self.assertEqual(run.sync_summary["adjustments_for_removed_employees"], [])

        print(f"\n[SYNC_SUMMARY OUTPUT EXAMPLE] {run.sync_summary}")

        # Approve still sees skipped_employees from sync_summary and requires a note
        PayrollService.transition_payroll_status(run, PayrollRunStatus.REVIEW, self.admin)
        with self.assertRaises(ValidationError):
            PayrollService.transition_payroll_status(run, PayrollRunStatus.APPROVED_LOCKED, self.admin)
        PayrollService.transition_payroll_status(
            run, PayrollRunStatus.APPROVED_LOCKED, self.admin, note="Proceeding with skipped SS-03"
        )
        run.refresh_from_db()
        self.assertEqual(run.status, PayrollRunStatus.APPROVED_LOCKED)

    def _make_emp_without_assignment(self, code):
        u = User.objects.create_user(email=f"{code.lower()}@example.com", password="pass", role="staff")
        m = Employee.objects.create(
            user=u, employee_number=code, first_name="Unassigned", last_name=code,
            department=self.dept, designation=self.desig, branch=self.branch,
            status=EmployeeStatus.ACTIVE, joined_date=date(2026, 1, 1),
        )
        p = EmployeeProfile.objects.create(
            user=u, master_employee=m, employee_id=code, full_name=f"Unassigned {code}",
            phone=f"0178{code[-4:].zfill(7)}", branch=self.branch, is_active=True,
            joined_date=date(2026, 1, 1),
        )
        return m, p

    def test_3_no_salary_assignment_skips_employee_and_deletes_old_draft_row(self):
        m1, p1 = self._make_emp("SS-A1")
        m2, p2 = self._make_emp("SS-A2")
        m_no, p_no = self._make_emp_without_assignment("SS-NO1")
        d = date(2026, 10, 6)
        for prof in (p1, p2, p_no):
            AttendanceCoverageRecord.objects.create(
                employee=prof, date=d, coverage_state="complete", attestation_source="ingestion_reconciler"
            )

        run = PayrollRun.objects.create(
            name="No Assignment Skip Run", period_start=d, period_end=d, status=PayrollRunStatus.DRAFT
        )
        # Seed an old DRAFT row for m_no to verify it gets deleted on sync
        EmployeePayrollCalculation.objects.create(
            payroll_run=run,
            employee=m_no,
            gross_salary=Decimal("10000.00"),
            payment_mode=PaymentMode.BANK,
            total_earnings=Decimal("10000.00"),
            total_deductions=Decimal("0.00"),
            net_payable=Decimal("10000.00"),
            bank_payable=Decimal("10000.00"),
            cash_payable=Decimal("0.00"),
            structure_snapshot={},
        )

        calcs = PayrollService.sync_payroll_inputs(run, user=self.admin)
        run.refresh_from_db()

        self.assertEqual(len(calcs), 2)
        self.assertEqual({c.employee_id for c in calcs}, {m1.id, m2.id})
        self.assertFalse(EmployeePayrollCalculation.objects.filter(payroll_run=run, employee=m_no).exists())
        self.assertEqual(len(run.sync_summary["skipped_employees"]), 1)
        self.assertEqual(run.sync_summary["skipped_employees"][0]["employee_number"], "SS-NO1")
        self.assertEqual(run.sync_summary["skipped_employees"][0]["reason"], "no salary assignment")

        print(f"\n[NO ASSIGNMENT SKIP SYNC_SUMMARY EXAMPLE] {run.sync_summary}")

    def test_4_all_employees_without_assignment_returns_empty_without_crash(self):
        m1, p1 = self._make_emp_without_assignment("SS-ALL1")
        m2, p2 = self._make_emp_without_assignment("SS-ALL2")
        d = date(2026, 10, 7)
        for prof in (p1, p2):
            AttendanceCoverageRecord.objects.create(
                employee=prof, date=d, coverage_state="complete", attestation_source="ingestion_reconciler"
            )

        run = PayrollRun.objects.create(
            name="All Unassigned Run", period_start=d, period_end=d, status=PayrollRunStatus.DRAFT
        )
        calcs = PayrollService.sync_payroll_inputs(run, user=self.admin)
        run.refresh_from_db()

        self.assertEqual(len(calcs), 0)
        self.assertEqual(EmployeePayrollCalculation.objects.filter(payroll_run=run).count(), 0)
        skipped_nums = {s["employee_number"]: s["reason"] for s in run.sync_summary["skipped_employees"]}
        self.assertEqual(skipped_nums, {"SS-ALL1": "no salary assignment", "SS-ALL2": "no salary assignment"})

    def test_5_payslip_displays_carried_forward_amount_for_zero_out(self):
        from django.urls import reverse
        from apps.payroll.models import NegativeNetPayPolicy

        m, _p = self._make_emp("SS-CF1")
        run = PayrollRun.objects.create(
            name="Carry Forward Payslip Run",
            period_start=date(2026, 10, 8),
            period_end=date(2026, 10, 8),
            status=PayrollRunStatus.DRAFT,
            configuration_snapshot={"negative_net_pay_policy": NegativeNetPayPolicy.ZERO_OUT},
        )
        calc = PayrollService.run_payroll_for_employee(run, m, other_deduction=Decimal("32000.00"))
        self.assertEqual(calc.net_payable, Decimal("0.00"))
        self.assertEqual(calc.carry_forward_amount, Decimal("2000.00"))

        self.client.force_login(self.admin)
        resp = self.client.get(reverse("payroll:payslip_detail", kwargs={"pk": calc.pk}))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Carried forward: ৳ 2,000")


class PayrollSyncSummaryMigrationTests(TransactionTestCase):
    migrate_from = [("payroll", "0008_payrollrun_unique_payroll_run_period")]
    migrate_to = [("payroll", "0009_payrollrun_sync_summary")]

    def test_migration_moves_sync_keys_out_of_configuration_snapshot(self):
        from django.db import connection
        from django.db.migrations.executor import MigrationExecutor

        self.addCleanup(migrate_to_latest)
        executor = MigrationExecutor(connection)
        executor.migrate(self.migrate_from)
        old_apps = executor.loader.project_state(self.migrate_from).apps
        OldPayrollRun = old_apps.get_model("payroll", "PayrollRun")

        run = OldPayrollRun.objects.create(
            name="Pre-0009 Run",
            period_start=date(2026, 9, 1),
            period_end=date(2026, 9, 30),
            status="review",
            configuration_snapshot={
                "rounding_rule": "nearest_integer",
                "skipped_employees": [{"employee_number": "OLD-1", "reason": "history unavailable"}],
                "removed_stale_employees": ["OLD-2"],
                "adjustments_for_removed_employees": ["OLD-2 (BONUS: 500.00)"],
            },
        )

        executor = MigrationExecutor(connection)
        executor.migrate(self.migrate_to)
        new_apps = executor.loader.project_state(self.migrate_to).apps
        NewPayrollRun = new_apps.get_model("payroll", "PayrollRun")

        migrated = NewPayrollRun.objects.get(pk=run.pk)
        self.assertEqual(migrated.configuration_snapshot, {"rounding_rule": "nearest_integer"})
        self.assertEqual(
            migrated.sync_summary,
            {
                "skipped_employees": [{"employee_number": "OLD-1", "reason": "history unavailable"}],
                "removed_stale_employees": ["OLD-2"],
                "adjustments_for_removed_employees": ["OLD-2 (BONUS: 500.00)"],
            },
        )


class AbsentDoublePenaltyTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_superuser(email="absent_penalty_adm@example.com", password="pass")
        cls.branch = Branch.objects.create(name="AbsentPenaltyBranch", latitude=23.81, longitude=90.41, radius_meters=200)
        OfficeSchedule.objects.update_or_create(
            branch=cls.branch,
            defaults={
                "office_start_time": datetime.strptime("09:00", "%H:%M").time(),
                "office_end_time": datetime.strptime("18:00", "%H:%M").time(),
                "late_after_minutes": 15,
                "working_days": ["saturday", "sunday", "monday", "tuesday", "wednesday", "thursday"],
            },
        )
        cls.dept = Department.objects.create(name="APDept")
        cls.desig = Designation.objects.create(name="APDesig")
        cls.comp = SalaryComponent.objects.create(
            name="Basic AP",
            code="BASIC_AP",
            type=SalaryComponentType.EARNING,
            value_type=SalaryComponentValueType.FIXED,
            value=Decimal("30000.00"),
        )
        cls.struct = SalaryStructure.objects.create(name="APStruct")
        SalaryStructureComponent.objects.create(
            salary_structure=cls.struct,
            salary_component=cls.comp,
            value_type=SalaryComponentValueType.FIXED,
            value=Decimal("30000.00"),
        )
        cls.casual_leave = LeaveType.objects.create(name="Casual Leave AP", category="casual", is_default=True)

    def _make_emp(self, code, full_name, joined_date):
        u = User.objects.create_user(email=f"{code.lower()}@example.com", password="pass", role="staff")
        master = Employee.objects.create(
            user=u,
            employee_number=code,
            first_name=full_name,
            last_name=code,
            branch=self.branch,
            department=self.dept,
            designation=self.desig,
            joined_date=joined_date,
            status=EmployeeStatus.ACTIVE,
            weekly_holiday_policy="",
        )
        prof = EmployeeProfile.objects.create(
            user=u,
            master_employee=master,
            employee_id=code,
            full_name=full_name,
            department="APDept",
            phone=f"016{abs(hash(code)) % 100000000:08d}",
            branch=self.branch,
            is_active=True,
            joined_date=joined_date,
        )
        EmployeeSalaryAssignment.objects.create(
            employee=master,
            salary_structure=self.struct,
            gross_salary=Decimal("30000.00"),
            payment_mode=PaymentMode.BANK,
            effective_from=joined_date,
        )
        return master, prof

    def _attest_coverage(self, prof, start_d, end_d):
        curr = start_d
        while curr <= end_d:
            AttendanceCoverageRecord.objects.update_or_create(
                employee=prof,
                date=curr,
                defaults={"coverage_state": "complete", "attestation_source": "test"},
            )
            curr += timedelta(days=1)

    def test_absent_days_deducted_from_leave_have_zero_salary_cut(self):
        from apps.attendance.models import AttendanceAbsentLog

        d1, d2 = date(2026, 11, 16), date(2026, 11, 17)
        master, prof = self._make_emp("AP-1", "Rahim", joined_date=d1 - timedelta(days=10))
        self._attest_coverage(prof, d1, d2)

        AttendanceAbsentLog.objects.create(employee=prof, date=d1, leave_type_deducted=self.casual_leave)
        AttendanceAbsentLog.objects.create(employee=prof, date=d2, leave_type_deducted=self.casual_leave)

        run = PayrollRun.objects.create(name="AP-Run-1", period_start=d1, period_end=d2, status=PayrollRunStatus.DRAFT)
        calcs = PayrollService.sync_payroll_inputs(run, user=self.admin)
        calc = next(c for c in calcs if c.employee_id == master.id)

        self.assertEqual(calc.total_absent_days, Decimal("2.00"))
        self.assertEqual(calc.leave_covered_absent_days, Decimal("2.00"))
        self.assertEqual(calc.unpaid_absent_days, Decimal("0.00"))
        self.assertEqual(calc.absence_deduction, Decimal("0.00"))
        self.assertEqual(calc.absent_summary_display, "Absent: 2 (2 covered by leave, 0 unpaid)")

    def test_partial_leave_balance_and_payslip_display(self):
        from django.urls import reverse
        from apps.attendance.models import AttendanceAbsentLog

        d1, d2, d3 = date(2026, 11, 16), date(2026, 11, 17), date(2026, 11, 18)
        master, prof = self._make_emp("AP-2", "Rahim", joined_date=d1 - timedelta(days=10))
        self._attest_coverage(prof, d1, d3)

        # 2 days covered by leave, 1 day unpaid (no leave_type_deducted)
        AttendanceAbsentLog.objects.create(employee=prof, date=d1, leave_type_deducted=self.casual_leave)
        AttendanceAbsentLog.objects.create(employee=prof, date=d2, leave_type_deducted=self.casual_leave)
        AttendanceAbsentLog.objects.create(employee=prof, date=d3, leave_type_deducted=None)

        run = PayrollRun.objects.create(name="AP-Run-2", period_start=d1, period_end=d3, status=PayrollRunStatus.DRAFT)
        calcs = PayrollService.sync_payroll_inputs(run, user=self.admin)
        calc = next(c for c in calcs if c.employee_id == master.id)

        self.assertEqual(calc.total_absent_days, Decimal("3.00"))
        self.assertEqual(calc.leave_covered_absent_days, Decimal("2.00"))
        self.assertEqual(calc.unpaid_absent_days, Decimal("1.00"))
        self.assertEqual(calc.absence_deduction, Decimal("1000.00"))  # 30000 / 30 * 1
        self.assertEqual(calc.absent_summary_display, "Absent: 3 (2 covered by leave, 1 unpaid)")

        self.client.force_login(self.admin)
        resp = self.client.get(reverse("payroll:payslip_detail", kwargs={"pk": calc.pk}))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Absent: 3 (2 covered by leave, 1 unpaid)")
        print(f"\n[ABSENT PAYSLIP SUMMARY EXAMPLE] {calc.absent_summary_display} | deduction={calc.absence_deduction}")

    def test_hr_cancels_absent_log_recalculates_on_resync(self):
        from apps.attendance.models import AttendanceAbsentLog

        d1, d2, d3 = date(2026, 11, 16), date(2026, 11, 17), date(2026, 11, 18)
        master, prof = self._make_emp("AP-3", "Rahim", joined_date=d1 - timedelta(days=10))
        self._attest_coverage(prof, d1, d3)

        # Initially 1 covered by leave, 2 unpaid -> cut = gross/30 * 2 = 2000.00
        AttendanceAbsentLog.objects.create(employee=prof, date=d1, leave_type_deducted=self.casual_leave)

        run = PayrollRun.objects.create(name="AP-Run-3", period_start=d1, period_end=d3, status=PayrollRunStatus.DRAFT)
        calcs = PayrollService.sync_payroll_inputs(run, user=self.admin)
        calc = next(c for c in calcs if c.employee_id == master.id)
        self.assertEqual(calc.unpaid_absent_days, Decimal("2.00"))
        self.assertEqual(calc.absence_deduction, Decimal("2000.00"))

        # HR cancels the absent log on d1 -> next re-sync recalculates to 3 unpaid
        AttendanceAbsentLog.objects.filter(employee=prof, date=d1).delete()
        calcs2 = PayrollService.sync_payroll_inputs(run, user=self.admin)
        calc2 = next(c for c in calcs2 if c.employee_id == master.id)
        self.assertEqual(calc2.leave_covered_absent_days, Decimal("0.00"))
        self.assertEqual(calc2.unpaid_absent_days, Decimal("3.00"))
        self.assertEqual(calc2.absence_deduction, Decimal("3000.00"))

    def test_half_day_absence_uses_0_5_not_1(self):
        from unittest.mock import patch

        d1 = date(2026, 11, 16)
        master, prof = self._make_emp("AP-4", "Rahim", joined_date=d1 - timedelta(days=10))

        fake_report = {
            "employees": [prof],
            "rows": [
                {
                    "employee": prof,
                    "date": d1,
                    "status": "absent",
                    "is_present": False,
                    "is_absent": True,
                    "absent_weight": Decimal("0.5"),
                }
            ],
        }
        run = PayrollRun.objects.create(name="AP-Run-4", period_start=d1, period_end=d1, status=PayrollRunStatus.DRAFT)
        with patch("apps.attendance.reporting_service.get_daily_report_data", return_value=fake_report):
            calcs = PayrollService.sync_payroll_inputs(run, user=self.admin)
        calc = next(c for c in calcs if c.employee_id == master.id)

        self.assertEqual(calc.total_absent_days, Decimal("0.50"))
        self.assertEqual(calc.unpaid_absent_days, Decimal("0.50"))
        self.assertEqual(calc.absence_deduction, Decimal("500.00"))  # 30000 / 30 * 0.5
        self.assertEqual(calc.absent_summary_display, "Absent: 0.5 (0 covered by leave, 0.5 unpaid)")


class SplitSalaryAssignmentTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_superuser(email="split_sal_adm@example.com", password="pass")
        cls.branch = Branch.objects.create(name="SplitSalBranch", latitude=23.81, longitude=90.41, radius_meters=200)
        OfficeSchedule.objects.update_or_create(
            branch=cls.branch,
            defaults={
                "office_start_time": datetime.strptime("09:00", "%H:%M").time(),
                "office_end_time": datetime.strptime("18:00", "%H:%M").time(),
                "late_after_minutes": 15,
                "working_days": ["saturday", "sunday", "monday", "tuesday", "wednesday", "thursday"],
            },
        )
        cls.dept = Department.objects.create(name="SplitDept")
        cls.desig = Designation.objects.create(name="SplitDesig")
        cls.comp_basic = SalaryComponent.objects.create(
            name="Basic Split",
            code="BASIC_SPLIT",
            type=SalaryComponentType.EARNING,
            value_type=SalaryComponentValueType.PERCENTAGE,
            value=Decimal("100.00"),
        )
        cls.comp_basic_promo = SalaryComponent.objects.create(
            name="Basic Promo",
            code="BASIC_PROMO",
            type=SalaryComponentType.EARNING,
            value_type=SalaryComponentValueType.PERCENTAGE,
            value=Decimal("60.00"),
        )
        cls.comp_allow_promo = SalaryComponent.objects.create(
            name="Allowance Promo",
            code="ALLOW_PROMO",
            type=SalaryComponentType.EARNING,
            value_type=SalaryComponentValueType.PERCENTAGE,
            value=Decimal("40.00"),
        )
        cls.struct_std = SalaryStructure.objects.create(name="StandardStruct")
        SalaryStructureComponent.objects.create(
            salary_structure=cls.struct_std,
            salary_component=cls.comp_basic,
            value_type=SalaryComponentValueType.PERCENTAGE,
            value=Decimal("100.00"),
        )
        cls.struct_promo = SalaryStructure.objects.create(name="PromoStruct")
        SalaryStructureComponent.objects.create(
            salary_structure=cls.struct_promo,
            salary_component=cls.comp_basic_promo,
            value_type=SalaryComponentValueType.PERCENTAGE,
            value=Decimal("60.00"),
        )
        SalaryStructureComponent.objects.create(
            salary_structure=cls.struct_promo,
            salary_component=cls.comp_allow_promo,
            value_type=SalaryComponentValueType.PERCENTAGE,
            value=Decimal("40.00"),
        )

    def _make_emp(self, code, full_name, joined_date, status=EmployeeStatus.ACTIVE):
        u = User.objects.create_user(email=f"{code.lower()}@example.com", password="pass", role="staff")
        master = Employee.objects.create(
            user=u,
            employee_number=code,
            first_name=full_name,
            last_name=code,
            branch=self.branch,
            department=self.dept,
            designation=self.desig,
            joined_date=joined_date,
            status=status,
            weekly_holiday_policy="",
        )
        prof = EmployeeProfile.objects.create(
            user=u,
            master_employee=master,
            employee_id=code,
            full_name=full_name,
            department="SplitDept",
            phone=f"017{abs(hash(code)) % 100000000:08d}",
            branch=self.branch,
            is_active=True,
            joined_date=joined_date,
        )
        return master, prof

    def _attest_coverage(self, prof, start_d, end_d):
        curr = start_d
        while curr <= end_d:
            AttendanceCoverageRecord.objects.update_or_create(
                employee=prof,
                date=curr,
                defaults={"coverage_state": "complete", "attestation_source": "test"},
            )
            curr += timedelta(days=1)

    def _mark_all_present(self, prof, start_d, end_d):
        curr = start_d
        while curr <= end_d:
            if curr.weekday() != 4:  # Not Friday
                ci = timezone.make_aware(datetime.combine(curr, datetime.strptime("09:00", "%H:%M").time()))
                Attendance.objects.create(
                    employee=prof,
                    date=curr,
                    attendance_type="check_in",
                    type="office",
                    status="on_time",
                    check_in_time=ci,
                    check_out_time=ci + timedelta(hours=8),
                    total_hours=8.0,
                )
            curr += timedelta(days=1)

    def test_mid_month_salary_change_splits_by_days_and_renders_payslip(self):
        from django.urls import reverse

        p_start, p_end = date(2026, 11, 1), date(2026, 11, 30)
        master, prof = self._make_emp("SP-1", "Rahim", joined_date=date(2026, 10, 1))
        self._attest_coverage(prof, p_start, p_end)
        self._mark_all_present(prof, p_start, p_end)

        EmployeeSalaryAssignment.objects.create(
            employee=master,
            salary_structure=self.struct_std,
            gross_salary=Decimal("30000.00"),
            payment_mode=PaymentMode.BANK,
            effective_from=date(2026, 11, 1),
            effective_to=date(2026, 11, 15),
        )
        EmployeeSalaryAssignment.objects.create(
            employee=master,
            salary_structure=self.struct_promo,
            gross_salary=Decimal("36000.00"),
            payment_mode=PaymentMode.BANK,
            effective_from=date(2026, 11, 16),
            effective_to=None,
        )

        run = PayrollRun.objects.create(name="SplitNovRun", period_start=p_start, period_end=p_end, status=PayrollRunStatus.DRAFT)
        calcs = PayrollService.sync_payroll_inputs(run, user=self.admin)
        calc = next(c for c in calcs if c.employee_id == master.id)

        # 15/30 * 30,000 + 15/30 * 36,000 = 15,000 + 18,000 = 33,000
        self.assertEqual(calc.total_earnings, Decimal("33000.00"))
        self.assertEqual(calc.net_payable, Decimal("33000"))
        self.assertEqual(calc.gross_salary, Decimal("33000.00"))  # weighted average gross
        segs = calc.structure_snapshot["segments"]
        self.assertEqual(len(segs), 2)
        self.assertEqual(segs[0], {"from": "2026-11-01", "to": "2026-11-15", "days": 15, "gross": "30000.00", "structure": "StandardStruct"})
        self.assertEqual(segs[1], {"from": "2026-11-16", "to": "2026-11-30", "days": 15, "gross": "36000.00", "structure": "PromoStruct"})
        self.assertEqual(calc.salary_segments_display, "1–15 Nov @ 30,000 · 16–30 Nov @ 36,000")

        self.client.force_login(self.admin)
        resp = self.client.get(reverse("payroll:payslip_detail", kwargs={"pk": calc.pk}))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "1–15 Nov @ 30,000 · 16–30 Nov @ 36,000")
        print(f"\n[SPLIT SALARY SEGMENTS EXAMPLE] {segs} -> {calc.salary_segments_display}")

    def test_resigned_10_nov_with_assignment_ending_10_nov_paid_10_days_no_skip(self):
        p_start, p_end = date(2026, 11, 1), date(2026, 11, 30)
        master, prof = self._make_emp("SP-2", "Karim", joined_date=date(2026, 10, 1), status=EmployeeStatus.RESIGNED)
        EmploymentHistory.objects.create(
            employee=master,
            field_changed="status",
            old_value="active",
            new_value="resigned",
            effective_date=date(2026, 11, 10),
        )
        self._attest_coverage(prof, p_start, date(2026, 11, 10))
        self._mark_all_present(prof, p_start, date(2026, 11, 10))

        EmployeeSalaryAssignment.objects.create(
            employee=master,
            salary_structure=self.struct_std,
            gross_salary=Decimal("30000.00"),
            payment_mode=PaymentMode.BANK,
            effective_from=date(2026, 11, 1),
            effective_to=date(2026, 11, 10),
        )

        run = PayrollRun.objects.create(name="ResignedSplitRun", period_start=p_start, period_end=p_end, status=PayrollRunStatus.DRAFT)
        calcs = PayrollService.sync_payroll_inputs(run, user=self.admin)
        run.refresh_from_db()
        calc = next(c for c in calcs if c.employee_id == master.id)

        self.assertEqual(calc.total_earnings, Decimal("10000.00"))
        self.assertEqual(calc.net_payable, Decimal("10000"))
        self.assertEqual(run.sync_summary["skipped_employees"], [])

    def test_assignment_starting_on_last_day_gives_1_day_segment(self):
        p_start, p_end = date(2026, 11, 1), date(2026, 11, 30)
        master, prof = self._make_emp("SP-3", "LastDay", joined_date=date(2026, 11, 30))
        self._attest_coverage(prof, p_end, p_end)
        self._mark_all_present(prof, p_end, p_end)

        EmployeeSalaryAssignment.objects.create(
            employee=master,
            salary_structure=self.struct_std,
            gross_salary=Decimal("30000.00"),
            payment_mode=PaymentMode.BANK,
            effective_from=date(2026, 11, 30),
        )

        run = PayrollRun.objects.create(name="LastDayRun", period_start=p_start, period_end=p_end, status=PayrollRunStatus.DRAFT)
        calcs = PayrollService.sync_payroll_inputs(run, user=self.admin)
        calc = next(c for c in calcs if c.employee_id == master.id)

        self.assertEqual(calc.total_earnings, Decimal("1000.00"))
        self.assertEqual(calc.structure_snapshot["segments"][0]["days"], 1)
        self.assertEqual(calc.salary_segments_display, "30 Nov @ 30,000")

    def test_gap_in_middle_leaves_days_unpaid_and_warns_in_sync_summary(self):
        p_start, p_end = date(2026, 11, 1), date(2026, 11, 30)
        master, prof = self._make_emp("SP-4", "GapEmp", joined_date=date(2026, 10, 1))
        self._attest_coverage(prof, p_start, p_end)
        self._mark_all_present(prof, p_start, p_end)

        # Gap on 10–12 Nov (3 days)
        EmployeeSalaryAssignment.objects.create(
            employee=master,
            salary_structure=self.struct_std,
            gross_salary=Decimal("30000.00"),
            payment_mode=PaymentMode.BANK,
            effective_from=date(2026, 11, 1),
            effective_to=date(2026, 11, 9),
        )
        EmployeeSalaryAssignment.objects.create(
            employee=master,
            salary_structure=self.struct_std,
            gross_salary=Decimal("30000.00"),
            payment_mode=PaymentMode.BANK,
            effective_from=date(2026, 11, 13),
            effective_to=date(2026, 11, 30),
        )

        run = PayrollRun.objects.create(name="GapRun", period_start=p_start, period_end=p_end, status=PayrollRunStatus.DRAFT)
        calcs = PayrollService.sync_payroll_inputs(run, user=self.admin)
        run.refresh_from_db()
        calc = next(c for c in calcs if c.employee_id == master.id)

        # 27 covered days out of 30 -> 27,000.00
        self.assertEqual(calc.total_earnings, Decimal("27000.00"))
        self.assertTrue(any("10 Nov–12 Nov" in w for w in run.sync_summary["warnings"]))

    def test_overlapping_assignments_skip_employee_with_reason(self):
        p_start, p_end = date(2026, 11, 1), date(2026, 11, 30)
        master, prof = self._make_emp("SP-5", "OverlapEmp", joined_date=date(2026, 10, 1))
        self._attest_coverage(prof, p_start, p_end)
        self._mark_all_present(prof, p_start, p_end)

        a1 = EmployeeSalaryAssignment(
            employee=master,
            salary_structure=self.struct_std,
            gross_salary=Decimal("30000.00"),
            payment_mode=PaymentMode.BANK,
            effective_from=date(2026, 11, 1),
            effective_to=date(2026, 11, 20),
        )
        a1.save()
        # Bypass model clean via bulk_create to simulate bad overlapping data
        EmployeeSalaryAssignment.objects.bulk_create([
            EmployeeSalaryAssignment(
                employee=master,
                salary_structure=self.struct_promo,
                gross_salary=Decimal("36000.00"),
                payment_mode=PaymentMode.BANK,
                effective_from=date(2026, 11, 15),
                effective_to=None,
            )
        ])

        run = PayrollRun.objects.create(name="OverlapRun", period_start=p_start, period_end=p_end, status=PayrollRunStatus.DRAFT)
        calcs = PayrollService.sync_payroll_inputs(run, user=self.admin)
        run.refresh_from_db()
        self.assertEqual(calcs, [])
        skipped = run.sync_summary["skipped_employees"]
        self.assertEqual(len(skipped), 1)
        self.assertEqual(skipped[0]["employee_number"], "SP-5")
        self.assertEqual(skipped[0]["reason"], "overlapping salary assignments")

    def test_readiness_unassigned_uses_overlap_and_working_statuses(self):
        from apps.payroll.readiness import evaluate_payroll_readiness

        p_start, p_end = date(2026, 11, 1), date(2026, 11, 30)
        emp_prob, _ = self._make_emp("SP-6", "ProbEmp", joined_date=date(2026, 10, 1), status=EmployeeStatus.PROBATION)
        emp_conf, _ = self._make_emp("SP-7", "ConfEmp", joined_date=date(2026, 10, 1), status=EmployeeStatus.CONFIRMED)
        emp_prom, _ = self._make_emp("SP-8", "PromEmp", joined_date=date(2026, 10, 1), status=EmployeeStatus.PROMOTED)

        # Probation employee has assignment overlapping only 1-15 Nov -> still ready (not flagged unassigned)
        EmployeeSalaryAssignment.objects.create(
            employee=emp_prob,
            salary_structure=self.struct_std,
            gross_salary=Decimal("30000.00"),
            payment_mode=PaymentMode.CASH,
            effective_from=date(2026, 11, 1),
            effective_to=date(2026, 11, 15),
        )
        # Confirmed employee has assignment
        EmployeeSalaryAssignment.objects.create(
            employee=emp_conf,
            salary_structure=self.struct_std,
            gross_salary=Decimal("30000.00"),
            payment_mode=PaymentMode.CASH,
            effective_from=date(2026, 11, 1),
        )
        # Promoted employee has NO assignment -> flagged as missing_salary_assignment

        res = {r.employee.employee_number: r for r in evaluate_payroll_readiness([emp_prob, emp_conf, emp_prom], p_start, p_end)}
        self.assertTrue(res["SP-6"].is_payroll_ready)
        self.assertTrue(res["SP-7"].is_payroll_ready)
        self.assertFalse(res["SP-8"].is_payroll_ready)
        self.assertIn("missing_salary_assignment", res["SP-8"].missing_prerequisites)


class CarryForwardNextMonthTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_superuser(email="cf_adm@example.com", password="pass")
        cls.branch = Branch.objects.create(name="CFBranch", latitude=23.81, longitude=90.41, radius_meters=200)
        OfficeSchedule.objects.update_or_create(
            branch=cls.branch,
            defaults={
                "office_start_time": datetime.strptime("09:00", "%H:%M").time(),
                "office_end_time": datetime.strptime("18:00", "%H:%M").time(),
                "late_after_minutes": 15,
                "working_days": ["saturday", "sunday", "monday", "tuesday", "wednesday", "thursday"],
            },
        )
        cls.dept = Department.objects.create(name="CFDept")
        cls.desig = Designation.objects.create(name="CFDesig")
        cls.comp = SalaryComponent.objects.create(
            name="Basic CF",
            code="BASIC_CF",
            type=SalaryComponentType.EARNING,
            value_type=SalaryComponentValueType.PERCENTAGE,
            value=Decimal("100.00"),
        )
        cls.struct = SalaryStructure.objects.create(name="CFStruct")
        SalaryStructureComponent.objects.create(
            salary_structure=cls.struct,
            salary_component=cls.comp,
            value_type=SalaryComponentValueType.PERCENTAGE,
            value=Decimal("100.00"),
        )

    def _make_emp(self, code, gross=Decimal("25000.00"), joined_date=date(2026, 10, 1), status=EmployeeStatus.ACTIVE):
        u = User.objects.create_user(email=f"{code.lower()}@example.com", password="pass", role="staff")
        master = Employee.objects.create(
            user=u,
            employee_number=code,
            first_name="CF",
            last_name=code,
            branch=self.branch,
            department=self.dept,
            designation=self.desig,
            joined_date=joined_date,
            status=status,
            weekly_holiday_policy="",
        )
        prof = EmployeeProfile.objects.create(
            user=u,
            master_employee=master,
            employee_id=code,
            full_name=f"CF {code}",
            department="CFDept",
            phone=f"018{abs(hash(code)) % 100000000:08d}",
            branch=self.branch,
            is_active=True,
            joined_date=joined_date,
        )
        EmployeeSalaryAssignment.objects.create(
            employee=master,
            salary_structure=self.struct,
            gross_salary=gross,
            payment_mode=PaymentMode.CASH,
            effective_from=joined_date,
        )
        return master, prof

    def _attest_and_present(self, prof, start_d, end_d):
        curr = start_d
        while curr <= end_d:
            AttendanceCoverageRecord.objects.update_or_create(
                employee=prof,
                date=curr,
                defaults={"coverage_state": "complete", "attestation_source": "test"},
            )
            if curr.weekday() != 4:
                ci = timezone.make_aware(datetime.combine(curr, datetime.strptime("09:00", "%H:%M").time()))
                Attendance.objects.create(
                    employee=prof,
                    date=curr,
                    attendance_type="check_in",
                    type="office",
                    status="on_time",
                    check_in_time=ci,
                    check_out_time=ci + timedelta(hours=8),
                    total_hours=8.0,
                )
            curr += timedelta(days=1)

    def test_nov_carry_applied_to_dec_and_never_applied_twice_or_from_draft(self):
        m, p = self._make_emp("CF-1", gross=Decimal("25000.00"))
        run_nov = PayrollRun.objects.create(
            name="Nov CF", period_start=date(2026, 11, 1), period_end=date(2026, 11, 30), status=PayrollRunStatus.DRAFT
        )
        calc_nov = PayrollService.run_payroll_for_employee(run_nov, m, other_deduction=Decimal("27000.00"))
        self.assertEqual(calc_nov.net_payable, Decimal("0"))
        self.assertEqual(calc_nov.carry_forward_amount, Decimal("2000.00"))

        # Draft Nov must NOT be applied to Dec
        run_dec = PayrollRun.objects.create(
            name="Dec CF", period_start=date(2026, 12, 1), period_end=date(2026, 12, 31), status=PayrollRunStatus.DRAFT
        )
        calc_dec_draft = PayrollService.run_payroll_for_employee(run_dec, m)
        self.assertEqual(calc_dec_draft.net_payable, Decimal("25000"))

        # Lock Nov -> now Dec applies 2,000 carry-forward
        PayrollRun.objects.filter(pk=run_nov.pk).update(status=PayrollRunStatus.APPROVED_LOCKED)
        calc_dec = PayrollService.run_payroll_for_employee(run_dec, m)
        self.assertEqual(calc_dec.net_payable, Decimal("23000"))
        self.assertEqual(calc_dec.carry_forward_amount, Decimal("0.00"))
        self.assertEqual(calc_dec.structure_snapshot["carry_forward_from_run_id"], run_nov.id)

        dec_deductions = [c for c in calc_dec.structure_snapshot["components"] if c["type"] == "deduction"]
        self.assertEqual(len(dec_deductions), 1)
        self.assertEqual(dec_deductions[0]["name"], "Carry forward from Nov 2026")
        self.assertEqual(Decimal(dec_deductions[0]["amount"]), Decimal("2000.0000"))
        print(f"\n[DEC DEDUCTION LINES EXAMPLE] {dec_deductions}")

        # Jan run must NOT apply Nov's carry-forward a second time
        PayrollRun.objects.filter(pk=run_dec.pk).update(status=PayrollRunStatus.APPROVED_LOCKED)
        run_jan = PayrollRun.objects.create(
            name="Jan CF", period_start=date(2027, 1, 1), period_end=date(2027, 1, 31), status=PayrollRunStatus.DRAFT
        )
        calc_jan = PayrollService.run_payroll_for_employee(run_jan, m)
        self.assertEqual(calc_jan.net_payable, Decimal("25000"))
        self.assertNotIn("carry_forward_from_run_id", calc_jan.structure_snapshot)

    def test_rolling_carry_forward_when_dec_still_goes_negative(self):
        m, _ = self._make_emp("CF-2", gross=Decimal("1500.00"))
        run_nov = PayrollRun.objects.create(
            name="Nov Roll", period_start=date(2026, 11, 1), period_end=date(2026, 11, 30), status=PayrollRunStatus.DRAFT
        )
        calc_nov = PayrollService.run_payroll_for_employee(run_nov, m, other_deduction=Decimal("3500.00"))
        PayrollRun.objects.filter(pk=run_nov.pk).update(status=PayrollRunStatus.APPROVED_LOCKED)
        self.assertEqual(calc_nov.carry_forward_amount, Decimal("2000.00"))

        run_dec = PayrollRun.objects.create(
            name="Dec Roll", period_start=date(2026, 12, 1), period_end=date(2026, 12, 31), status=PayrollRunStatus.DRAFT
        )
        calc_dec = PayrollService.run_payroll_for_employee(run_dec, m)
        PayrollRun.objects.filter(pk=run_dec.pk).update(status=PayrollRunStatus.APPROVED_LOCKED)
        self.assertEqual(calc_dec.net_payable, Decimal("0"))
        self.assertEqual(calc_dec.carry_forward_amount, Decimal("500.00"))

        run_jan = PayrollRun.objects.create(
            name="Jan Roll", period_start=date(2027, 1, 1), period_end=date(2027, 1, 31), status=PayrollRunStatus.DRAFT
        )
        calc_jan = PayrollService.run_payroll_for_employee(run_jan, m)
        self.assertEqual(calc_jan.net_payable, Decimal("1000"))
        self.assertEqual(calc_jan.carry_forward_amount, Decimal("0.00"))
        self.assertEqual(calc_jan.structure_snapshot["carry_forward_from_run_id"], run_dec.id)

    def test_nov_reversed_to_draft_removes_carry_on_dec_resync(self):
        m, p = self._make_emp("CF-3", gross=Decimal("25000.00"))
        self._attest_and_present(p, date(2026, 12, 1), date(2026, 12, 31))

        run_nov = PayrollRun.objects.create(
            name="Nov Rev", period_start=date(2026, 11, 1), period_end=date(2026, 11, 30), status=PayrollRunStatus.DRAFT
        )
        PayrollService.run_payroll_for_employee(run_nov, m, other_deduction=Decimal("27000.00"))
        PayrollRun.objects.filter(pk=run_nov.pk).update(status=PayrollRunStatus.APPROVED_LOCKED)

        run_dec = PayrollRun.objects.create(
            name="Dec Rev", period_start=date(2026, 12, 1), period_end=date(2026, 12, 31), status=PayrollRunStatus.DRAFT
        )
        calcs1 = PayrollService.sync_payroll_inputs(run_dec, user=self.admin)
        c1 = next(c for c in calcs1 if c.employee_id == m.id)
        self.assertEqual(c1.net_payable, Decimal("23000"))

        # Reverse Nov back to DRAFT and re-sync Dec -> carry deduction disappears
        PayrollRun.objects.filter(pk=run_nov.pk).update(status=PayrollRunStatus.DRAFT)
        calcs2 = PayrollService.sync_payroll_inputs(run_dec, user=self.admin)
        c2 = next(c for c in calcs2 if c.employee_id == m.id)
        self.assertEqual(c2.net_payable, Decimal("25000"))
        self.assertNotIn("carry_forward_from_run_id", c2.structure_snapshot)

    def test_pdf_shows_carried_forward_and_resigned_pending_list_on_run_page(self):
        from io import BytesIO
        from django.urls import reverse
        from pypdf import PdfReader
        from apps.payroll.reports import generate_payslip_pdf

        m, _ = self._make_emp("CF-4", gross=Decimal("25000.00"), status=EmployeeStatus.RESIGNED)
        EmploymentHistory.objects.create(
            employee=m, field_changed="status", old_value="active", new_value="resigned", effective_date=date(2026, 11, 30)
        )
        run_nov = PayrollRun.objects.create(
            name="Nov PDF", period_start=date(2026, 11, 1), period_end=date(2026, 11, 30), status=PayrollRunStatus.DRAFT
        )
        calc_nov = PayrollService.run_payroll_for_employee(run_nov, m, other_deduction=Decimal("27000.00"))
        PayrollRun.objects.filter(pk=run_nov.pk).update(status=PayrollRunStatus.APPROVED_LOCKED)
        self.assertEqual(calc_nov.carry_forward_amount, Decimal("2000.00"))

        pdf_bytes = generate_payslip_pdf(calc_nov)
        pdf_text = "\n".join(page.extract_text() or "" for page in PdfReader(BytesIO(pdf_bytes)).pages)
        self.assertIn("Carried forward: BDT 2000.00", pdf_text)

        # Dec run page shows resigned employee's unconsumed carry-forward in pending carry-forward list
        run_dec = PayrollRun.objects.create(
            name="Dec Pending", period_start=date(2026, 12, 1), period_end=date(2026, 12, 31), status=PayrollRunStatus.DRAFT
        )
        self.client.force_login(self.admin)
        resp = self.client.get(reverse("payroll:payroll_run_detail", kwargs={"pk": run_dec.pk}))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Pending Carry-Forward")
        self.assertContains(resp, "CF-4")
        self.assertContains(resp, "৳ 2,000")

    def test_carry_consumed_only_when_locked_or_disbursed_and_review_resync_not_doubled(self):
        m, p = self._make_emp("CF-5", gross=Decimal("25000.00"))
        self._attest_and_present(p, date(2026, 12, 1), date(2026, 12, 31))

        run_nov = PayrollRun.objects.create(
            name="Nov CF5", period_start=date(2026, 11, 1), period_end=date(2026, 11, 30), status=PayrollRunStatus.DRAFT
        )
        PayrollService.run_payroll_for_employee(run_nov, m, other_deduction=Decimal("27000.00"))
        PayrollRun.objects.filter(pk=run_nov.pk).update(status=PayrollRunStatus.APPROVED_LOCKED)

        # Dec DRAFT takes the carry, but Nov carry is still pending until Dec is locked/disbursed
        run_dec = PayrollRun.objects.create(
            name="Dec Draft CF5", period_start=date(2026, 12, 1), period_end=date(2026, 12, 31), status=PayrollRunStatus.DRAFT
        )
        calcs_draft = PayrollService.sync_payroll_inputs(run_dec, user=self.admin)
        c_draft = next(c for c in calcs_draft if c.employee_id == m.id)
        self.assertEqual(c_draft.net_payable, Decimal("23000"))
        self.assertEqual(c_draft.structure_snapshot["carry_forward_from_run_id"], run_nov.id)

        pending_while_draft = PayrollService.get_pending_carry_forwards(run_dec)
        self.assertTrue(any(item["employee"].id == m.id and item["from_run"].id == run_nov.id for item in pending_while_draft))

        # Delete Dec draft -> Nov carry is still pending and can be taken by another run
        run_dec.delete()
        run_dec2 = PayrollRun.objects.create(
            name="Dec Review CF5", period_start=date(2026, 12, 1), period_end=date(2026, 12, 31), status=PayrollRunStatus.REVIEW
        )
        pending_after_delete = PayrollService.get_pending_carry_forwards(run_dec2)
        self.assertTrue(any(item["employee"].id == m.id and item["from_run"].id == run_nov.id for item in pending_after_delete))

        # Dec in REVIEW re-synced twice -> deduction 2,000 once, never 4,000
        calcs_rev1 = PayrollService.sync_payroll_inputs(run_dec2, user=self.admin)
        c_rev1 = next(c for c in calcs_rev1 if c.employee_id == m.id)
        self.assertEqual(c_rev1.net_payable, Decimal("23000"))

        calcs_rev2 = PayrollService.sync_payroll_inputs(run_dec2, user=self.admin)
        c_rev2 = next(c for c in calcs_rev2 if c.employee_id == m.id)
        self.assertEqual(c_rev2.net_payable, Decimal("23000"))
        self.assertEqual(c_rev2.total_deductions, Decimal("2000.00"))
        self.assertEqual(c_rev2.structure_snapshot["carry_forward_from_run_id"], run_nov.id)

        # Lock Dec -> Nov carry is no longer pending
        PayrollRun.objects.filter(pk=run_dec2.pk).update(status=PayrollRunStatus.APPROVED_LOCKED)
        pending_after_lock = PayrollService.get_pending_carry_forwards(run_dec2)
        self.assertFalse(any(item["employee"].id == m.id and item["from_run"].id == run_nov.id for item in pending_after_lock))
        print(f"\n[CARRY CONSUMED EXAMPLE] review_resync_net={c_rev2.net_payable}, pending_while_draft=True, pending_after_lock=False")

    def test_pdf_shows_salary_segments_only_when_more_than_one_segment(self):
        from io import BytesIO
        from pypdf import PdfReader
        from apps.payroll.reports import generate_payslip_pdf

        m, _ = self._make_emp("CF-PDF-SEG", gross=Decimal("30000.00"))
        run_nov = PayrollRun.objects.create(
            name="Nov Seg PDF", period_start=date(2026, 11, 1), period_end=date(2026, 11, 30), status=PayrollRunStatus.DRAFT
        )
        calc = PayrollService.run_payroll_for_employee(run_nov, m)

        # Single segment -> no segment line on the PDF
        pdf_single = generate_payslip_pdf(calc)
        text_single = "\n".join(page.extract_text() or "" for page in PdfReader(BytesIO(pdf_single)).pages)
        self.assertNotIn("Salary Segments:", text_single)

        # Multi-segment (>1) -> shows "1–15 Nov @ 30,000 · 16–30 Nov @ 36,000"
        snap = dict(calc.structure_snapshot or {})
        snap["segments"] = [
            {"from": "2026-11-01", "to": "2026-11-15", "days": 15, "gross": "30000.00", "structure": "Standard"},
            {"from": "2026-11-16", "to": "2026-11-30", "days": 15, "gross": "36000.00", "structure": "Promo"},
        ]
        calc.structure_snapshot = snap
        calc.save(update_fields=["structure_snapshot"])

        pdf_multi = generate_payslip_pdf(calc)
        text_multi = "\n".join(page.extract_text() or "" for page in PdfReader(BytesIO(pdf_multi)).pages)
        self.assertIn("Salary Segments: 1–15 Nov @ 30,000 · 16–30 Nov @ 36,000", text_multi)
        print(f"\n[PDF SEGMENTS EXAMPLE] {calc.salary_segments_display}")


class NoLoginEmployeePayrollTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch = Branch.objects.create(name="HQ-NoLogin", latitude=23.8103, longitude=90.4125)
        cls.dept = Department.objects.create(name="Operations", is_global=True)
        cls.desig = Designation.objects.create(name="Cleaner", is_active=True)
        cls.admin = User.objects.create_superuser(email="admin_nologin@example.com", password="pass")
        cls.struct = SalaryStructure.objects.create(name="CashStruct")
        comp = SalaryComponent.objects.create(code="BASIC_NL", name="Basic", type=SalaryComponentType.EARNING)
        SalaryStructureComponent.objects.create(
            salary_structure=cls.struct,
            salary_component=comp,
            value_type=SalaryComponentValueType.PERCENTAGE,
            value=Decimal("100.00"),
        )

    def _attest_present(self, profile, start_date, end_date):
        curr = start_date
        while curr <= end_date:
            AttendanceCoverageRecord.objects.update_or_create(
                employee=profile,
                date=curr,
                defaults={"coverage_state": "complete", "attestation_source": "test"},
            )
            if curr.weekday() != 4:
                ci = timezone.make_aware(datetime.combine(curr, datetime.strptime("09:00", "%H:%M").time()))
                Attendance.objects.create(
                    employee=profile,
                    date=curr,
                    attendance_type="check_in",
                    type="office",
                    status="on_time",
                    check_in_time=ci,
                    check_out_time=ci + timedelta(hours=8),
                    total_hours=8.0,
                )
            curr += timedelta(days=1)

    def test_cleaner_without_login_included_in_nov_payroll_and_two_blank_phones_ok(self):
        from apps.employees.forms import EmployeeMasterForm

        form1 = EmployeeMasterForm(data={
            "employee_number": "CLN-001",
            "first_name": "Karim",
            "last_name": "Cleaner",
            "phone": "",
            "branch": self.branch.pk,
            "department": self.dept.pk,
            "designation": self.desig.pk,
            "joined_date": "2026-11-01",
            "status": EmployeeStatus.ACTIVE,
            "payment_method": "cash",
        })
        self.assertTrue(form1.is_valid(), form1.errors)
        cleaner1 = form1.save()

        form2 = EmployeeMasterForm(data={
            "employee_number": "CLN-002",
            "first_name": "Rahim",
            "last_name": "Guard",
            "phone": "",
            "branch": self.branch.pk,
            "department": self.dept.pk,
            "designation": self.desig.pk,
            "joined_date": "2026-11-01",
            "status": EmployeeStatus.ACTIVE,
            "payment_method": "cash",
        })
        self.assertTrue(form2.is_valid(), form2.errors)
        cleaner2 = form2.save()

        p1 = EmployeeProfile.objects.get(master_employee=cleaner1)
        p2 = EmployeeProfile.objects.get(master_employee=cleaner2)
        self.assertIsNone(p1.user)
        self.assertIsNone(p2.user)
        self.assertEqual(p1.phone, "")
        self.assertEqual(p2.phone, "")

        EmployeeSalaryAssignment.objects.create(
            employee=cleaner1,
            salary_structure=self.struct,
            gross_salary=Decimal("12000.00"),
            payment_mode=PaymentMode.CASH,
            effective_from=date(2026, 11, 1),
        )
        self._attest_present(p1, date(2026, 11, 1), date(2026, 11, 30))

        # Normal staff member with login
        staff_user = User.objects.create_user(email="staff_nl@example.com", password="pass", role="staff")
        staff_emp = Employee.objects.create(
            user=staff_user,
            employee_number="STF-001",
            first_name="Normal",
            last_name="Staff",
            phone="01799000001",
            branch=self.branch,
            department=self.dept,
            designation=self.desig,
            joined_date=date(2026, 11, 1),
            status=EmployeeStatus.ACTIVE,
            weekly_holiday_policy="",
        )
        from apps.employees.reconciliation import ensure_legacy_profile_for_employee
        staff_prof, _ = ensure_legacy_profile_for_employee(staff_emp)
        EmployeeSalaryAssignment.objects.create(
            employee=staff_emp,
            salary_structure=self.struct,
            gross_salary=Decimal("25000.00"),
            payment_mode=PaymentMode.BANK,
            effective_from=date(2026, 11, 1),
        )
        self._attest_present(staff_prof, date(2026, 11, 1), date(2026, 11, 30))

        run_nov = PayrollRun.objects.create(
            name="Nov NoLogin Run",
            period_start=date(2026, 11, 1),
            period_end=date(2026, 11, 30),
            status=PayrollRunStatus.DRAFT,
        )
        calcs = PayrollService.sync_payroll_inputs(run_nov, user=self.admin)
        calc_cleaner = next(c for c in calcs if c.employee_id == cleaner1.id)
        calc_staff = next(c for c in calcs if c.employee_id == staff_emp.id)

        self.assertEqual(calc_cleaner.net_payable, Decimal("12000"))
        self.assertEqual(calc_cleaner.cash_payable, Decimal("12000.00"))
        self.assertEqual(calc_staff.net_payable, Decimal("25000"))
        print(
            f"\n[NO-LOGIN PAYROLL EXAMPLE] {cleaner1.get_full_name()} (user={p1.user}, phone={p1.phone!r}): "
            f"net={calc_cleaner.net_payable}, cash={calc_cleaner.cash_payable}"
        )

    def test_employee_gets_login_later_reuses_same_profile_no_duplicate(self):
        from apps.employees.reconciliation import ensure_legacy_profile_for_employee

        emp = Employee.objects.create(
            employee_number="LATE-LOGIN-1",
            first_name="Late",
            last_name="Login",
            phone="",
            branch=self.branch,
            joined_date=date(2026, 11, 1),
            status=EmployeeStatus.ACTIVE,
        )
        prof_before, created = ensure_legacy_profile_for_employee(emp)
        self.assertTrue(created)
        self.assertIsNone(prof_before.user)

        new_user = User.objects.create_user(email="latelogin@example.com", password="pass", role="staff")
        emp.user = new_user
        emp.save()
        prof_after, created2 = ensure_legacy_profile_for_employee(emp)

        self.assertFalse(created2)
        self.assertEqual(prof_after.pk, prof_before.pk)
        self.assertEqual(prof_after.user_id, new_user.id)
        self.assertEqual(EmployeeProfile.objects.filter(master_employee=emp).count(), 1)

    def test_backfill_migration_idempotent_and_clears_payroll_run_alert(self):
        import importlib
        from django.apps import apps as django_apps
        from django.db import connection
        from django.urls import reverse

        mig = importlib.import_module("apps.employees.migrations.0040_backfill_missing_employee_profiles")

        emp = Employee.objects.create(
            employee_number="MIG-001",
            first_name="Missing",
            last_name="Profile",
            phone="",
            branch=self.branch,
            joined_date=date(2026, 11, 1),
            status=EmployeeStatus.ACTIVE,
        )
        EmployeeSalaryAssignment.objects.create(
            employee=emp,
            salary_structure=self.struct,
            gross_salary=Decimal("12000.00"),
            payment_mode=PaymentMode.CASH,
            effective_from=date(2026, 11, 1),
        )
        run = PayrollRun.objects.create(
            name="Nov Alert Run",
            period_start=date(2026, 11, 1),
            period_end=date(2026, 11, 30),
            status=PayrollRunStatus.DRAFT,
        )

        # Before migration: Cotton alert is shown with employee name
        self.client.force_login(self.admin)
        resp_before = self.client.get(reverse("payroll:payroll_run_detail", kwargs={"pk": run.pk}))
        self.assertEqual(resp_before.status_code, 200)
        self.assertContains(resp_before, "These employees have a salary assignment but no attendance profile")
        self.assertContains(resp_before, "Missing Profile")

        # Run data migration twice (must be idempotent)
        mig.backfill_missing_profiles(django_apps, None)
        mig.backfill_missing_profiles(django_apps, None)

        self.assertEqual(EmployeeProfile.objects.filter(master_employee=emp).count(), 1)

        # After migration: alert is empty / not rendered
        resp_after = self.client.get(reverse("payroll:payroll_run_detail", kwargs={"pk": run.pk}))
        self.assertEqual(resp_after.status_code, 200)
        self.assertNotContains(resp_after, "These employees have a salary assignment but no attendance profile")


class PaymentDestinationSplitTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch = Branch.objects.create(name="HQ-MFS", latitude=23.8103, longitude=90.4125)
        cls.dept = Department.objects.create(name="Engineering", is_global=True)
        cls.desig = Designation.objects.create(name="Engineer", is_active=True)
        cls.admin = User.objects.create_superuser(email="admin_mfs@example.com", password="pass")
        cls.struct = SalaryStructure.objects.create(name="MfsStruct")
        comp = SalaryComponent.objects.create(code="BASIC_MFS", name="Basic", type=SalaryComponentType.EARNING)
        SalaryStructureComponent.objects.create(
            salary_structure=cls.struct,
            salary_component=comp,
            value_type=SalaryComponentValueType.PERCENTAGE,
            value=Decimal("100.00"),
        )

    def _make_emp_with_profile(self, code, first, last, gross, payment_mode=PaymentMode.BANK, bank_limit=Decimal("0.00")):
        emp = Employee.objects.create(
            employee_number=code,
            first_name=first,
            last_name=last,
            phone="",
            branch=self.branch,
            department=self.dept,
            designation=self.desig,
            joined_date=date(2026, 11, 1),
            status=EmployeeStatus.ACTIVE,
            weekly_holiday_policy="",
        )
        from apps.employees.reconciliation import ensure_legacy_profile_for_employee
        prof, _ = ensure_legacy_profile_for_employee(emp)
        EmployeeSalaryAssignment.objects.create(
            employee=emp,
            salary_structure=self.struct,
            gross_salary=gross,
            payment_mode=payment_mode,
            bank_limit=bank_limit,
            effective_from=date(2026, 11, 1),
        )
        curr = date(2026, 11, 1)
        while curr <= date(2026, 11, 30):
            AttendanceCoverageRecord.objects.update_or_create(
                employee=prof,
                date=curr,
                defaults={"coverage_state": "complete", "attestation_source": "test"},
            )
            if curr.weekday() != 4:
                ci = timezone.make_aware(datetime.combine(curr, datetime.strptime("09:00", "%H:%M").time()))
                Attendance.objects.create(
                    employee=prof,
                    date=curr,
                    attendance_type="check_in",
                    type="office",
                    status="on_time",
                    check_in_time=ci,
                    check_out_time=ci + timedelta(hours=8),
                    total_hours=8.0,
                )
            curr += timedelta(days=1)
        return emp

    def test_mfs_and_split_destinations_zero_out_and_fallback_warning(self):
        from apps.payroll.models import PayrollPaymentDestination, PaymentType, MFSProvider
        from apps.payroll.payment_destination_service import PayrollPaymentDestinationService
        from apps.payroll.reports import _resolve_bank_and_mfs_rows, export_payroll_register_csv, generate_payslip_pdf
        from django.urls import reverse
        from io import BytesIO
        from pypdf import PdfReader

        # 1. Sumi: bKash destination, net 18,000 -> mfs 18,000, bank 0, cash 0
        sumi = self._make_emp_with_profile("MFS-SUMI", "Sumi", "Akter", Decimal("18000.00"), payment_mode=PaymentMode.BANK)
        PayrollPaymentDestinationService.save_destination(
            employee=sumi,
            payment_type=PaymentType.MFS,
            data={"mfs_provider": MFSProvider.BKASH, "wallet_number": "01711223344"},
            actor=self.admin,
        )

        # 2. Rahim: split, bank_limit 20,000, net 25,000, has bKash -> bank 20,000, MFS 5,000
        rahim = self._make_emp_with_profile("MFS-RAHIM", "Rahim", "Uddin", Decimal("25000.00"), payment_mode=PaymentMode.CASH, bank_limit=Decimal("20000.00"))
        PayrollPaymentDestinationService.save_destination(
            employee=rahim,
            payment_type=PaymentType.SPLIT,
            data={
                "bank_name": "DBBL",
                "branch_name": "Gulshan",
                "account_holder_name": "Rahim Uddin",
                "account_number": "12345678901",
                "mfs_provider": MFSProvider.BKASH,
                "wallet_number": "01811223344",
            },
            actor=self.admin,
        )

        # 3. No destination and no assignment payment_mode -> cash + warning in sync_summary
        no_mode = self._make_emp_with_profile("MFS-NOMODE", "NoMode", "Staff", Decimal("10000.00"), payment_mode="")

        run = PayrollRun.objects.create(
            name="Nov MFS Run",
            period_start=date(2026, 11, 1),
            period_end=date(2026, 11, 30),
            status=PayrollRunStatus.DRAFT,
        )
        calcs = PayrollService.sync_payroll_inputs(run, user=self.admin)
        c_sumi = next(c for c in calcs if c.employee_id == sumi.id)
        c_rahim = next(c for c in calcs if c.employee_id == rahim.id)
        c_nomode = next(c for c in calcs if c.employee_id == no_mode.id)

        self.assertEqual(c_sumi.mfs_payable, Decimal("18000.00"))
        self.assertEqual(c_sumi.bank_payable, Decimal("0.00"))
        self.assertEqual(c_sumi.cash_payable, Decimal("0.00"))
        self.assertEqual(c_sumi.bank_payable + c_sumi.mfs_payable + c_sumi.cash_payable, c_sumi.net_payable)

        self.assertEqual(c_rahim.bank_payable, Decimal("20000.00"))
        self.assertEqual(c_rahim.mfs_payable, Decimal("5000.00"))
        self.assertEqual(c_rahim.cash_payable, Decimal("0.00"))
        self.assertEqual(c_rahim.bank_payable + c_rahim.mfs_payable + c_rahim.cash_payable, c_rahim.net_payable)

        self.assertEqual(c_nomode.cash_payable, Decimal("10000.00"))
        self.assertEqual(c_nomode.bank_payable, Decimal("0.00"))
        self.assertEqual(c_nomode.mfs_payable, Decimal("0.00"))
        run.refresh_from_db()
        self.assertTrue(any("MFS-NOMODE" in w for w in run.sync_summary.get("warnings", [])))

        # 4. Net 0 after zero_out -> all three payables 0
        c_zero = PayrollService.run_payroll_for_employee(run, sumi, other_deduction=Decimal("20000.00"))
        self.assertEqual(c_zero.net_payable, Decimal("0.00"))
        self.assertEqual(c_zero.bank_payable, Decimal("0.00"))
        self.assertEqual(c_zero.mfs_payable, Decimal("0.00"))
        self.assertEqual(c_zero.cash_payable, Decimal("0.00"))

        # Re-sync to restore Sumi's 18,000 for report checks
        calcs = PayrollService.sync_payroll_inputs(run, user=self.admin)
        c_sumi = next(c for c in calcs if c.employee_id == sumi.id)
        c_rahim = next(c for c in calcs if c.employee_id == rahim.id)

        # 5. Bank sheet excludes MFS amounts; MFS sheet has Sumi (18k) and Rahim (5k)
        bank_rows, mfs_rows = _resolve_bank_and_mfs_rows(calcs)
        self.assertEqual([r["employee_number"] for r in bank_rows], ["MFS-RAHIM"])
        self.assertEqual(bank_rows[0]["amount"], Decimal("20000.00"))
        mfs_map = {r["employee_number"]: r["amount"] for r in mfs_rows}
        self.assertEqual(mfs_map, {"MFS-SUMI": Decimal("18000.00"), "MFS-RAHIM": Decimal("5000.00")})

        # 6. Register CSV, PDF payslip, and web views show MFS
        csv_text = export_payroll_register_csv(run, calcs).decode("utf-8")
        self.assertIn("MFS Payable", csv_text)
        self.assertIn("18000.00", csv_text)

        pdf_bytes = generate_payslip_pdf(c_rahim)
        pdf_text = "\n".join(page.extract_text() or "" for page in PdfReader(BytesIO(pdf_bytes)).pages)
        self.assertIn("MFS: BDT 5,000.00", pdf_text)

        self.client.force_login(self.admin)
        resp_detail = self.client.get(reverse("payroll:payroll_run_detail", kwargs={"pk": run.pk}))
        self.assertContains(resp_detail, "MFS: 23000")
        resp_reg = self.client.get(reverse("payroll:payroll_register", kwargs={"pk": run.pk}))
        self.assertContains(resp_reg, "MFS Pay")
        self.assertContains(resp_reg, "18000.00")

        print(
            f"\n[MFS PAYABLE EXAMPLE] Sumi(bKash): bank={c_sumi.bank_payable}, mfs={c_sumi.mfs_payable}, cash={c_sumi.cash_payable} | "
            f"Rahim(Split): bank={c_rahim.bank_payable}, mfs={c_rahim.mfs_payable}, cash={c_rahim.cash_payable}"
        )

    def test_audit_payment_destinations_command_and_run_detail_alert(self):
        from io import StringIO
        from django.core.management import call_command
        from django.urls import reverse
        from apps.payroll.models import PaymentType
        from apps.payroll.payment_destination_service import PayrollPaymentDestinationService

        # Sumi: assignment cash, destination bank -> mismatch
        sumi = self._make_emp_with_profile("AUD-SUMI", "Sumi", "Audit", Decimal("18000.00"), payment_mode=PaymentMode.CASH)
        PayrollPaymentDestinationService.save_destination(
            employee=sumi,
            payment_type=PaymentType.BANK,
            data={"bank_name": "DBBL", "account_holder_name": "Sumi Audit", "account_number": "1234567890"},
            actor=self.admin,
        )

        # Rahim: both split -> not listed
        rahim = self._make_emp_with_profile("AUD-RAHIM", "Rahim", "Audit", Decimal("25000.00"), payment_mode=PaymentMode.SPLIT, bank_limit=Decimal("20000.00"))
        PayrollPaymentDestinationService.save_destination(
            employee=rahim,
            payment_type=PaymentType.SPLIT,
            data={"bank_name": "DBBL", "account_holder_name": "Rahim Audit", "account_number": "1234567891"},
            actor=self.admin,
        )

        # No destination -> not a mismatch
        self._make_emp_with_profile("AUD-NODEST", "NoDest", "Audit", Decimal("15000.00"), payment_mode=PaymentMode.CASH)

        out = StringIO()
        call_command("audit_payment_destinations", stdout=out)
        output_text = out.getvalue()
        self.assertIn("AUD-SUMI", output_text)
        self.assertIn("assignment=cash", output_text)
        self.assertIn("destination=bank", output_text)
        self.assertNotIn("AUD-RAHIM", output_text)
        self.assertNotIn("AUD-NODEST", output_text)
        print(f"\n[AUDIT PAYMENT DESTINATIONS OUTPUT]\n{output_text.strip()}")

        run = PayrollRun.objects.create(
            name="Nov Audit Alert",
            period_start=date(2026, 11, 1),
            period_end=date(2026, 11, 30),
            status=PayrollRunStatus.DRAFT,
        )
        self.client.force_login(self.admin)
        resp_mismatch = self.client.get(reverse("payroll:payroll_run_detail", kwargs={"pk": run.pk}))
        self.assertContains(resp_mismatch, "audit_payment_destinations")
        self.assertContains(resp_mismatch, "AUD-SUMI")
        self.assertNotContains(resp_mismatch, "AUD-RAHIM")

        # Fix Sumi's assignment to bank -> 0 mismatches -> no alert
        sumi.salary_assignments.update(payment_mode=PaymentMode.BANK)
        resp_clean = self.client.get(reverse("payroll:payroll_run_detail", kwargs={"pk": run.pk}))
        self.assertNotContains(resp_clean, "audit_payment_destinations")
