import threading
import unittest
from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import close_old_connections, connection
from django.test import Client, TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.accounts.engine import PermissionEngine
from apps.accounts.rbac_models import Action, DataScope, Module, Permission, Role, RolePermission, UserRoleAssignment
from apps.branches.models import Branch
from apps.employees.models import Department, Designation, Employee, EmployeeProfile, EmployeeStatus
from apps.payroll.models import (
    EmployeeSalaryAssignment,
    PaymentMode,
    SalaryComponent,
    SalaryComponentType,
    SalaryComponentValueType,
    SalaryStructure,
    SalaryStructureComponent,
)
from apps.payroll.services import PayrollService

User = get_user_model()


class SalaryAssignmentValidationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch_a = Branch.objects.create(
            name="Assign Branch A", latitude=23.81, longitude=90.41, radius_meters=200
        )
        cls.branch_b = Branch.objects.create(
            name="Assign Branch B", latitude=23.82, longitude=90.42, radius_meters=200
        )
        cls.dept = Department.objects.create(name="Assign Dept", is_global=True)
        cls.desig = Designation.objects.create(name="Assign Officer")

        cls.superuser = User.objects.create_superuser(
            email="assign_su@example.com", password="Password123!", role="admin"
        )
        cls.user_a = User.objects.create_user(
            email="assign_a@example.com", password="Password123!", role="admin"
        )
        cls.emp_a = Employee.objects.create(
            user=cls.user_a,
            employee_number="ASN-A-001",
            first_name="Alice",
            last_name="A",
            phone="01710001111",
            branch=cls.branch_a,
            department=cls.dept,
            designation=cls.desig,
            joined_date=date(2025, 1, 1),
            status=EmployeeStatus.ACTIVE,
        )
        EmployeeProfile.objects.create(
            user=cls.user_a,
            master_employee=cls.emp_a,
            employee_id="ASN-A-001",
            full_name="Alice A",
            phone="01710001111",
            branch=cls.branch_a,
            joined_date=date(2025, 1, 1),
            is_active=True,
        )
        cls.emp_b = Employee.objects.create(
            employee_number="ASN-B-001",
            first_name="Bob",
            last_name="B",
            phone="01710002222",
            branch=cls.branch_b,
            department=cls.dept,
            designation=cls.desig,
            joined_date=date(2025, 1, 1),
            status=EmployeeStatus.ACTIVE,
        )

        cls.basic = SalaryComponent.objects.create(
            name="Basic",
            code="BASIC_ASN",
            type=SalaryComponentType.EARNING,
            value_type=SalaryComponentValueType.PERCENTAGE,
            value=Decimal("100.00"),
            is_active=True,
        )
        cls.active_struct = SalaryStructure.objects.create(name="Active Struct", is_active=True)
        SalaryStructureComponent.objects.create(
            salary_structure=cls.active_struct,
            salary_component=cls.basic,
            value_type=SalaryComponentValueType.PERCENTAGE,
            value=Decimal("100.00"),
        )
        cls.inactive_struct = SalaryStructure.objects.create(name="Inactive Struct", is_active=False)

    def test_1_rejects_invalid_amounts_modes_inactive_structure_and_reversed_dates(self):
        invalid_cases = [
            {"gross_salary": Decimal("-1.00")},
            {"bank_limit": Decimal("-100.00"), "payment_mode": PaymentMode.SPLIT},
            {"gross_salary": Decimal("NaN")},
            {"bank_limit": Decimal("Infinity")},
            {"payment_mode": "crypto"},
            {"salary_structure": self.inactive_struct},
            {"effective_from": date(2025, 5, 10), "effective_to": date(2025, 5, 1)},
        ]
        for overrides in invalid_cases:
            kwargs = {
                "employee": self.emp_a,
                "salary_structure": self.active_struct,
                "gross_salary": Decimal("30000.00"),
                "effective_from": date(2025, 1, 1),
                "effective_to": None,
                "payment_mode": PaymentMode.BANK,
                "bank_limit": Decimal("0.00"),
            }
            kwargs.update(overrides)
            with self.assertRaises(ValidationError, msg=f"Failed to reject {overrides}"):
                PayrollService.save_salary_assignment(**kwargs)
        self.assertEqual(EmployeeSalaryAssignment.objects.filter(employee=self.emp_a).count(), 0)

        # View-level negative split limit rejected before saving
        client = Client()
        client.force_login(self.superuser)
        resp = client.post(
            reverse("payroll:employee_salary_assign"),
            {
                "employee_id": self.emp_a.pk,
                "salary_structure_id": self.active_struct.pk,
                "gross_salary": "30000.00",
                "effective_from": "2025-01-01",
                "payment_mode": PaymentMode.SPLIT,
                "bank_limit": "-50.00",
            },
        )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(EmployeeSalaryAssignment.objects.filter(employee=self.emp_a).count(), 0)

    def test_2_preserves_legitimate_zero_values_and_adjacent_periods(self):
        a1 = PayrollService.save_salary_assignment(
            employee=self.emp_a,
            salary_structure=self.active_struct,
            gross_salary=Decimal("0.00"),
            effective_from=date(2025, 1, 1),
            effective_to=date(2025, 6, 30),
            payment_mode=PaymentMode.SPLIT,
            bank_limit=Decimal("0.00"),
        )
        a2 = PayrollService.save_salary_assignment(
            employee=self.emp_a,
            salary_structure=self.active_struct,
            gross_salary=Decimal("25000.00"),
            effective_from=date(2025, 7, 1),
            effective_to=None,
            payment_mode=PaymentMode.BANK,
            bank_limit=Decimal("0.00"),
        )
        self.assertEqual(PayrollService.get_active_assignment(self.emp_a, date(2025, 6, 30)).pk, a1.pk)
        self.assertEqual(PayrollService.get_active_assignment(self.emp_a, date(2025, 7, 1)).pk, a2.pk)

    def test_3_overlapping_assignments_rejected_and_branch_scope_enforced(self):
        PayrollService.save_salary_assignment(
            employee=self.emp_a,
            salary_structure=self.active_struct,
            gross_salary=Decimal("30000.00"),
            effective_from=date(2025, 1, 1),
            effective_to=date(2025, 6, 30),
            payment_mode=PaymentMode.BANK,
        )

        # Overlapping assignment rejected
        with self.assertRaises(ValidationError):
            PayrollService.save_salary_assignment(
                employee=self.emp_a,
                salary_structure=self.active_struct,
                gross_salary=Decimal("35000.00"),
                effective_from=date(2025, 6, 15),
                effective_to=date(2025, 12, 31),
                payment_mode=PaymentMode.BANK,
            )
        self.assertEqual(EmployeeSalaryAssignment.objects.filter(employee=self.emp_a).count(), 1)

        # Branch-A editor blocked from assigning Branch-B employee (403, zero writes, bounded queries)
        mod_pay, _ = Module.objects.get_or_create(code="payroll", defaults={"name": "Payroll"})
        act_add, _ = Action.objects.get_or_create(code="add", defaults={"name": "Add"})
        perm_add, _ = Permission.objects.get_or_create(
            codename="payroll.add",
            defaults={"module": mod_pay, "action": act_add, "name": "Add Payroll"},
        )
        role = Role.objects.create(name="Branch A Payroll", code="branch_a_pay_assign", is_active=True)
        RolePermission.objects.create(role=role, permission=perm_add, data_scope=DataScope.BRANCH)
        UserRoleAssignment.objects.create(user=self.user_a, role=role)
        PermissionEngine.invalidate_user_cache(self.user_a.id)

        client = Client()
        client.force_login(self.user_a)
        with CaptureQueriesContext(connection) as ctx:
            resp = client.post(
                reverse("payroll:employee_salary_assign"),
                {
                    "employee_id": self.emp_b.pk,
                    "salary_structure_id": self.active_struct.pk,
                    "gross_salary": "30000.00",
                    "effective_from": "2025-01-01",
                    "payment_mode": PaymentMode.BANK,
                },
            )
        self.assertEqual(resp.status_code, 403)
        self.assertLessEqual(len(ctx.captured_queries), 25)
        self.assertEqual(EmployeeSalaryAssignment.objects.filter(employee=self.emp_b).count(), 0)


class SalaryAssignmentConcurrencyTests(TransactionTestCase):
    @unittest.skipUnless(
        connection.vendor == "postgresql",
        "Concurrent row-lock contention check requires PostgreSQL",
    )
    def test_4_postgresql_concurrent_overlapping_assignments_cannot_both_succeed(self):
        branch = Branch.objects.create(name="PG Branch", latitude=23.81, longitude=90.41, radius_meters=200)
        dept = Department.objects.create(name="PG Dept", is_global=True)
        desig = Designation.objects.create(name="PG Officer")
        emp = Employee.objects.create(
            employee_number="PG-001",
            first_name="PG",
            last_name="Test",
            phone="01750000001",
            branch=branch,
            department=dept,
            designation=desig,
            status=EmployeeStatus.ACTIVE,
        )
        comp = SalaryComponent.objects.create(
            name="Basic",
            code="BASIC_PG",
            type=SalaryComponentType.EARNING,
            value_type=SalaryComponentValueType.PERCENTAGE,
            value=Decimal("100.00"),
            is_active=True,
        )
        struct = SalaryStructure.objects.create(name="PG Struct", is_active=True)
        SalaryStructureComponent.objects.create(
            salary_structure=struct,
            salary_component=comp,
            value_type=SalaryComponentValueType.PERCENTAGE,
            value=Decimal("100.00"),
        )

        barrier = threading.Barrier(2)
        results = []

        def _worker():
            close_old_connections()
            barrier.wait()
            try:
                PayrollService.save_salary_assignment(
                    employee=emp,
                    salary_structure=struct,
                    gross_salary=Decimal("30000.00"),
                    effective_from=date(2025, 1, 1),
                    effective_to=None,
                    payment_mode=PaymentMode.BANK,
                )
                results.append("ok")
            except ValidationError:
                results.append("rejected")
            finally:
                close_old_connections()

        t1 = threading.Thread(target=_worker)
        t2 = threading.Thread(target=_worker)
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        self.assertEqual(sorted(results), ["ok", "rejected"])
        self.assertEqual(EmployeeSalaryAssignment.objects.filter(employee=emp).count(), 1)
