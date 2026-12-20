import threading
import unittest
from datetime import date
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import close_old_connections, connection, transaction
from django.test import TestCase, TransactionTestCase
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
    PayrollWorkflowAudit,
    SalaryComponent,
    SalaryComponentType,
    SalaryComponentValueType,
    SalaryStructure,
    SalaryStructureComponent,
)
from apps.payroll.services import PayrollService

User = get_user_model()


class PayrollRunLockAndWorkflowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_superuser(
            email="lock_adm@example.com", password="Password123!", role="admin"
        )
        cls.staff = User.objects.create_user(
            email="lock_staff@example.com", password="Password123!", role="staff"
        )
        cls.branch = Branch.objects.create(
            name="Lock Branch", latitude=23.81, longitude=90.41, radius_meters=200
        )
        cls.dept = Department.objects.create(name="Lock Dept", is_global=True)
        cls.desig = Designation.objects.create(name="Lock Officer")
        cls.emp = Employee.objects.create(
            employee_number="LCK-001",
            first_name="Lock",
            last_name="Tester",
            phone="01760000001",
            branch=cls.branch,
            department=cls.dept,
            designation=cls.desig,
            joined_date=date(2025, 1, 1),
            status=EmployeeStatus.ACTIVE,
        )
        cls.basic = SalaryComponent.objects.create(
            name="Basic",
            code="BASIC_LCK",
            type=SalaryComponentType.EARNING,
            value_type=SalaryComponentValueType.PERCENTAGE,
            value=Decimal("100.00"),
            is_active=True,
        )
        cls.bonus = SalaryComponent.objects.create(
            name="Bonus",
            code="BONUS_LCK",
            type=SalaryComponentType.EARNING,
            value_type=SalaryComponentValueType.FIXED,
            value=Decimal("0.00"),
            is_active=True,
        )
        cls.struct = SalaryStructure.objects.create(name="Lock Struct", is_active=True)
        SalaryStructureComponent.objects.create(
            salary_structure=cls.struct,
            salary_component=cls.basic,
            value_type=SalaryComponentValueType.PERCENTAGE,
            value=Decimal("100.00"),
        )
        EmployeeSalaryAssignment.objects.create(
            employee=cls.emp,
            salary_structure=cls.struct,
            gross_salary=Decimal("30000.00"),
            effective_from=date(2025, 1, 1),
            payment_mode=PaymentMode.BANK,
        )
        PermissionEngine.invalidate_user_cache(cls.admin)

    def _create_review_run_and_calc(self):
        run = PayrollRun.objects.create(
            name="Lock Run",
            period_start=date(2025, 10, 1),
            period_end=date(2025, 10, 31),
            status=PayrollRunStatus.DRAFT,
            configuration_snapshot={"working_day_basis": "fixed_30", "overtime_multiplier": "1.50"},
        )
        calc = PayrollService.run_payroll_for_employee(run, self.emp)
        PayrollService.transition_payroll_status(run, PayrollRunStatus.REVIEW, self.admin)
        return run, calc

    def test_1_stale_run_reread_rejects_mutations_after_approval(self):
        run_stale, calc = self._create_review_run_and_calc()
        # Simulate another transaction approving the run in the database
        PayrollRun.objects.filter(pk=run_stale.pk).update(status=PayrollRunStatus.APPROVED_LOCKED)
        # run_stale.status in Python memory is still 'review'
        self.assertEqual(run_stale.status, PayrollRunStatus.REVIEW)

        with self.assertRaises(ValidationError):
            PayrollService.run_payroll_for_employee(run_stale, self.emp)
        with self.assertRaises(ValidationError):
            PayrollService.recalculate_employee_for_adjustment(run_stale, self.emp, calc)
        with self.assertRaises(ValidationError):
            PayrollService.sync_payroll_inputs(run_stale, user=self.admin)
        with self.assertRaises(ValidationError):
            PayrollService.transition_payroll_status(run_stale, PayrollRunStatus.REVIEW, self.admin)

    def test_2_atomic_transition_rollback_reversal_permissions_and_bounded_queries(self):
        run, _calc = self._create_review_run_and_calc()

        # Rollback check when audit persistence fails during transition
        with patch.object(PayrollWorkflowAudit.objects, "create", side_effect=RuntimeError("audit failure")):
            with self.assertRaises(RuntimeError):
                PayrollService.transition_payroll_status(run, PayrollRunStatus.APPROVED_LOCKED, self.admin)
        run.refresh_from_db()
        self.assertEqual(run.status, PayrollRunStatus.REVIEW)

        # Valid transition with bounded queries
        with CaptureQueriesContext(connection) as ctx:
            PayrollService.transition_payroll_status(run, PayrollRunStatus.APPROVED_LOCKED, self.admin)
        self.assertLessEqual(len(ctx.captured_queries), 15)
        self.assertEqual(run.status, PayrollRunStatus.APPROVED_LOCKED)

        # Unauthorized reversal rejected
        with self.assertRaises(ValidationError):
            PayrollService.reverse_payroll_run(run, self.staff, note="Unauthorized")
        run.refresh_from_db()
        self.assertEqual(run.status, PayrollRunStatus.APPROVED_LOCKED)

        # Authorized reversal succeeds atomically with audit record
        PayrollService.reverse_payroll_run(run, self.admin, note="Fix bonus")
        run.refresh_from_db()
        self.assertEqual(run.status, PayrollRunStatus.DRAFT)
        self.assertTrue(
            PayrollWorkflowAudit.objects.filter(
                payroll_run=run,
                from_status=PayrollRunStatus.APPROVED_LOCKED,
                to_status=PayrollRunStatus.DRAFT,
            ).exists()
        )


class PayrollRunPostgreSQLConcurrencyTests(TransactionTestCase):
    @unittest.skipUnless(
        connection.vendor == "postgresql",
        "Row-lock contention test between approval and adjustment requires PostgreSQL",
    )
    def test_3_approval_wins_lock_and_blocks_waiting_adjustment(self):
        admin = User.objects.create_superuser(email="pg_adm@example.com", password="Password123!", role="admin")
        branch = Branch.objects.create(name="PG Lock Branch", latitude=23.81, longitude=90.41, radius_meters=200)
        dept = Department.objects.create(name="PG Lock Dept", is_global=True)
        desig = Designation.objects.create(name="PG Lock Officer")
        emp = Employee.objects.create(
            employee_number="PG-LCK-001",
            first_name="PG",
            last_name="Lock",
            phone="01760000999",
            branch=branch,
            department=dept,
            designation=desig,
            joined_date=date(2025, 1, 1),
            status=EmployeeStatus.ACTIVE,
        )
        basic = SalaryComponent.objects.create(
            name="Basic",
            code="BASIC_PG_L",
            type=SalaryComponentType.EARNING,
            value_type=SalaryComponentValueType.PERCENTAGE,
            value=Decimal("100.00"),
            is_active=True,
        )
        bonus = SalaryComponent.objects.create(
            name="Bonus",
            code="BONUS_PG_L",
            type=SalaryComponentType.EARNING,
            value_type=SalaryComponentValueType.FIXED,
            value=Decimal("0.00"),
            is_active=True,
        )
        struct = SalaryStructure.objects.create(name="PG Lock Struct", is_active=True)
        SalaryStructureComponent.objects.create(
            salary_structure=struct,
            salary_component=basic,
            value_type=SalaryComponentValueType.PERCENTAGE,
            value=Decimal("100.00"),
        )
        EmployeeSalaryAssignment.objects.create(
            employee=emp,
            salary_structure=struct,
            gross_salary=Decimal("30000.00"),
            effective_from=date(2025, 1, 1),
            payment_mode=PaymentMode.BANK,
        )
        run = PayrollRun.objects.create(
            name="PG Race Run",
            period_start=date(2025, 10, 1),
            period_end=date(2025, 10, 31),
            status=PayrollRunStatus.DRAFT,
            configuration_snapshot={"working_day_basis": "fixed_30", "overtime_multiplier": "1.50"},
        )
        calc = PayrollService.run_payroll_for_employee(run, emp)
        PayrollService.transition_payroll_status(run, PayrollRunStatus.REVIEW, admin)

        lock_acquired = threading.Event()
        release_approval = threading.Event()
        adj_result = []

        def _approver():
            close_old_connections()
            with transaction.atomic():
                locked_run = PayrollRun.objects.select_for_update().get(pk=run.pk)
                lock_acquired.set()
                release_approval.wait(timeout=5)
                PayrollService.transition_payroll_status(locked_run, PayrollRunStatus.APPROVED_LOCKED, admin)
            close_old_connections()

        def _adjuster():
            close_old_connections()
            lock_acquired.wait(timeout=5)
            try:
                with transaction.atomic():
                    locked_run = PayrollRun.objects.select_for_update().get(pk=run.pk)
                    if locked_run.status in [PayrollRunStatus.APPROVED_LOCKED, PayrollRunStatus.DISBURSED]:
                        raise ValidationError("Locked")
                    PayrollAdjustment.objects.create(
                        payroll_run=locked_run,
                        employee=emp,
                        component=bonus,
                        amount=Decimal("500.00"),
                        type=SalaryComponentType.EARNING,
                        reason="Race",
                        created_by=admin,
                    )
                    PayrollService.recalculate_employee_for_adjustment(locked_run, emp, calc)
                adj_result.append("committed")
            except ValidationError:
                adj_result.append("rejected")
            finally:
                close_old_connections()

        t_app = threading.Thread(target=_approver)
        t_adj = threading.Thread(target=_adjuster)
        t_app.start()
        t_adj.start()
        lock_acquired.wait(timeout=5)
        release_approval.set()
        t_app.join()
        t_adj.join()

        self.assertEqual(adj_result, ["rejected"])
        self.assertEqual(PayrollAdjustment.objects.filter(payroll_run=run).count(), 0)
