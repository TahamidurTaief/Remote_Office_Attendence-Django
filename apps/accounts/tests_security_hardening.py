from datetime import date
from decimal import Decimal

from django.contrib.auth import authenticate, get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from apps.accounts.models import SecurityPolicy, UserSession
from apps.accounts.rbac_models import (
    Action,
    DataScope,
    Module,
    Permission,
    Role,
    RolePermission,
    UserRoleAssignment,
)
from apps.attendance.models import Attendance, OvertimeRequest
from apps.branches.models import Branch
from apps.employees.models import Department, Designation, Employee, EmployeeProfile, EmployeeStatus
from apps.expense.models import Expense, ExpenseCategory
from apps.payroll.models import EmployeePayrollCalculation, PayrollRun

User = get_user_model()


class SecurityHardeningTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch_a = Branch.objects.create(name="Sec Branch A", latitude=23.81, longitude=90.41, radius_meters=200)
        cls.branch_b = Branch.objects.create(name="Sec Branch B", latitude=23.82, longitude=90.42, radius_meters=200)
        cls.dept = Department.objects.create(name="Sec Ops", is_global=True)
        cls.desig = Designation.objects.create(name="Sec Eng")

        cls.staff_a = User.objects.create_user(email="sec_a@example.com", phone="01750000001", password="pass", role="staff")
        cls.emp_a = Employee.objects.create(
            user=cls.staff_a, employee_number="SEC-A", first_name="Alice", last_name="Sec",
            phone="01750000001", branch=cls.branch_a, department=cls.dept, designation=cls.desig,
            joined_date=date(2024, 1, 1), status=EmployeeStatus.ACTIVE,
        )
        cls.prof_a = EmployeeProfile.objects.create(
            user=cls.staff_a, master_employee=cls.emp_a, employee_id="SEC-A", full_name="Alice Sec",
            phone="01750000001", branch=cls.branch_a, is_active=True, joined_date=date(2024, 1, 1),
        )

        cls.staff_b = User.objects.create_user(email="sec_b@example.com", phone="01750000002", password="pass", role="staff")
        cls.emp_b = Employee.objects.create(
            user=cls.staff_b, employee_number="SEC-B", first_name="Bob", last_name="Sec",
            phone="01750000002", branch=cls.branch_b, department=cls.dept, designation=cls.desig,
            joined_date=date(2024, 1, 1), status=EmployeeStatus.ACTIVE,
        )
        cls.prof_b = EmployeeProfile.objects.create(
            user=cls.staff_b, master_employee=cls.emp_b, employee_id="SEC-B", full_name="Bob Sec",
            phone="01750000002", branch=cls.branch_b, is_active=True, joined_date=date(2024, 1, 1),
        )

        # Read-only viewer with dashboard.view (should NOT delete expired attendance)
        cls.readonly_user = User.objects.create_user(email="sec_ro@example.com", password="pass", role="staff")
        mod_dash, _ = Module.objects.get_or_create(code="dashboard", defaults={"name": "Dashboard"})
        mod_att, _ = Module.objects.get_or_create(code="attendance", defaults={"name": "Attendance"})
        mod_exp, _ = Module.objects.get_or_create(code="expense", defaults={"name": "Expense"})
        act_view, _ = Action.objects.get_or_create(code="view", defaults={"name": "View"})
        act_app, _ = Action.objects.get_or_create(code="approve", defaults={"name": "Approve"})
        p_dash, _ = Permission.objects.get_or_create(codename="dashboard.view", defaults={"module": mod_dash, "action": act_view, "name": "Dashboard View"})
        p_att_view, _ = Permission.objects.get_or_create(codename="attendance.view", defaults={"module": mod_att, "action": act_view, "name": "Attendance View"})
        p_exp_app, _ = Permission.objects.get_or_create(codename="expense.approve", defaults={"module": mod_exp, "action": act_app, "name": "Expense Approve"})

        role_ro = Role.objects.create(code="sec_ro", name="Sec ReadOnly")
        RolePermission.objects.create(role=role_ro, permission=p_dash, data_scope=DataScope.GLOBAL)
        UserRoleAssignment.objects.create(user=cls.readonly_user, role=role_ro)

        # Branch A manager with attendance.view=BRANCH and expense.approve=BRANCH
        cls.mgr_a = User.objects.create_user(email="sec_mgr_a@example.com", password="pass", role="staff")
        cls.emp_mgr_a = Employee.objects.create(
            user=cls.mgr_a, employee_number="SEC-MA", first_name="Mgr", last_name="A",
            phone="01750000003", branch=cls.branch_a, department=cls.dept, designation=cls.desig,
            joined_date=date(2024, 1, 1), status=EmployeeStatus.ACTIVE,
        )
        cls.prof_mgr_a = EmployeeProfile.objects.create(
            user=cls.mgr_a, master_employee=cls.emp_mgr_a, employee_id="SEC-MA", full_name="Mgr A",
            phone="01750000003", branch=cls.branch_a, is_active=True, joined_date=date(2024, 1, 1),
        )
        role_mgr = Role.objects.create(code="sec_branch_mgr", name="Sec Branch Mgr")
        RolePermission.objects.create(role=role_mgr, permission=p_att_view, data_scope=DataScope.BRANCH)
        RolePermission.objects.create(role=role_mgr, permission=p_exp_app, data_scope=DataScope.BRANCH)
        UserRoleAssignment.objects.create(user=cls.mgr_a, role=role_mgr)

    def _login(self, user):
        self.client.force_login(user)
        UserSession.objects.filter(user=user).update(is_active=False)
        UserSession.objects.create(
            user=user,
            session_key=self.client.session.session_key,
            device_id=f"sec-dev-{user.pk}",
            is_active=True,
        )

    def test_inactive_user_cannot_authenticate(self):
        inactive = User.objects.create_user(email="inactive@example.com", password="pass", role="staff", is_active=False)
        self.assertIsNone(authenticate(username="inactive@example.com", password="pass"))
        inactive.delete()

    def test_process_overtime_blocks_unauthorized_user(self):
        att = Attendance.objects.create(employee=self.prof_a, date=date(2026, 5, 1), status="present")
        ot = OvertimeRequest.objects.create(employee=self.prof_a, date=date(2026, 5, 1), attendance=att, ot_minutes=120, status="pending")
        self._login(self.staff_b)
        resp = self.client.post(reverse("attendance:process_overtime", kwargs={"pk": ot.pk}), {"action": "approve"})
        self.assertEqual(resp.status_code, 403)
        ot.refresh_from_db()
        self.assertEqual(ot.status, "pending")

    def test_employee_timeline_enforces_branch_scope(self):
        self._login(self.mgr_a)
        resp = self.client.get(f"{reverse('attendance:employee_timeline')}?employee_id={self.prof_b.pk}")
        self.assertEqual(resp.status_code, 403)

    def test_readonly_dashboard_user_cannot_delete_expired_attendance(self):
        self._login(self.readonly_user)
        resp = self.client.post(reverse("admin_panel:delete_all_expired"))
        self.assertEqual(resp.status_code, 403)

    def test_branch_expense_approver_cannot_approve_other_branch_pending_finance(self):
        cat = ExpenseCategory.objects.create(name="Sec Travel", code="STRV", is_active=True)
        exp_b = Expense.objects.create(
            employee=self.prof_b, category=cat, amount=Decimal("500.00"),
            description="Cross-branch", status="pending_finance",
        )
        self._login(self.mgr_a)
        resp = self.client.post(reverse("expense:approve_expense", kwargs={"pk": exp_b.pk}))
        self.assertEqual(resp.status_code, 403)
        exp_b.refresh_from_db()
        self.assertEqual(exp_b.status, "pending_finance")

    def test_my_payslips_does_not_match_blank_email_or_phone(self):
        blank_emp = Employee.objects.create(
            employee_number="SEC-BLANK", first_name="Blank", last_name="Emp",
            phone="", personal_email="", branch=self.branch_a, department=self.dept, designation=self.desig,
            joined_date=date(2024, 1, 1), status=EmployeeStatus.ACTIVE,
        )
        run = PayrollRun.objects.create(
            name="May 2026",
            period_start=date(2026, 5, 1), period_end=date(2026, 5, 31),
        )
        EmployeePayrollCalculation.objects.create(
            payroll_run=run,
            employee=blank_emp,
            gross_salary=Decimal("1000.00"),
            payment_mode="cash",
            total_earnings=Decimal("1000.00"),
            total_deductions=Decimal("0.00"),
            net_payable=Decimal("1000.00"),
            bank_payable=Decimal("0.00"),
            cash_payable=Decimal("1000.00"),
            structure_snapshot={},
        )
        unlinked_user = User.objects.create_user(email="unlinked_pay@example.com", phone="", password="pass", role="staff")
        self._login(unlinked_user)
        resp = self.client.get(reverse("payroll:my_payslips"))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(list(resp.context["payslips"]), [])

    def test_mfa_required_blocks_api_sync_without_mfa_setup(self):
        SecurityPolicy.objects.update_or_create(role="staff", defaults={"mfa_required": True})
        self._login(self.staff_a)
        resp = self.client.post("/api/sync/", data="{}", content_type="application/json")
        self.assertEqual(resp.status_code, 403)
        self.assertIn("MFA setup required", resp.json().get("error", ""))
