from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext

from apps.branches.models import Branch
from apps.employees.models import Department, Designation, Employee, EmployeeProfile, EmployeeStatus
from apps.payroll.models import (
    EmployeeSalaryAssignment,
    NegativeNetPayPolicy,
    PaymentMode,
    PayrollRun,
    PayrollRunStatus,
    ProrationMethod,
    RoundingRule,
    SalaryComponent,
    SalaryComponentType,
    SalaryComponentValueType,
    SalaryStructure,
    SalaryStructureComponent,
)
from apps.payroll.services import PayrollCalculationEngine, PayrollService

User = get_user_model()


class PayrollPolicyEffectivenessTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_superuser(
            email="pol_adm@example.com", password="Password123!", role="admin"
        )
        cls.branch = Branch.objects.create(
            name="Policy Branch", latitude=23.81, longitude=90.41, radius_meters=200
        )
        cls.dept = Department.objects.create(name="Policy Dept", is_global=True)
        cls.desig = Designation.objects.create(name="Policy Officer")

        cls.basic_comp = SalaryComponent.objects.create(
            name="Basic",
            code="BASIC",
            type=SalaryComponentType.EARNING,
            value_type=SalaryComponentValueType.PERCENTAGE,
            value=Decimal("100.00"),
            is_active=True,
        )
        cls.structure = SalaryStructure.objects.create(name="Flat 100%", is_active=True)
        SalaryStructureComponent.objects.create(
            salary_structure=cls.structure,
            salary_component=cls.basic_comp,
            value_type=SalaryComponentValueType.PERCENTAGE,
            value=Decimal("100.00"),
        )

    def _make_emp(self, num, joined_date=date(2025, 1, 1), gross=Decimal("30000.40")):
        user = User.objects.create_user(
            email=f"{num.lower()}@example.com", password="Password123!", role="staff"
        )
        emp = Employee.objects.create(
            user=user,
            employee_number=num,
            first_name="Test",
            last_name=num,
            phone=f"0179{num[-4:].zfill(7)}",
            branch=self.branch,
            department=self.dept,
            designation=self.desig,
            joined_date=joined_date,
            status=EmployeeStatus.ACTIVE,
        )
        EmployeeProfile.objects.create(
            user=user,
            master_employee=emp,
            employee_id=num,
            full_name=f"Test {num}",
            phone=emp.phone,
            branch=self.branch,
            joined_date=joined_date,
            is_active=True,
        )
        EmployeeSalaryAssignment.objects.create(
            employee=emp,
            salary_structure=self.structure,
            gross_salary=gross,
            effective_from=date(2025, 1, 1),
            payment_mode=PaymentMode.BANK,
        )
        return emp

    def test_1_rounding_rules_preserve_two_decimal_and_integer_modes(self):
        emp = self._make_emp("POL-001", gross=Decimal("30000.40"))
        run_2d = PayrollRun.objects.create(
            name="Two Decimal Run",
            period_start=date(2025, 10, 1),
            period_end=date(2025, 10, 31),
            status=PayrollRunStatus.DRAFT,
            configuration_snapshot={"rounding_rule": RoundingRule.TWO_DECIMAL},
        )
        with CaptureQueriesContext(connection) as ctx:
            calc_2d = PayrollService.run_payroll_for_employee(run_2d, emp)
        self.assertLessEqual(len(ctx.captured_queries), 25)
        self.assertEqual(calc_2d.net_payable, Decimal("30000.40"))

        run_up = PayrollRun.objects.create(
            name="Round Up Run",
            period_start=date(2025, 11, 1),
            period_end=date(2025, 11, 30),
            status=PayrollRunStatus.DRAFT,
            configuration_snapshot={"rounding_rule": RoundingRule.ROUND_UP},
        )
        calc_up = PayrollService.run_payroll_for_employee(run_up, emp)
        self.assertEqual(calc_up.net_payable, Decimal("30001"))

        run_down = PayrollRun.objects.create(
            name="Round Down Run",
            period_start=date(2025, 12, 1),
            period_end=date(2025, 12, 31),
            status=PayrollRunStatus.DRAFT,
            configuration_snapshot={"rounding_rule": RoundingRule.ROUND_DOWN},
        )
        calc_down = PayrollService.run_payroll_for_employee(run_down, emp)
        self.assertEqual(calc_down.net_payable, Decimal("30000"))

        # Default (nearest_integer) preserves 30000 for .40
        res_default = PayrollCalculationEngine.calculate_employee_payroll(
            gross_salary=Decimal("30000.40"),
            structure_components_list=[{
                "code": "BASIC", "name": "Basic", "type": "earning",
                "value_type": "percentage", "value": Decimal("100.00"), "is_pf": False,
            }],
        )
        self.assertEqual(res_default["net_payable"], Decimal("30000"))

    def test_2_proration_calendar_working_and_none_with_inclusive_joining_day(self):
        # 10-day period: Oct 1..10; employee joins Oct 6 (inclusive -> 5 days: 6,7,8,9,10)
        emp = self._make_emp("POL-002", joined_date=date(2025, 10, 6), gross=Decimal("30000.00"))

        run_cal = PayrollRun.objects.create(
            name="Cal Prorate",
            period_start=date(2025, 10, 1),
            period_end=date(2025, 10, 10),
            status=PayrollRunStatus.DRAFT,
            configuration_snapshot={"proration_method": ProrationMethod.CALENDAR_DAYS},
        )
        calc_cal = PayrollService.run_payroll_for_employee(run_cal, emp)
        self.assertEqual(calc_cal.net_payable, Decimal("15000"))

        # Boundary: joining on the final day (Oct 10) counts as 1 inclusive day -> 1/10 * 30000 = 3000
        emp_last = self._make_emp("POL-002B", joined_date=date(2025, 10, 10), gross=Decimal("30000.00"))
        calc_last = PayrollService.run_payroll_for_employee(run_cal, emp_last)
        self.assertEqual(calc_last.net_payable, Decimal("3000"))

        # Working-days proration with 2 holidays in Oct 1..5 -> 8 working days total, 5 employed -> 5/8 = 18750
        class _DummySchedule:
            working_days = ["sunday", "monday", "tuesday", "wednesday", "thursday"]
            is_exempt = False

        period_dates = [date(2025, 10, d) for d in range(1, 11)]
        emp_rows = [
            {"date": d, "status": "not_employed" if d < date(2025, 10, 6) else "present"}
            for d in period_dates
        ]
        global_holidays = {date(2025, 10, 2), date(2025, 10, 3)}
        factor = PayrollService.compute_proration_factor(
            payroll_run=run_cal,
            employee=emp,
            proration_method=ProrationMethod.WORKING_DAYS,
            emp_rows=emp_rows,
            period_dates=period_dates,
            schedule=_DummySchedule(),
            branch_holidays={},
            global_holidays=global_holidays,
        )
        # Oct 1..10 2025 with Fri/Sat weekly off (Oct 3, 4, 10) + holidays (Oct 2, 3):
        # 6 working days total (1, 5, 6, 7, 8, 9), 4 employed working days (6, 7, 8, 9) -> 4/6
        self.assertEqual(factor, Decimal("4") / Decimal("6"))

        # Delete run_cal before creating run_none for the same Oct 1..10 period (unique period constraint)
        run_cal.delete()
        run_none = PayrollRun.objects.create(
            name="No Prorate",
            period_start=date(2025, 10, 1),
            period_end=date(2025, 10, 10),
            status=PayrollRunStatus.DRAFT,
            configuration_snapshot={"proration_method": ProrationMethod.NONE},
        )
        calc_none = PayrollService.run_payroll_for_employee(run_none, emp)
        self.assertEqual(calc_none.net_payable, Decimal("30000"))

    def test_3_negative_net_pay_policies_enforced_and_zero_out_fails_clearly(self):
        emp = self._make_emp("POL-003", gross=Decimal("10000.00"))

        # PREVENT_FINALIZE: allows calculation in DRAFT/REVIEW, blocks APPROVED_LOCKED
        run_prevent = PayrollRun.objects.create(
            name="Prevent Finalize Run",
            period_start=date(2025, 10, 1),
            period_end=date(2025, 10, 31),
            status=PayrollRunStatus.DRAFT,
            configuration_snapshot={"negative_net_pay_policy": NegativeNetPayPolicy.PREVENT_FINALIZE},
        )
        calc_neg = PayrollService.run_payroll_for_employee(
            run_prevent, emp, other_deduction=Decimal("12000.00")
        )
        self.assertEqual(calc_neg.net_payable, Decimal("-2000"))

        PayrollService.transition_payroll_status(run_prevent, PayrollRunStatus.REVIEW, self.admin)
        with self.assertRaises(ValidationError) as cm_prev:
            PayrollService.transition_payroll_status(run_prevent, PayrollRunStatus.APPROVED_LOCKED, self.admin)
        self.assertIn("POL-003", str(cm_prev.exception))
        run_prevent.refresh_from_db()
        self.assertEqual(run_prevent.status, PayrollRunStatus.REVIEW)

        # ALLOW_NEGATIVE: allows calculation AND finalization
        run_allow = PayrollRun.objects.create(
            name="Allow Negative Run",
            period_start=date(2025, 11, 1),
            period_end=date(2025, 11, 30),
            status=PayrollRunStatus.DRAFT,
            configuration_snapshot={"negative_net_pay_policy": NegativeNetPayPolicy.ALLOW_NEGATIVE},
        )
        calc_allow = PayrollService.run_payroll_for_employee(
            run_allow, emp, other_deduction=Decimal("12000.00")
        )
        self.assertEqual(calc_allow.net_payable, Decimal("-2000"))
        PayrollService.transition_payroll_status(run_allow, PayrollRunStatus.REVIEW, self.admin)
        PayrollService.transition_payroll_status(run_allow, PayrollRunStatus.APPROVED_LOCKED, self.admin)
        self.assertEqual(run_allow.status, PayrollRunStatus.APPROVED_LOCKED)

        # ZERO_OUT: sets net_payable=0 and stores negative remainder in carry_forward_amount
        run_zero = PayrollRun.objects.create(
            name="Zero Out Run",
            period_start=date(2025, 12, 1),
            period_end=date(2025, 12, 31),
            status=PayrollRunStatus.DRAFT,
            configuration_snapshot={"negative_net_pay_policy": NegativeNetPayPolicy.ZERO_OUT},
        )
        calc_zero = PayrollService.run_payroll_for_employee(run_zero, emp, other_deduction=Decimal("12000.00"))
        self.assertEqual(calc_zero.net_payable, Decimal("0.00"))
        self.assertEqual(calc_zero.carry_forward_amount, Decimal("2000.00"))
        self.assertEqual(calc_zero.bank_payable, Decimal("0.00"))
        self.assertEqual(calc_zero.cash_payable, Decimal("0.00"))

        calc_pos = PayrollService.run_payroll_for_employee(run_zero, emp, other_deduction=Decimal("0.00"))
        self.assertEqual(calc_pos.net_payable, Decimal("10000"))
        self.assertEqual(calc_pos.carry_forward_amount, Decimal("0.00"))

    def test_4_unsupported_policy_values_fail_clearly(self):
        emp = self._make_emp("POL-004", gross=Decimal("20000.00"))
        run_bad = PayrollRun.objects.create(
            name="Bad Policy Run",
            period_start=date(2025, 10, 1),
            period_end=date(2025, 10, 31),
            status=PayrollRunStatus.DRAFT,
            configuration_snapshot={"rounding_rule": "invented_rule"},
        )
        with self.assertRaises(ValidationError):
            PayrollService.run_payroll_for_employee(run_bad, emp)

    def test_5_calendar_proration_not_applied_twice_on_adjustment(self):
        """
        30,000 monthly salary, 30-day period (Apr 1..30), joining on day 16,
        1 unpaid eligible day -> 14,000; adding a 500 bonus adjustment -> 14,500
        (proration applied once, not twice).
        """
        from apps.payroll.models import PayrollAdjustment

        emp = self._make_emp("POL-005", joined_date=date(2025, 4, 16), gross=Decimal("30000.00"))
        bonus = SalaryComponent.objects.create(
            name="Spot Bonus",
            code="BONUS_PRORATE",
            type=SalaryComponentType.EARNING,
            value_type=SalaryComponentValueType.FIXED,
            value=Decimal("0.00"),
            is_active=True,
        )
        run = PayrollRun.objects.create(
            name="April 30-Day Proration",
            period_start=date(2025, 4, 1),
            period_end=date(2025, 4, 30),
            status=PayrollRunStatus.DRAFT,
            configuration_snapshot={
                "working_day_basis": "fixed_30",
                "overtime_multiplier": "1.50",
                "proration_method": ProrationMethod.CALENDAR_DAYS,
                "rounding_rule": RoundingRule.NEAREST_INTEGER,
            },
        )
        calc = PayrollService.run_payroll_for_employee(
            run,
            emp,
            unpaid_absent_days=Decimal("1.00"),
            absence_divisor=30,
            ot_multiplier=Decimal("1.50"),
        )
        self.assertEqual(calc.net_payable, Decimal("14000"))

        PayrollAdjustment.objects.create(
            payroll_run=run,
            employee=emp,
            component=bonus,
            amount=Decimal("500.00"),
            type=SalaryComponentType.EARNING,
            reason="Bonus",
            created_by=self.admin,
        )
        calc = PayrollService.recalculate_employee_for_adjustment(run, emp, calc)
        self.assertEqual(calc.net_payable, Decimal("14500"))
        self.assertEqual(calc.structure_snapshot["policy_snapshot"]["proration_factor"], "0.5")
