from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.accounts.engine import PermissionEngine
from apps.branches.models import Branch
from apps.employees.models import Department, Designation, Employee, EmployeeStatus
from apps.payroll.models import (
    EmployeePayrollCalculation,
    EmployeeSalaryAssignment,
    PaymentMode,
    PayrollAdjustment,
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


class PayrollAdjustmentSnapshotPreservationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_superuser(
            email="snap_adm@example.com", password="Password123!", role="admin"
        )
        cls.branch = Branch.objects.create(
            name="Snap Branch", latitude=23.81, longitude=90.41, radius_meters=200
        )
        cls.dept = Department.objects.create(name="Snap Dept", is_global=True)
        cls.desig = Designation.objects.create(name="Analyst")

        cls.basic_comp = SalaryComponent.objects.create(
            name="Basic",
            code="BASIC",
            type=SalaryComponentType.EARNING,
            value_type=SalaryComponentValueType.PERCENTAGE,
            value=Decimal("60.00"),
            is_active=True,
        )
        cls.hra_comp = SalaryComponent.objects.create(
            name="House Rent",
            code="HRA",
            type=SalaryComponentType.EARNING,
            value_type=SalaryComponentValueType.PERCENTAGE,
            value=Decimal("40.00"),
            is_active=True,
        )
        cls.bonus_comp = SalaryComponent.objects.create(
            name="Bonus",
            code="BONUS",
            type=SalaryComponentType.EARNING,
            value_type=SalaryComponentValueType.FIXED,
            value=Decimal("0.00"),
            is_active=True,
        )
        cls.ded_comp = SalaryComponent.objects.create(
            name="Penalty",
            code="PENALTY",
            type=SalaryComponentType.DEDUCTION,
            value_type=SalaryComponentValueType.FIXED,
            value=Decimal("0.00"),
            is_active=True,
        )
        PermissionEngine.invalidate_user_cache(cls.admin)

    def _setup_employee_and_october_run(self):
        emp = Employee.objects.create(
            employee_number="SNAP-001",
            first_name="Nadia",
            last_name="Rahman",
            phone="01780000001",
            branch=self.branch,
            department=self.dept,
            designation=self.desig,
            joined_date=date(2024, 1, 1),
            status=EmployeeStatus.ACTIVE,
            overtime_policy="fixed_300",
            bank_name="Original Bank",
            bank_account="111122223333",
            payment_method="bank",
        )
        structure = SalaryStructure.objects.create(name="Oct Structure", is_active=True)
        sc_basic = SalaryStructureComponent.objects.create(
            salary_structure=structure,
            salary_component=self.basic_comp,
            value_type=SalaryComponentValueType.PERCENTAGE,
            value=Decimal("60.00"),
        )
        sc_hra = SalaryStructureComponent.objects.create(
            salary_structure=structure,
            salary_component=self.hra_comp,
            value_type=SalaryComponentValueType.PERCENTAGE,
            value=Decimal("40.00"),
        )
        assignment = EmployeeSalaryAssignment.objects.create(
            employee=emp,
            salary_structure=structure,
            gross_salary=Decimal("30000.00"),
            effective_from=date(2025, 10, 1),
            payment_mode=PaymentMode.SPLIT,
            bank_limit=Decimal("20000.00"),
        )
        from apps.payroll.models import PayrollPaymentDestination, PaymentType
        from apps.tenants.context import get_default_tenant
        dest = PayrollPaymentDestination.objects.create(
            employee=emp,
            tenant=get_default_tenant(),
            payment_type=PaymentType.SPLIT,
            bank_name="Original Bank",
            account_holder_name="Nadia Rahman",
        )
        dest.set_account_number("111122223333")
        dest.save()
        run = PayrollRun.objects.create(
            name="October 2025",
            period_start=date(2025, 10, 1),
            period_end=date(2025, 10, 31),
            status=PayrollRunStatus.DRAFT,
            configuration_snapshot={"working_day_basis": "fixed_30", "overtime_multiplier": "1.50"},
        )
        calc = PayrollService.run_payroll_for_employee(
            payroll_run=run,
            employee=emp,
            ot_hours=Decimal("2.00"),
            absence_divisor=30,
            ot_multiplier=Decimal("1.50"),
        )
        return emp, structure, sc_basic, sc_hra, assignment, run, calc

    def test_1_october_payroll_preserves_original_basis_after_november_live_changes(self):
        emp, _structure, sc_basic, sc_hra, assignment, run, calc = self._setup_employee_and_october_run()
        original_payment_snapshot = dict(calc.payment_snapshot)
        self.assertEqual(calc.gross_salary, Decimal("30000.00"))
        self.assertEqual(calc.ot_amount, Decimal("600.00"))  # fixed_300 * 2
        self.assertEqual(calc.bank_payable, Decimal("20000.00"))
        self.assertEqual(calc.cash_payable, Decimal("10600.00"))

        # Mutate live November settings: salary, components, split, OT policy, and bank destination
        assignment.gross_salary = Decimal("50000.00")
        assignment.payment_mode = PaymentMode.CASH
        assignment.bank_limit = Decimal("0.00")
        assignment.save()

        sc_basic.value = Decimal("50.00")
        sc_basic.save()
        sc_hra.value = Decimal("50.00")
        sc_hra.save()

        emp.overtime_policy = "standard"
        emp.bank_name = "November New Bank"
        emp.bank_account = "999988887777"
        emp.save()

        # Add an October bonus
        self.client.force_login(self.admin)
        resp = self.client.post(
            reverse("payroll:payroll_adjustment_add", kwargs={"pk": run.pk}),
            {
                "employee_id": emp.pk,
                "component_id": self.bonus_comp.pk,
                "amount": "2500.00",
                "type": SalaryComponentType.EARNING,
                "reason": "October performance bonus",
            },
        )
        self.assertEqual(resp.status_code, 302)

        calc.refresh_from_db()
        self.assertEqual(calc.gross_salary, Decimal("30000.00"))
        self.assertEqual(calc.ot_amount, Decimal("600.00"))
        self.assertEqual(calc.total_earnings, Decimal("33100.00"))
        self.assertEqual(calc.net_payable, Decimal("33100"))
        self.assertEqual(calc.payment_mode, PaymentMode.SPLIT)
        self.assertEqual(calc.bank_limit, Decimal("20000.00"))
        self.assertEqual(calc.bank_payable, Decimal("20000.00"))
        self.assertEqual(calc.cash_payable, Decimal("13100.00"))
        self.assertEqual(calc.payment_snapshot, original_payment_snapshot)

        # Verify original component percentages (60/40 of 30,000 = 18,000 / 12,000)
        struct_comps = {
            c["code"]: Decimal(c["amount"])
            for c in calc.structure_snapshot["components"]
            if not c.get("is_adjustment")
        }
        self.assertEqual(struct_comps["BASIC"], Decimal("18000.0000"))
        self.assertEqual(struct_comps["HRA"], Decimal("12000.0000"))

        # Destination takes precedence over assignment mode when they differ
        from apps.payroll.models import PayrollPaymentDestination, PaymentType
        PayrollPaymentDestination.objects.filter(employee=emp).update(payment_type=PaymentType.BANK)
        run_nov = PayrollRun.objects.create(
            name="November 2025",
            period_start=date(2025, 11, 1),
            period_end=date(2025, 11, 30),
            status=PayrollRunStatus.DRAFT,
        )
        assignment.payment_mode = PaymentMode.SPLIT
        assignment.bank_limit = Decimal("20000.00")
        assignment.save()
        calc_nov = PayrollService.run_payroll_for_employee(payroll_run=run_nov, employee=emp)
        self.assertEqual(calc_nov.payment_mode, PaymentType.BANK)
        self.assertEqual(calc_nov.bank_payable, calc_nov.net_payable)
        self.assertEqual(calc_nov.cash_payable, Decimal("0.00"))

    def test_2_repeated_recalculation_applies_adjustments_exactly_once_with_bounded_queries(self):
        emp, _structure, _sc_b, _sc_h, _assignment, run, calc = self._setup_employee_and_october_run()
        self.client.force_login(self.admin)
        url = reverse("payroll:payroll_adjustment_add", kwargs={"pk": run.pk})

        self.client.post(url, {
            "employee_id": emp.pk,
            "component_id": self.bonus_comp.pk,
            "amount": "1000.00",
            "type": SalaryComponentType.EARNING,
            "reason": "Bonus 1",
        })
        self.client.post(url, {
            "employee_id": emp.pk,
            "component_id": self.ded_comp.pk,
            "amount": "300.00",
            "type": SalaryComponentType.DEDUCTION,
            "reason": "Penalty 1",
        })

        calc.refresh_from_db()
        with CaptureQueriesContext(connection) as ctx:
            calc = PayrollService.recalculate_employee_for_adjustment(run, emp, calc)
        self.assertLessEqual(len(ctx.captured_queries), 15)

        # 30,000 + 600 OT + 1,000 bonus - 300 penalty = 31,300
        self.assertEqual(calc.net_payable, Decimal("31300"))
        adj_entries = [c for c in calc.structure_snapshot["components"] if c.get("is_adjustment")]
        self.assertEqual(len(adj_entries), 2)

    def test_3_missing_or_ambiguous_snapshot_rejected_before_mutation(self):
        emp, _structure, _sc_b, _sc_h, _assignment, run, calc = self._setup_employee_and_october_run()
        self.client.force_login(self.admin)
        url = reverse("payroll:payroll_adjustment_add", kwargs={"pk": run.pk})

        # Case A: Missing payment_snapshot
        calc.payment_snapshot = {}
        calc.save(update_fields=["payment_snapshot"])
        resp_a = self.client.post(url, {
            "employee_id": emp.pk,
            "component_id": self.bonus_comp.pk,
            "amount": "500.00",
            "type": SalaryComponentType.EARNING,
        })
        self.assertEqual(resp_a.status_code, 400)
        self.assertEqual(PayrollAdjustment.objects.filter(payroll_run=run, employee=emp).count(), 0)

        # Case B: Missing ot_policy_name / components in structure_snapshot
        calc.payment_snapshot = {"snapshotted_at": "2025-10-31T00:00:00Z", "payment_method": "bank"}
        snap = dict(calc.structure_snapshot)
        snap["policy_snapshot"] = {"absence_divisor": 30, "ot_multiplier": "1.50"}
        calc.structure_snapshot = snap
        calc.save(update_fields=["payment_snapshot", "structure_snapshot"])
        resp_b = self.client.post(url, {
            "employee_id": emp.pk,
            "component_id": self.bonus_comp.pk,
            "amount": "500.00",
            "type": SalaryComponentType.EARNING,
        })
        self.assertEqual(resp_b.status_code, 400)
        self.assertEqual(PayrollAdjustment.objects.filter(payroll_run=run, employee=emp).count(), 0)

        # Case C: Ambiguous gross_salary mismatch between calc and structure_snapshot
        snap["policy_snapshot"]["ot_policy_name"] = "fixed_300"
        snap["gross_salary"] = "99999.00"
        calc.structure_snapshot = snap
        calc.save(update_fields=["structure_snapshot"])
        resp_c = self.client.post(url, {
            "employee_id": emp.pk,
            "component_id": self.bonus_comp.pk,
            "amount": "500.00",
            "type": SalaryComponentType.EARNING,
        })
        self.assertEqual(resp_c.status_code, 400)
        self.assertEqual(PayrollAdjustment.objects.filter(payroll_run=run, employee=emp).count(), 0)

    def test_4_locked_run_rejects_adjustment_and_direct_recalculation(self):
        emp, _structure, _sc_b, _sc_h, _assignment, run, calc = self._setup_employee_and_october_run()
        run.status = PayrollRunStatus.APPROVED_LOCKED
        run.save(update_fields=["status"])

        self.client.force_login(self.admin)
        resp = self.client.post(
            reverse("payroll:payroll_adjustment_add", kwargs={"pk": run.pk}),
            {
                "employee_id": emp.pk,
                "component_id": self.bonus_comp.pk,
                "amount": "500.00",
                "type": SalaryComponentType.EARNING,
            },
        )
        self.assertEqual(resp.status_code, 400)
        with self.assertRaises(ValidationError):
            PayrollService.recalculate_employee_for_adjustment(run, emp, calc)
