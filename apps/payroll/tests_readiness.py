from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.employees.models import (
    Department,
    Designation,
    Employee,
    EmployeeProfile,
    EmployeeStatus,
    EmploymentHistory,
)
from apps.branches.models import Branch
from apps.payroll.models import (
    EmployeePayrollCalculation,
    EmployeeSalaryAssignment,
    PaymentMode,
    PayrollPaymentDestination,
    PayrollRun,
    PayrollRunStatus,
    PaymentType,
    SalaryComponent,
    SalaryComponentType,
    SalaryComponentValueType,
    SalaryStructure,
    SalaryStructureComponent,
)
from apps.payroll.readiness import evaluate_employee_payroll_readiness, evaluate_payroll_readiness
from apps.payroll.services import PayrollService

User = get_user_model()


class PayrollReadinessTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_superuser(
            email="ready_adm@example.com", password="Password123!", role="admin"
        )
        cls.branch = Branch.objects.create(
            name="Ready Branch", latitude=23.81, longitude=90.41, radius_meters=200
        )
        cls.dept = Department.objects.create(name="Ready Dept", is_global=True)
        cls.desig = Designation.objects.create(name="Ready Officer")

        cls.basic = SalaryComponent.objects.create(
            name="Basic",
            code="BASIC_RDY",
            type=SalaryComponentType.EARNING,
            value_type=SalaryComponentValueType.PERCENTAGE,
            value=Decimal("100.00"),
            is_active=True,
        )
        cls.struct = SalaryStructure.objects.create(name="Ready Struct", is_active=True)
        SalaryStructureComponent.objects.create(
            salary_structure=cls.struct,
            salary_component=cls.basic,
            value_type=SalaryComponentValueType.PERCENTAGE,
            value=Decimal("100.00"),
        )

    def _make_emp(self, num, with_profile=True, joined_date=date(2025, 1, 1), status=EmployeeStatus.ACTIVE, basic_salary=Decimal("30000.00")):
        user = User.objects.create_user(
            email=f"{num.lower()}@example.com", password="Password123!", role="staff"
        )
        emp = Employee.objects.create(
            user=user,
            employee_number=num,
            first_name="Ready",
            last_name=num,
            phone=f"0174{num[-4:].zfill(7)}",
            branch=self.branch,
            department=self.dept,
            designation=self.desig,
            joined_date=joined_date,
            status=status,
            basic_salary=basic_salary,
        )
        if with_profile:
            EmployeeProfile.objects.create(
                user=user,
                master_employee=emp,
                employee_id=num,
                full_name=f"Ready {num}",
                phone=emp.phone,
                branch=self.branch,
                joined_date=joined_date or date(2025, 1, 1),
                is_active=(status == EmployeeStatus.ACTIVE),
            )
        return emp

    def test_1_master_only_employee_detected_and_blocks_sync_without_guessing_salary(self):
        emp = self._make_emp("RDY-M-001", with_profile=False, basic_salary=Decimal("35000.00"))
        res = evaluate_employee_payroll_readiness(emp, date(2025, 10, 1), date(2025, 10, 31))
        self.assertTrue(res.is_employed_for_period)
        self.assertFalse(res.is_payroll_ready)
        self.assertEqual(res.status_label, "Payroll setup required")
        self.assertIn("missing_profile", res.missing_prerequisites)
        self.assertIn("missing_salary_assignment", res.missing_prerequisites)

        run = PayrollRun.objects.create(
            name="Oct Ready Run",
            period_start=date(2025, 10, 1),
            period_end=date(2025, 10, 31),
            status=PayrollRunStatus.DRAFT,
        )
        with self.assertRaises(ValidationError):
            PayrollService.sync_payroll_inputs(run, user=self.admin)
        self.assertEqual(EmployeeSalaryAssignment.objects.filter(employee=emp).count(), 0)
        self.assertEqual(EmployeePayrollCalculation.objects.filter(payroll_run=run).count(), 0)

    def test_2_missing_dates_and_historical_exit_dates_handled_explicitly(self):
        emp_no_join = self._make_emp("RDY-D-001", with_profile=False, joined_date=None)
        res_no_join = evaluate_employee_payroll_readiness(emp_no_join, date(2025, 10, 1), date(2025, 10, 31))
        self.assertIn("missing_joining_date", res_no_join.missing_prerequisites)
        self.assertEqual(res_no_join.status_label, "Payroll setup required")

        # Historical employee exited mid-October -> employed for October period
        emp_hist = self._make_emp("RDY-H-001", status=EmployeeStatus.RESIGNED)
        EmploymentHistory.objects.create(
            employee=emp_hist,
            field_changed="status",
            old_value="Active",
            new_value="Resigned",
            effective_date=date(2025, 10, 15),
        )
        EmployeeSalaryAssignment.objects.create(
            employee=emp_hist,
            salary_structure=self.struct,
            gross_salary=Decimal("30000.00"),
            effective_from=date(2025, 1, 1),
            payment_mode=PaymentMode.CASH,
        )
        res_hist = evaluate_employee_payroll_readiness(emp_hist, date(2025, 10, 1), date(2025, 10, 31))
        self.assertTrue(res_hist.is_employed_for_period)
        self.assertTrue(res_hist.is_payroll_ready)
        self.assertEqual(res_hist.status_label, "Ready for payroll")

        # Exited before October -> Not employed in period
        emp_old = self._make_emp("RDY-H-002", status=EmployeeStatus.RESIGNED)
        EmploymentHistory.objects.create(
            employee=emp_old,
            field_changed="status",
            old_value="Active",
            new_value="Resigned",
            effective_date=date(2025, 9, 15),
        )
        res_old = evaluate_employee_payroll_readiness(emp_old, date(2025, 10, 1), date(2025, 10, 31))
        self.assertFalse(res_old.is_employed_for_period)
        self.assertEqual(res_old.status_label, "Not employed in period")

        # Resigned without EmploymentHistory exit date -> unresolved_exit_date
        emp_unres = self._make_emp("RDY-H-003", status=EmployeeStatus.RESIGNED)
        res_unres = evaluate_employee_payroll_readiness(emp_unres, date(2025, 10, 1), date(2025, 10, 31))
        self.assertIn("unresolved_exit_date", res_unres.missing_prerequisites)

    def test_3_missing_assignment_and_destination_vs_valid_setup(self):
        emp = self._make_emp("RDY-S-001", basic_salary=Decimal("40000.00"))
        res_no_assign = evaluate_employee_payroll_readiness(emp, date(2025, 10, 1), date(2025, 10, 31))
        self.assertEqual(res_no_assign.status_label, "Payroll setup required")
        self.assertIn("missing_salary_assignment", res_no_assign.missing_prerequisites)

        # Bank assignment without destination -> missing_payment_destination
        EmployeeSalaryAssignment.objects.create(
            employee=emp,
            salary_structure=self.struct,
            gross_salary=Decimal("45000.00"),
            effective_from=date(2025, 1, 1),
            payment_mode=PaymentMode.BANK,
        )
        res_no_dest = evaluate_employee_payroll_readiness(emp, date(2025, 10, 1), date(2025, 10, 31))
        self.assertFalse(res_no_dest.is_payroll_ready)
        self.assertIn("missing_payment_destination", res_no_dest.missing_prerequisites)

        # Add PayrollPaymentDestination -> Ready for payroll
        from apps.tenants.models import Tenant
        tenant = Tenant.objects.first() or Tenant.objects.create(name="Ready Tenant", code="rdy")
        PayrollPaymentDestination.objects.create(
            tenant=tenant,
            employee=emp,
            payment_type=PaymentType.BANK,
            bank_name="BRAC Bank",
            account_holder_name="Ready S-001",
            account_number_last4="1234",
            is_active=True,
        )
        res_ready = evaluate_employee_payroll_readiness(emp, date(2025, 10, 1), date(2025, 10, 31))
        self.assertTrue(res_ready.is_payroll_ready)
        self.assertEqual(res_ready.status_label, "Ready for payroll")

        # PayrollRunDetailView surfaces unassigned/incomplete employees
        emp_unassigned = self._make_emp("RDY-S-002")
        run = PayrollRun.objects.create(
            name="Detail Ready Run",
            period_start=date(2025, 10, 1),
            period_end=date(2025, 10, 31),
            status=PayrollRunStatus.DRAFT,
        )
        client = Client()
        client.force_login(self.admin)
        resp = client.get(reverse("payroll:payroll_run_detail", kwargs={"pk": run.pk}))
        self.assertEqual(resp.status_code, 200)
        self.assertIn(emp_unassigned, resp.context["unassigned_employees"])
        self.assertContains(resp, "Payroll setup required")
        self.assertContains(resp, emp_unassigned.employee_number)

    def test_4_bulk_readiness_queries_bounded_and_wizard_distinguishes_activation(self):
        emps = [self._make_emp(f"RDY-BLK-{i:02d}") for i in range(10)]
        with CaptureQueriesContext(connection) as ctx:
            results = evaluate_payroll_readiness(emps, date(2025, 10, 1), date(2025, 10, 31))
        self.assertEqual(len(results), 10)
        self.assertLessEqual(len(ctx.captured_queries), 8)

        # Wizard Step 8 exposes payroll_readiness without blocking HR activation
        draft_emp = self._make_emp("RDY-WIZ-01", status=EmployeeStatus.DRAFT)
        client = Client()
        client.force_login(self.admin)
        resp = client.get(
            reverse("employees:employee_wizard_step", kwargs={"uuid": draft_emp.uuid, "step": 8})
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("payroll_readiness", resp.context)
        self.assertEqual(resp.context["payroll_readiness"].status_label, "Payroll setup required")
        self.assertContains(resp, "Payroll Readiness: Payroll setup required")
        self.assertContains(resp, "no effective EmployeeSalaryAssignment")
