from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from apps.branches.models import Branch
from apps.employees.models import Department, Designation, Employee, EmployeeStatus
from apps.payroll.models import (
    EmployeeSalaryAssignment,
    PaymentMode,
    SalaryStructure,
)

User = get_user_model()


class WizardSalaryAssignmentTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.superuser = User.objects.create_superuser(
            email="wiz_sal_admin@example.com", password="Password123!"
        )
        cls.branch = Branch.objects.create(
            name="Sal Branch", latitude=23.81, longitude=90.41, radius_meters=200
        )
        cls.dept = Department.objects.create(name="Sal Dept", is_global=True)
        cls.desig = Designation.objects.create(name="Sal Officer")
        cls.standard_structure = SalaryStructure.objects.create(
            name="Standard", is_active=True
        )

    def test_step3_creates_salary_assignment_and_edit_closes_prior_row(self):
        client = Client()
        client.force_login(self.superuser)

        emp = Employee.objects.create(
            employee_number="WIZ-SAL-001",
            first_name="Nadia",
            last_name="Rahman",
            branch=self.branch,
            department=self.dept,
            designation=self.desig,
            joined_date=date(2025, 12, 1),
            status=EmployeeStatus.DRAFT,
        )

        # 1. Step 3 creates EmployeeSalaryAssignment defaulting effective_from to joined_date (2025-12-01)
        url_s3 = reverse("employees:employee_wizard_step", kwargs={"uuid": emp.uuid, "step": 3})
        resp = client.post(
            url_s3,
            {
                "gross_salary": "25000.00",
                "salary_structure": self.standard_structure.pk,
                "effective_from": "",
                "payment_method": "bank",
                "bank_name": "City Bank Ltd",
                "bank_account": "112233445566",
                "account_holder_name": "Nadia Rahman",
                "target_step": "4",
            },
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(resp.status_code, 200)

        assignments = EmployeeSalaryAssignment.objects.filter(employee=emp).order_by("effective_from")
        self.assertEqual(assignments.count(), 1)
        first = assignments.first()
        self.assertEqual(first.gross_salary, Decimal("25000.00"))
        self.assertEqual(first.salary_structure, self.standard_structure)
        self.assertEqual(first.effective_from, date(2025, 12, 1))
        self.assertIsNone(first.effective_to)
        self.assertEqual(first.payment_mode, PaymentMode.BANK)

        # Verify assignment is active for Dec payroll period (2025-12-01..2025-12-31)
        dec_active = EmployeeSalaryAssignment.objects.filter(
            employee=emp,
            effective_from__lte=date(2025, 12, 31),
        ).exclude(effective_to__lt=date(2025, 12, 1))
        self.assertEqual(dec_active.count(), 1)

        # 2. Edit Step 3 with new gross 28,000 from 1 Feb -> old closes 31 Jan, new starts 1 Feb
        resp_edit = client.post(
            url_s3,
            {
                "gross_salary": "28000.00",
                "salary_structure": self.standard_structure.pk,
                "effective_from": "2026-02-01",
                "payment_method": "cash",
                "target_step": "4",
            },
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(resp_edit.status_code, 200)

        assignments = list(
            EmployeeSalaryAssignment.objects.filter(employee=emp).order_by("effective_from")
        )
        self.assertEqual(len(assignments), 2)
        self.assertEqual(assignments[0].gross_salary, Decimal("25000.00"))
        self.assertEqual(assignments[0].effective_to, date(2026, 1, 31))
        self.assertEqual(assignments[1].gross_salary, Decimal("28000.00"))
        self.assertEqual(assignments[1].effective_from, date(2026, 2, 1))
        self.assertIsNone(assignments[1].effective_to)
        self.assertEqual(assignments[1].payment_mode, PaymentMode.CASH)

        # 3. Profile Payroll tab shows BDT gross, structure, effective dates, and not Basic Salary/$
        detail_resp = client.get(reverse("employees:master_detail", kwargs={"pk": emp.pk}))
        self.assertEqual(detail_resp.status_code, 200)
        self.assertContains(detail_resp, "BDT 28000.00")
        # The structure's own field, not any "Standard" elsewhere on the page.
        self.assertRegex(detail_resp.content.decode(), r"Salary Structure</span>\s*<div[^>]*>\s*Standard\s*</div>")
        self.assertNotContains(detail_resp, "Basic Salary")

        print(
            f"\n[WIZARD SALARY EXAMPLE] Assignment1=({assignments[0].gross_salary}, {assignments[0].effective_from}..{assignments[0].effective_to}) | "
            f"Assignment2=({assignments[1].gross_salary}, {assignments[1].effective_from}..{assignments[1].effective_to})"
        )

    def test_edge_cases_no_structure_and_empty_joined_date(self):
        client = Client()
        client.force_login(self.superuser)

        emp_no_join = Employee.objects.create(
            employee_number="WIZ-SAL-002",
            first_name="Tariq",
            last_name="Hasan",
            branch=self.branch,
            joined_date=None,
            status=EmployeeStatus.DRAFT,
        )
        url_s3 = reverse("employees:employee_wizard_step", kwargs={"uuid": emp_no_join.uuid, "step": 3})

        # Empty joined_date and empty effective_from with gross_salary -> inline error
        resp_err = client.post(
            url_s3,
            {
                "gross_salary": "22000.00",
                "salary_structure": self.standard_structure.pk,
                "effective_from": "",
                "payment_method": "cash",
            },
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(resp_err.status_code, 200)
        self.assertContains(resp_err, "Effective from date is required when joined date is not set.")

        # No active salary structures -> shows "Create a structure first" link without crashing
        SalaryStructure.objects.all().update(is_active=False)
        resp_no_struct = client.get(url_s3)
        self.assertEqual(resp_no_struct.status_code, 200)
        self.assertContains(resp_no_struct, "Create a structure first")
