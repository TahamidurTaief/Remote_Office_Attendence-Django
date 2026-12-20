from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.core.exceptions import ValidationError
from django.db import connection
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.branches.models import Branch
from apps.employees.models import Department, Designation, Employee, EmployeeStatus
from apps.payroll.models import (
    EmployeePayrollCalculation,
    EmployeeSalaryAssignment,
    PaymentMode,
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


class SaferPayrollWorkflowTransitionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_superuser(
            email="wf_admin@example.com", password="Password123!"
        )
        cls.branch = Branch.objects.create(
            name="WF Branch", latitude=23.81, longitude=90.41, radius_meters=200
        )
        cls.dept = Department.objects.create(name="WF Dept", is_global=True)
        cls.desig = Designation.objects.create(name="WF Officer")

        cls.basic = SalaryComponent.objects.create(
            name="Basic",
            code="WF_BASIC",
            type=SalaryComponentType.EARNING,
            value_type=SalaryComponentValueType.PERCENTAGE,
            value=Decimal("100.00"),
            is_active=True,
        )
        cls.struct = SalaryStructure.objects.create(name="WF Standard", is_active=True)
        SalaryStructureComponent.objects.create(
            salary_structure=cls.struct,
            salary_component=cls.basic,
            value_type=SalaryComponentValueType.PERCENTAGE,
            value=Decimal("100.00"),
        )

    def setUp(self):
        self.client = Client()
        self.client.force_login(self.admin)

    def _make_emp_with_assignment(self, num, first, p_start=date(2026, 11, 1)):
        emp = Employee.objects.create(
            employee_number=num,
            first_name=first,
            last_name="Tester",
            branch=self.branch,
            department=self.dept,
            designation=self.desig,
            joined_date=date(2026, 1, 1),
            status=EmployeeStatus.ACTIVE,
        )
        EmployeeSalaryAssignment.objects.create(
            employee=emp,
            salary_structure=self.struct,
            gross_salary=Decimal("30000.00"),
            payment_mode=PaymentMode.BANK,
            effective_from=p_start,
            effective_to=None,
        )
        return emp

    def test_double_approve_creates_one_audit_and_returns_already_approved(self):
        emp = self._make_emp_with_assignment("WF-001", "Alice")
        run = PayrollRun.objects.create(
            name="Nov 2026",
            period_start=date(2026, 11, 1),
            period_end=date(2026, 11, 30),
            status=PayrollRunStatus.DRAFT,
        )
        PayrollService.run_payroll_for_employee(run, emp)
        PayrollService.transition_payroll_status(run, PayrollRunStatus.REVIEW, self.admin)

        url = reverse("payroll:payroll_run_transition", kwargs={"pk": run.pk})
        r1 = self.client.post(url, data={"target_status": PayrollRunStatus.APPROVED_LOCKED}, follow=True)
        self.assertEqual(r1.status_code, 200)
        run.refresh_from_db()
        self.assertEqual(run.status, PayrollRunStatus.APPROVED_LOCKED)
        self.assertEqual(
            PayrollWorkflowAudit.objects.filter(
                payroll_run=run, to_status=PayrollRunStatus.APPROVED_LOCKED
            ).count(),
            1,
        )

        # Second approve (double-click or second user) -> "already approved", no second audit
        r2 = self.client.post(url, data={"target_status": PayrollRunStatus.APPROVED_LOCKED}, follow=True)
        self.assertEqual(r2.status_code, 200)
        msgs = [m.message for m in get_messages(r2.wsgi_request)]
        self.assertTrue(any("already approved" in m.lower() for m in msgs), f"Got: {msgs}")
        self.assertEqual(
            PayrollWorkflowAudit.objects.filter(
                payroll_run=run, to_status=PayrollRunStatus.APPROVED_LOCKED
            ).count(),
            1,
        )

    def test_send_back_review_to_draft_requires_note_and_records_audit(self):
        emp = self._make_emp_with_assignment("WF-002", "Bob")
        run = PayrollRun.objects.create(
            name="Nov 2026 SendBack",
            period_start=date(2026, 11, 1),
            period_end=date(2026, 11, 30),
            status=PayrollRunStatus.DRAFT,
        )
        PayrollService.run_payroll_for_employee(run, emp)
        PayrollService.transition_payroll_status(run, PayrollRunStatus.REVIEW, self.admin)

        with self.assertRaises(ValidationError):
            PayrollService.transition_payroll_status(run, PayrollRunStatus.DRAFT, self.admin, note="")

        PayrollService.transition_payroll_status(run, PayrollRunStatus.DRAFT, self.admin, note="fix OT")
        run.refresh_from_db()
        self.assertEqual(run.status, PayrollRunStatus.DRAFT)
        audit = PayrollWorkflowAudit.objects.filter(
            payroll_run=run,
            from_status=PayrollRunStatus.REVIEW,
            to_status=PayrollRunStatus.DRAFT,
        ).first()
        self.assertIsNotNone(audit)
        self.assertEqual(audit.note, "fix OT")

        print(
            f"\n[WORKFLOW TRANSITION EXAMPLE] {audit.from_status} -> {audit.to_status} | "
            f"status={run.status}, note='{audit.note}'"
        )

    def test_block_approve_on_zero_calcs_and_missing_assigned_employee(self):
        run = PayrollRun.objects.create(
            name="Nov 2026 Empty",
            period_start=date(2026, 11, 1),
            period_end=date(2026, 11, 30),
            status=PayrollRunStatus.DRAFT,
        )
        PayrollService.transition_payroll_status(run, PayrollRunStatus.REVIEW, self.admin)
        with self.assertRaisesMessage(ValidationError, "Sync first"):
            PayrollService.transition_payroll_status(run, PayrollRunStatus.APPROVED_LOCKED, self.admin)

        # Add calc for emp1, but emp2 has an open assignment and NO calc -> blocked
        emp1 = self._make_emp_with_assignment("WF-003", "Carol")
        self._make_emp_with_assignment("WF-004", "Dave")
        PayrollService.transition_payroll_status(run, PayrollRunStatus.DRAFT, self.admin, note="need sync")
        PayrollService.run_payroll_for_employee(run, emp1)
        PayrollService.transition_payroll_status(run, PayrollRunStatus.REVIEW, self.admin)

        with self.assertRaisesMessage(ValidationError, "WF-004"):
            PayrollService.transition_payroll_status(run, PayrollRunStatus.APPROVED_LOCKED, self.admin)

    def test_audit_snapshot_bounded_queries_no_n_plus_one(self):
        run = PayrollRun.objects.create(
            name="Nov 2026 N+1",
            period_start=date(2026, 11, 1),
            period_end=date(2026, 11, 30),
            status=PayrollRunStatus.DRAFT,
        )
        for i in range(10):
            emp = self._make_emp_with_assignment(f"WF-N1-{i}", f"Emp{i}")
            PayrollService.run_payroll_for_employee(run, emp)
        PayrollService.transition_payroll_status(run, PayrollRunStatus.REVIEW, self.admin)

        with CaptureQueriesContext(connection) as ctx:
            PayrollService.transition_payroll_status(run, PayrollRunStatus.APPROVED_LOCKED, self.admin)
        self.assertLessEqual(len(ctx.captured_queries), 12)

    def test_detail_page_renders_send_back_and_disabled_on_submit_buttons(self):
        emp = self._make_emp_with_assignment("WF-005", "Eve")
        run = PayrollRun.objects.create(
            name="Nov 2026 UI",
            period_start=date(2026, 11, 1),
            period_end=date(2026, 11, 30),
            status=PayrollRunStatus.DRAFT,
        )
        PayrollService.run_payroll_for_employee(run, emp)
        PayrollService.transition_payroll_status(run, PayrollRunStatus.REVIEW, self.admin)

        resp = self.client.get(reverse("payroll:payroll_run_detail", kwargs={"pk": run.pk}))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Send Back to Draft")
        self.assertContains(resp, "Approve &amp; Lock")
        self.assertContains(resp, 'x-bind:disabled="submitting"')
