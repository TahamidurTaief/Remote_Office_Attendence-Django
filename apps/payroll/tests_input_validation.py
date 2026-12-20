from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from apps.branches.models import Branch
from apps.employees.models import Department, Designation, Employee, EmployeeStatus
from apps.payroll.forms import (
    EmployeeSalaryAssignmentForm,
    PayrollAdjustmentForm,
    SalaryStructureForm,
)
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

User = get_user_model()


class PayrollInputValidationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.superuser = User.objects.create_superuser(
            email="val_admin@example.com", password="Password123!"
        )
        cls.branch = Branch.objects.create(
            name="Val Branch", latitude=23.81, longitude=90.41, radius_meters=200
        )
        cls.dept = Department.objects.create(name="Val Dept", is_global=True)
        cls.desig = Designation.objects.create(name="Val Officer")

        cls.emp = Employee.objects.create(
            employee_number="VAL-001",
            first_name="Rafiq",
            last_name="Ahmed",
            branch=cls.branch,
            department=cls.dept,
            designation=cls.desig,
            joined_date=date(2025, 1, 1),
            status=EmployeeStatus.ACTIVE,
        )
        cls.emp_not_in_run = Employee.objects.create(
            employee_number="VAL-002",
            first_name="Outside",
            last_name="Run",
            branch=cls.branch,
            department=cls.dept,
            designation=cls.desig,
            joined_date=date(2025, 1, 1),
            status=EmployeeStatus.ACTIVE,
        )

        cls.basic_comp = SalaryComponent.objects.create(
            name="Basic Pay",
            code="VAL_BASIC",
            type=SalaryComponentType.EARNING,
            value_type=SalaryComponentValueType.PERCENTAGE,
            value=Decimal("100.00"),
            is_active=True,
        )
        cls.bonus_comp = SalaryComponent.objects.create(
            name="Bonus",
            code="VAL_BONUS",
            type=SalaryComponentType.EARNING,
            value_type=SalaryComponentValueType.FIXED,
            value=Decimal("2000.00"),
            is_active=True,
        )
        cls.struct = SalaryStructure.objects.create(name="Val Standard", is_active=True)
        SalaryStructureComponent.objects.create(
            salary_structure=cls.struct,
            salary_component=cls.basic_comp,
            value_type=SalaryComponentValueType.PERCENTAGE,
            value=Decimal("100.00"),
        )

    def test_assignment_form_rejects_negative_gross_empty_mode_reversed_dates_and_overlap(self):
        # Gross -5000 -> "Gross must be more than 0."
        f_neg = EmployeeSalaryAssignmentForm(
            data={
                "salary_structure_id": self.struct.pk,
                "gross_salary": "-5000",
                "effective_from": "2025-12-01",
                "payment_mode": "",
                "bank_limit": "-10",
            },
            employee=self.emp,
        )
        self.assertFalse(f_neg.is_valid())
        self.assertIn("Gross must be more than 0.", f_neg.errors["gross_salary"])
        self.assertIn("payment_mode", f_neg.errors)
        self.assertIn("bank_limit", f_neg.errors)

        # Reversed dates
        f_rev = EmployeeSalaryAssignmentForm(
            data={
                "salary_structure_id": self.struct.pk,
                "gross_salary": "30000",
                "effective_from": "2025-12-10",
                "effective_to": "2025-12-01",
                "payment_mode": PaymentMode.BANK,
            },
            employee=self.emp,
        )
        self.assertFalse(f_rev.is_valid())
        self.assertIn("effective_to", f_rev.errors)

        # Overlap check
        EmployeeSalaryAssignment.objects.create(
            employee=self.emp,
            salary_structure=self.struct,
            gross_salary=Decimal("30000.00"),
            effective_from=date(2025, 6, 1),
            payment_mode=PaymentMode.BANK,
        )
        f_overlap = EmployeeSalaryAssignmentForm(
            data={
                "salary_structure_id": self.struct.pk,
                "gross_salary": "32000",
                "effective_from": "2025-07-01",
                "payment_mode": PaymentMode.BANK,
            },
            employee=self.emp,
        )
        self.assertFalse(f_overlap.is_valid())
        self.assertTrue(f_overlap.non_field_errors())

    def test_increment_action_closes_prior_row_and_creates_new_atomically(self):
        assign = EmployeeSalaryAssignment.objects.create(
            employee=self.emp,
            salary_structure=self.struct,
            gross_salary=Decimal("30000.00"),
            effective_from=date(2025, 6, 1),
            payment_mode=PaymentMode.BANK,
        )
        client = Client()
        client.force_login(self.superuser)

        resp = client.post(
            reverse("payroll:employee_salary_increment", kwargs={"pk": assign.pk}),
            {"new_gross": "35000.00", "effective_from": "2026-01-01"},
        )
        self.assertEqual(resp.status_code, 302)

        assign.refresh_from_db()
        self.assertEqual(assign.effective_to, date(2025, 12, 31))

        new_assign = EmployeeSalaryAssignment.objects.filter(
            employee=self.emp, effective_from=date(2026, 1, 1)
        ).first()
        self.assertIsNotNone(new_assign)
        self.assertEqual(new_assign.gross_salary, Decimal("35000.00"))
        self.assertIsNone(new_assign.effective_to)

        print(
            f"\n[PAYROLL VALIDATION EXAMPLE] Old=({assign.gross_salary}, {assign.effective_from}..{assign.effective_to}) | "
            f"New=({new_assign.gross_salary}, {new_assign.effective_from}..{new_assign.effective_to})"
        )

    def test_adjustment_validation_htmx_and_post(self):
        run = PayrollRun.objects.create(
            name="Val Run",
            period_start=date(2026, 1, 1),
            period_end=date(2026, 1, 31),
        )
        EmployeePayrollCalculation.objects.create(
            payroll_run=run,
            employee=self.emp,
            gross_salary=Decimal("30000.00"),
            total_earnings=Decimal("30000.00"),
            total_deductions=Decimal("0.00"),
            net_payable=Decimal("30000.00"),
            bank_payable=Decimal("30000.00"),
            cash_payable=Decimal("0.00"),
            payment_mode=PaymentMode.BANK,
            structure_snapshot={},
        )
        client = Client()
        client.force_login(self.superuser)
        url = reverse("payroll:payroll_adjustment_add", kwargs={"pk": run.pk})

        # Type mismatch + amount <= 0 via HTMX renders inline errors without 500
        hx_resp = client.post(
            url,
            {
                "employee_id": self.emp.pk,
                "component_id": self.bonus_comp.pk,
                "type": "deduction",  # bonus_comp is earning
                "amount": "-100",
            },
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(hx_resp.status_code, 200)
        self.assertContains(hx_resp, "Amount must be more than 0.")
        self.assertContains(hx_resp, "must match component type")

        # Employee not in run
        f_not_in_run = PayrollAdjustmentForm(
            data={
                "employee_id": self.emp_not_in_run.pk,
                "component_id": self.bonus_comp.pk,
                "type": "earning",
                "amount": "500.00",
            },
            payroll_run=run,
        )
        self.assertFalse(f_not_in_run.is_valid())
        self.assertIn("employee_id", f_not_in_run.errors)

        # Locked run
        run.status = PayrollRunStatus.APPROVED_LOCKED
        run.save()
        locked_resp = client.post(
            url,
            {
                "employee_id": self.emp.pk,
                "component_id": self.bonus_comp.pk,
                "type": "earning",
                "amount": "500.00",
            },
        )
        self.assertEqual(locked_resp.status_code, 400)

    def test_structure_validation_duplicates_bounds_and_nonblocking_warning(self):
        client = Client()
        client.force_login(self.superuser)
        url = reverse("payroll:salary_structure_create")

        # Duplicate component -> form error (200 inline), not IntegrityError
        dup_resp = client.post(
            url,
            {
                "name": "Dup Struct",
                "component_ids": [str(self.basic_comp.pk), str(self.basic_comp.pk)],
                "component_values": ["50", "50"],
                "component_value_types": [SalaryComponentValueType.PERCENTAGE, SalaryComponentValueType.PERCENTAGE],
            },
        )
        self.assertEqual(dup_resp.status_code, 200)
        self.assertContains(dup_resp, "Duplicate component")
        self.assertFalse(SalaryStructure.objects.filter(name="Dup Struct").exists())

        # Percentage > 100 and negative value
        f_gt100 = SalaryStructureForm(
            data={"name": "Bad Pct"},
            component_ids=[str(self.basic_comp.pk)],
            component_values=["120"],
            component_value_types=[SalaryComponentValueType.PERCENTAGE],
        )
        self.assertFalse(f_gt100.is_valid())

        f_neg = SalaryStructureForm(
            data={"name": "Neg Val"},
            component_ids=[str(self.bonus_comp.pk)],
            component_values=["-500"],
            component_value_types=[SalaryComponentValueType.FIXED],
        )
        self.assertFalse(f_neg.is_valid())

        # Fixed earnings + 100% percentage -> warns (not blocks)
        f_warn = SalaryStructureForm(
            data={"name": "Warn Struct"},
            component_ids=[str(self.basic_comp.pk), str(self.bonus_comp.pk)],
            component_values=["100", "2000"],
            component_value_types=[SalaryComponentValueType.PERCENTAGE, SalaryComponentValueType.FIXED],
        )
        self.assertTrue(f_warn.is_valid(), f_warn.errors)
        self.assertTrue(len(f_warn.warnings) >= 1)
