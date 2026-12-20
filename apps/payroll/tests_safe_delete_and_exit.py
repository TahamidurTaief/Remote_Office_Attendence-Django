from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.test import Client, TestCase
from django.urls import reverse
from django.utils import timezone

from apps.branches.models import Branch
from apps.employees.models import (
    Department,
    Designation,
    Employee,
    EmployeeStatus,
    EmploymentHistory,
)
from apps.employees.views import _apply_transition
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


class SafeDeleteAndExitSalaryTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.superuser = User.objects.create_superuser(
            email="safe_delete_admin@example.com", password="Password123!"
        )
        cls.branch = Branch.objects.create(
            name="HQ Branch", latitude=23.81, longitude=90.41, radius_meters=200
        )
        cls.dept = Department.objects.create(name="Engineering", is_global=True)
        cls.desig = Designation.objects.create(name="Software Engineer")

        cls.basic = SalaryComponent.objects.create(
            name="Basic",
            code="BASIC",
            type=SalaryComponentType.EARNING,
            value_type=SalaryComponentValueType.PERCENTAGE,
            value=Decimal("60.00"),
            is_active=True,
        )
        cls.hra = SalaryComponent.objects.create(
            name="House Rent Allowance",
            code="HRA",
            type=SalaryComponentType.EARNING,
            value_type=SalaryComponentValueType.PERCENTAGE,
            value=Decimal("40.00"),
            is_active=True,
        )
        cls.unused_comp = SalaryComponent.objects.create(
            name="Temp Allowance",
            code="TEMP",
            type=SalaryComponentType.EARNING,
            value_type=SalaryComponentValueType.FIXED,
            value=Decimal("500.00"),
            is_active=True,
        )

        cls.struct_std = SalaryStructure.objects.create(name="Standard", is_active=True)
        cls.struct_senior = SalaryStructure.objects.create(name="Senior", is_active=True)

        for struct in (cls.struct_std, cls.struct_senior):
            SalaryStructureComponent.objects.create(
                salary_structure=struct,
                salary_component=cls.basic,
                value_type=SalaryComponentValueType.PERCENTAGE,
                value=Decimal("60.00"),
            )
            SalaryStructureComponent.objects.create(
                salary_structure=struct,
                salary_component=cls.hra,
                value_type=SalaryComponentValueType.PERCENTAGE,
                value=Decimal("40.00"),
            )

    def setUp(self):
        self.client = Client()
        self.client.force_login(self.superuser)

    def test_delete_component_used_in_structures_blocked_and_deactivate(self):
        resp = self.client.post(
            reverse("payroll:salary_component_delete", kwargs={"pk": self.hra.pk}),
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        msgs = [m.message for m in get_messages(resp.wsgi_request)]
        self.assertTrue(
            any("Used in: Senior, Standard. Deactivate it instead." in m for m in msgs),
            f"Expected structure usage error, got: {msgs}",
        )
        self.assertTrue(SalaryComponent.objects.filter(pk=self.hra.pk).exists())
        self.assertEqual(
            SalaryStructureComponent.objects.filter(salary_component=self.hra).count(), 2
        )

        # Deactivate action marks component inactive without deleting it
        resp_deact = self.client.post(
            reverse("payroll:salary_component_deactivate", kwargs={"pk": self.hra.pk}),
            follow=True,
        )
        self.assertEqual(resp_deact.status_code, 200)
        self.hra.refresh_from_db()
        self.assertFalse(self.hra.is_active)

        # Unused component can still be deleted
        resp_del_unused = self.client.post(
            reverse("payroll:salary_component_delete", kwargs={"pk": self.unused_comp.pk}),
            follow=True,
        )
        self.assertEqual(resp_del_unused.status_code, 200)
        self.assertFalse(SalaryComponent.objects.filter(pk=self.unused_comp.pk).exists())

    def test_terminated_on_15_dec_closes_assignment_and_dec_payroll_pays_15_days(self):
        rahim = Employee.objects.create(
            employee_number="EMP-RAHIM",
            first_name="Rahim",
            last_name="Uddin",
            branch=self.branch,
            department=self.dept,
            designation=self.desig,
            joined_date=date(2026, 1, 1),
            status=EmployeeStatus.ACTIVE,
        )
        assign = EmployeeSalaryAssignment.objects.create(
            employee=rahim,
            salary_structure=self.struct_std,
            gross_salary=Decimal("31000.00"),
            payment_mode=PaymentMode.BANK,
            effective_from=date(2026, 12, 1),
            effective_to=None,
        )

        class _Req:
            to_status = EmployeeStatus.TERMINATED
            reason = "Contract ended"
            effective_date = date(2026, 12, 15)

        _apply_transition(rahim, _Req(), self.superuser)

        rahim.refresh_from_db()
        assign.refresh_from_db()
        self.assertEqual(rahim.status, EmployeeStatus.TERMINATED)
        self.assertEqual(assign.effective_to, date(2026, 12, 15))
        self.assertTrue(
            EmploymentHistory.objects.filter(
                employee=rahim,
                field_changed="status",
                effective_date=date(2026, 12, 15),
            ).exists()
        )

        dec_run = PayrollRun.objects.create(
            name="December 2026",
            period_start=date(2026, 12, 1),
            period_end=date(2026, 12, 31),
            status=PayrollRunStatus.DRAFT,
        )
        calc = PayrollService.run_payroll_for_employee(
            payroll_run=dec_run,
            employee=rahim,
            unpaid_absent_days=Decimal("0.00"),
            other_deduction=Decimal("0.00"),
            ot_hours=Decimal("0.00"),
        )
        segs = calc.salary_segments
        self.assertEqual(len(segs), 1)
        self.assertEqual(segs[0]["days"], 15)
        self.assertEqual(calc.total_earnings, Decimal("15000.00"))

        print(
            f"\n[SAFE DELETE & EXIT EXAMPLE] Rahim terminated {assign.effective_to} -> "
            f"Dec payroll days={segs[0]['days']}, total_earnings={calc.total_earnings}"
        )

    def test_lifecycle_modal_shows_salary_will_stop_and_locked_payroll_warning(self):
        today = timezone.now().date()
        emp = Employee.objects.create(
            employee_number="EMP-MODAL",
            first_name="Karim",
            last_name="Mia",
            branch=self.branch,
            department=self.dept,
            designation=self.desig,
            joined_date=date(2026, 1, 1),
            status=EmployeeStatus.NOTICE_PERIOD,
        )
        assign = EmployeeSalaryAssignment.objects.create(
            employee=emp,
            salary_structure=self.struct_std,
            gross_salary=Decimal("30000.00"),
            payment_mode=PaymentMode.BANK,
            effective_from=date(2026, 1, 1),
            effective_to=None,
        )
        month_start = today.replace(day=1)
        if today.month == 12:
            month_end = date(today.year, 12, 31)
        else:
            from datetime import timedelta
            month_end = date(today.year, today.month + 1, 1) - timedelta(days=1)

        locked_run = PayrollRun.objects.create(
            name="Locked Run",
            period_start=month_start,
            period_end=month_end,
            status=PayrollRunStatus.APPROVED_LOCKED,
        )
        locked_calc = EmployeePayrollCalculation.objects.create(
            payroll_run=locked_run,
            employee=emp,
            gross_salary=Decimal("30000.00"),
            payment_mode=PaymentMode.BANK,
            total_earnings=Decimal("30000.00"),
            total_deductions=Decimal("0.00"),
            net_payable=Decimal("30000.00"),
            bank_payable=Decimal("30000.00"),
            cash_payable=Decimal("0.00"),
            structure_snapshot={"segments": []},
        )

        # GET modal shows "Salary will stop on <date>" and locked payroll warning
        get_resp = self.client.get(
            reverse("employees:lifecycle_action", kwargs={"pk": emp.pk}) + "?to_status=resigned"
        )
        self.assertEqual(get_resp.status_code, 200)
        self.assertContains(get_resp, "Salary will stop on")
        self.assertContains(get_resp, today.strftime("%Y-%m-%d"))
        self.assertContains(get_resp, f"already in locked payroll {month_start.strftime('%B %Y')}")

        # POST transition emits warning and does NOT alter locked run/calculation
        post_resp = self.client.post(
            reverse("employees:lifecycle_action", kwargs={"pk": emp.pk}),
            data={
                "to_status": "resigned",
                "reason": "Personal reasons",
                "effective_date": today.strftime("%Y-%m-%d"),
            },
            follow=True,
        )
        self.assertEqual(post_resp.status_code, 200)
        msgs = [m.message for m in get_messages(post_resp.wsgi_request)]
        self.assertTrue(
            any(f"already in locked payroll {month_start.strftime('%B %Y')}" in m for m in msgs),
            f"Expected locked payroll warning, got: {msgs}",
        )
        locked_run.refresh_from_db()
        locked_calc.refresh_from_db()
        self.assertEqual(locked_run.status, PayrollRunStatus.APPROVED_LOCKED)
        self.assertEqual(locked_calc.net_payable, Decimal("30000.00"))
        assign.refresh_from_db()
        self.assertEqual(assign.effective_to, today)

    def test_edge_cases_no_open_assignment_and_archive_reactivate(self):
        emp = Employee.objects.create(
            employee_number="EMP-EDGE",
            first_name="Salma",
            last_name="Begum",
            branch=self.branch,
            department=self.dept,
            designation=self.desig,
            joined_date=date(2026, 1, 1),
            status=EmployeeStatus.ACTIVE,
        )

        class _ResignReq:
            to_status = EmployeeStatus.RESIGNED
            reason = "Resigned without salary assignment"
            effective_date = date(2026, 12, 10)

        # No open assignment -> just saves exit date
        _apply_transition(emp, _ResignReq(), self.superuser)
        emp.refresh_from_db()
        self.assertEqual(emp.status, EmployeeStatus.RESIGNED)
        self.assertTrue(
            EmploymentHistory.objects.filter(
                employee=emp, field_changed="status", effective_date=date(2026, 12, 10)
            ).exists()
        )

        # Create a closed assignment, archive, then reactivate -> assignment stays closed
        closed_assign = EmployeeSalaryAssignment.objects.create(
            employee=emp,
            salary_structure=self.struct_std,
            gross_salary=Decimal("25000.00"),
            payment_mode=PaymentMode.BANK,
            effective_from=date(2026, 1, 1),
            effective_to=date(2026, 12, 10),
        )

        class _ArchiveReq:
            to_status = EmployeeStatus.ARCHIVED
            reason = "Archiving exited employee"
            effective_date = date(2026, 12, 11)

        class _ReactivateReq:
            to_status = EmployeeStatus.ACTIVE
            reason = "Rehired"
            effective_date = date(2026, 12, 20)

        _apply_transition(emp, _ArchiveReq(), self.superuser)
        _apply_transition(emp, _ReactivateReq(), self.superuser)
        closed_assign.refresh_from_db()
        self.assertEqual(closed_assign.effective_to, date(2026, 12, 10))
