from datetime import date, time
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.attendance.models import (
    AttendanceCoverageRecord,
    OvertimeRequest,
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
from apps.payroll.configuration_service import AbsenceDivisorMode, PayrollConfigurationService
from apps.payroll.models import (
    EmployeeSalaryAssignment,
    PaymentMode,
    PayrollConfiguration,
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


class HalfDayLeaveAndOTRulesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.tenant = Tenant.objects.create(name="OT Test Tenant", slug="ot-test-tenant")
        cls.admin = User.objects.create_superuser(
            email="ot_rules_admin@example.com", password="Password123!"
        )
        cls.branch = Branch.objects.create(
            name="OT Branch", latitude=23.81, longitude=90.41, radius_meters=200
        )
        cls.schedule, _ = OfficeSchedule.objects.update_or_create(
            branch=cls.branch,
            defaults={
                "office_start_time": time(9, 0),
                "office_end_time": time(18, 0),
                "working_days": ["saturday", "sunday", "monday", "tuesday", "wednesday", "thursday"],
            },
        )
        cls.branch_no_sched = Branch.objects.create(
            name="No Sched Branch", latitude=23.82, longitude=90.42, radius_meters=200
        )
        OfficeSchedule.objects.filter(branch=cls.branch_no_sched).delete()
        cls.dept = Department.objects.create(name="OT Dept", is_global=True)
        cls.desig = Designation.objects.create(name="OT Officer")

        cls.basic = SalaryComponent.objects.create(
            name="Basic",
            code="OT_BASIC",
            type=SalaryComponentType.EARNING,
            value_type=SalaryComponentValueType.PERCENTAGE,
            value=Decimal("100.00"),
            is_active=True,
        )
        cls.struct = SalaryStructure.objects.create(name="OT Standard", is_active=True)
        SalaryStructureComponent.objects.create(
            salary_structure=cls.struct,
            salary_component=cls.basic,
            value_type=SalaryComponentValueType.PERCENTAGE,
            value=Decimal("100.00"),
        )
        cls.leave_type = LeaveType.objects.create(
            name="Unpaid Half Leave",
            deduction_percent=Decimal("100.00"),
        )

    def _make_emp(self, num, branch=None, shift="Day Shift", overtime_policy="Standard Overtime (1.5x)", tenant=None):
        b = branch or self.branch
        u = User.objects.create_user(email=f"{num.lower()}@example.com", password="pass")
        emp = Employee.objects.create(
            user=u,
            employee_number=num,
            first_name=num,
            last_name="Emp",
            branch=b,
            department=self.dept,
            designation=self.desig,
            joined_date=date(2026, 1, 1),
            status=EmployeeStatus.ACTIVE,
            shift=shift,
            overtime_policy=overtime_policy,
            weekly_holiday_policy="friday",
        )
        prof = EmployeeProfile.objects.create(
            user=u,
            master_employee=emp,
            employee_id=num,
            full_name=f"{num} Emp",
            branch=b,
            department=self.dept,
            designation=self.desig,
            joined_date=date(2026, 1, 1),
        )
        EmployeeSalaryAssignment.objects.create(
            employee=emp,
            salary_structure=self.struct,
            gross_salary=Decimal("30000.00"),
            payment_mode=PaymentMode.BANK,
            effective_from=date(2026, 1, 1),
        )
        return emp, prof

    def _attest_coverage(self, prof, d1, d2):
        curr = d1
        from datetime import timedelta
        while curr <= d2:
            AttendanceCoverageRecord.objects.get_or_create(
                employee=prof, date=curr, defaults={"coverage_state": "complete"}
            )
            curr += timedelta(days=1)

    def test_multiday_half_day_leave_uses_real_per_day_weight(self):
        emp, prof = self._make_emp("LV-1")
        p_start, p_end = date(2026, 11, 10), date(2026, 11, 11)
        self._attest_coverage(prof, p_start, p_end)

        LeaveRequest.objects.create(
            employee=prof,
            leave_type=self.leave_type,
            start_date=date(2026, 11, 10),
            end_date=date(2026, 11, 11),
            number_of_days=Decimal("1.5"),
            reason="1.5 days across 2 days",
            status="approved",
        )

        run = PayrollRun.objects.create(
            name="Half-day Multi Run",
            period_start=p_start,
            period_end=p_end,
            status=PayrollRunStatus.DRAFT,
        )
        calcs = PayrollService.sync_payroll_inputs(run, user=self.admin)
        self.assertEqual(len(calcs), 1)
        self.assertEqual(calcs[0].source_total_approved_leave_days, Decimal("1.50"))
        self.assertEqual(calcs[0].unpaid_absent_days, Decimal("1.50"))

    def test_ot_nine_hour_shift_and_night_shift_22_to_06(self):
        emp9, prof9 = self._make_emp("OT-9H", shift="09:00-18:00")
        p_start, p_end = date(2026, 11, 10), date(2026, 11, 10)
        self._attest_coverage(prof9, p_start, p_end)

        OvertimeRequest.objects.create(
            employee=prof9,
            date=date(2026, 11, 10),
            ot_minutes=240,  # 4 hours
            status="approved",
        )

        run = PayrollRun.objects.create(
            name="9H OT Run",
            period_start=p_start,
            period_end=p_end,
            status=PayrollRunStatus.DRAFT,
            configuration_snapshot={"working_day_basis": "fixed_30", "overtime_multiplier": "1.50"},
        )
        calcs = PayrollService.sync_payroll_inputs(run, user=self.admin)
        self.assertEqual(len(calcs), 1)
        # 30000 / (30 * 9) * 1.5 * 4 = 666.67
        self.assertEqual(calcs[0].ot_amount, Decimal("666.67"))

        # Night shift 22:00-06:00 -> 8.00 hours (never negative)
        emp_night, _ = self._make_emp("OT-NIGHT", shift="22:00-06:00")
        night_hours, night_warn = PayrollService._resolve_shift_hours(emp_night)
        self.assertEqual(night_hours, Decimal("8.00"))
        self.assertIsNone(night_warn)

        print(
            f"\n[LEAVE & OT EXAMPLE] 9h shift 4h OT={calcs[0].ot_amount} | "
            f"night shift (22:00-06:00)={night_hours}h"
        )

    def test_ot_blank_or_none_policy_pays_with_warning_and_no_ot_skips(self):
        emp_blank, prof_blank = self._make_emp("OT-BLK", overtime_policy="")
        emp_none, prof_none = self._make_emp("OT-NON", overtime_policy="none")
        emp_no, prof_no = self._make_emp("OT-NO", overtime_policy="no_ot")
        p_start, p_end = date(2026, 11, 10), date(2026, 11, 10)
        for p in (prof_blank, prof_none, prof_no):
            self._attest_coverage(p, p_start, p_end)
            OvertimeRequest.objects.create(
                employee=p, date=p_start, ot_minutes=120, status="approved"
            )

        run = PayrollRun.objects.create(
            name="OT Policy Run",
            period_start=p_start,
            period_end=p_end,
            status=PayrollRunStatus.DRAFT,
            configuration_snapshot={"working_day_basis": "fixed_30", "overtime_multiplier": "1.50"},
        )
        calcs = {c.employee_id: c for c in PayrollService.sync_payroll_inputs(run, user=self.admin)}
        self.assertGreater(calcs[emp_blank.id].ot_amount, Decimal("0.00"))
        self.assertGreater(calcs[emp_none.id].ot_amount, Decimal("0.00"))
        self.assertEqual(calcs[emp_no.id].ot_amount, Decimal("0.00"))

        run.refresh_from_db()
        warnings = run.sync_summary.get("warnings", [])
        self.assertTrue(any("OT-BLK" in w for w in warnings), f"Warnings: {warnings}")
        self.assertTrue(any("OT-NON" in w for w in warnings), f"Warnings: {warnings}")

    def test_edge_cases_holiday_ot_counted_once_and_no_shift_times_fallback_with_warning(self):
        emp, prof = self._make_emp("OT-HOL", branch=self.branch_no_sched, shift="")
        hol_date = date(2026, 11, 10)
        Holiday.objects.create(date=hol_date, name="Special Holiday", branch=self.branch_no_sched)
        self._attest_coverage(prof, hol_date, hol_date)
        OvertimeRequest.objects.create(
            employee=prof, date=hol_date, ot_minutes=240, status="approved"
        )

        run = PayrollRun.objects.create(
            name="Holiday OT Run",
            period_start=hol_date,
            period_end=hol_date,
            status=PayrollRunStatus.DRAFT,
            configuration_snapshot={"working_day_basis": "fixed_30", "overtime_multiplier": "1.50"},
        )
        calcs = PayrollService.sync_payroll_inputs(run, user=self.admin)
        self.assertEqual(len(calcs), 1)
        self.assertEqual(calcs[0].ot_hours, Decimal("4.00"))
        # Fallback 8h -> 30000 / (30 * 8) * 1.5 * 4 = 750.00
        self.assertEqual(calcs[0].ot_amount, Decimal("750.00"))
        run.refresh_from_db()
        warnings = run.sync_summary.get("warnings", [])
        self.assertTrue(any("falling back to 8.00 hours/day" in w for w in warnings), f"Warnings: {warnings}")

    def test_simulate_payroll_uses_real_divisor_and_shift_hours(self):
        emp, _ = self._make_emp("SIM-1", shift="09:00-18:00")
        PayrollConfiguration.objects.create(
            tenant=self.tenant,
            working_day_basis=AbsenceDivisorMode.CALENDAR_DAYS,
            overtime_multiplier=Decimal("1.50"),
            is_active=True,
        )
        sim = PayrollConfigurationService.simulate_payroll(
            tenant=self.tenant,
            user=self.admin,
            sample_employees=[emp],
        )
        self.assertEqual(len(sim["sample_breakdowns"]), 1)
        from datetime import timedelta
        from django.utils import timezone
        today = timezone.localdate()
        p_start = today.replace(day=1)
        p_end = (p_start.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
        expected_days = (p_end - p_start).days + 1
        expected_ot = (
            (Decimal("30000.00") / (Decimal(str(expected_days)) * Decimal("9.00")))
            * Decimal("1.50")
            * Decimal("4.00")
        ).quantize(Decimal("0.01"))
        self.assertEqual(Decimal(sim["sample_breakdowns"][0]["ot_amount"]), expected_ot)
