from datetime import date
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from apps.admin_panel.dashboard_services import get_hr_dashboard_data
from apps.branches.models import Branch
from apps.employees.forms import AssetReassignForm
from apps.employees.models import (
    ALLOWED_LOGIN_STATUSES,
    Asset,
    AssetAssignment,
    AssetType,
    Department,
    Designation,
    Employee,
    EmployeeProfile,
    EmployeeStatus,
    EmploymentHistory,
    WORKING_STATUSES,
)
from apps.payroll.configuration_service import PayrollConfigurationService
from apps.payroll.models import EmployeeSalaryAssignment, PaymentMode, PayrollRun, SalaryStructure
from apps.payroll.services import PayrollService

User = get_user_model()


class WorkingStatusesTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.superuser = User.objects.create_superuser(
            email="ws_admin@example.com", password="Password123!"
        )
        cls.branch = Branch.objects.create(
            name="WS Branch", latitude=23.81, longitude=90.41, radius_meters=200
        )
        cls.dept = Department.objects.create(name="WS Dept", is_global=True)
        cls.desig = Designation.objects.create(name="WS Officer")
        cls.structure = SalaryStructure.objects.create(name="WS Standard", is_active=True)

        cls.working_emps = {}
        for idx, st in enumerate(
            [
                EmployeeStatus.ACTIVE,
                EmployeeStatus.PROBATION,
                EmployeeStatus.CONFIRMED,
                EmployeeStatus.PROMOTED,
                EmployeeStatus.DEMOTED,
                EmployeeStatus.TRANSFERRED,
                EmployeeStatus.NOTICE_PERIOD,
            ],
            start=1,
        ):
            u = User.objects.create_user(email=f"ws_work_{idx}@example.com", password="Password123!", role="staff")
            emp = Employee.objects.create(
                user=u,
                employee_number=f"WS-W-{idx:03d}",
                first_name="Working",
                last_name=st,
                branch=cls.branch,
                department=cls.dept,
                designation=cls.desig,
                joined_date=date(2025, 1, 1),
                status=st,
            )
            EmployeeProfile.objects.create(
                user=u,
                master_employee=emp,
                employee_id=emp.employee_number,
                full_name=emp.get_full_name(),
                phone=f"017200000{idx:02d}",
                branch=cls.branch,
                is_active=True,
                joined_date=date(2025, 1, 1),
            )
            cls.working_emps[st] = emp

        cls.terminated_emp = Employee.objects.create(
            employee_number="WS-TERM-001",
            first_name="Term",
            last_name="Emp",
            branch=cls.branch,
            department=cls.dept,
            designation=cls.desig,
            joined_date=date(2025, 1, 1),
            status=EmployeeStatus.TERMINATED,
        )
        EmploymentHistory.objects.create(
            employee=cls.terminated_emp,
            field_changed="status",
            old_value="Active",
            new_value="Terminated",
            effective_date=date(2025, 12, 31),
        )
        cls.suspended_emp = Employee.objects.create(
            employee_number="WS-SUSP-001",
            first_name="Susp",
            last_name="Emp",
            branch=cls.branch,
            department=cls.dept,
            designation=cls.desig,
            joined_date=date(2025, 1, 1),
            status=EmployeeStatus.ACTIVE,
            is_suspended=True,
        )

    def test_working_statuses_and_canonical_is_active(self):
        self.assertEqual(set(WORKING_STATUSES), set(ALLOWED_LOGIN_STATUSES))
        for st, emp in self.working_emps.items():
            self.assertTrue(emp.canonical_is_active, f"Expected {st} to be canonical_is_active")
            self.assertTrue(emp.legacy_profile.canonical_is_active)
        self.assertFalse(self.terminated_emp.canonical_is_active)
        self.assertFalse(self.suspended_emp.canonical_is_active)

    def test_payroll_salary_setup_destinations_readiness_and_simulate(self):
        client = Client()
        client.force_login(self.superuser)

        # Salary setup default (?status=active) includes probation, excludes terminated & suspended
        setup_resp = client.get(reverse("payroll:employee_salary_setup"))
        self.assertEqual(setup_resp.status_code, 200)
        setup_pks = {e.pk for e in setup_resp.context["employees"]}
        self.assertIn(self.working_emps[EmployeeStatus.PROBATION].pk, setup_pks)
        self.assertNotIn(self.terminated_emp.pk, setup_pks)
        self.assertNotIn(self.suspended_emp.pk, setup_pks)

        # Salary setup ?status=inactive includes terminated & suspended, excludes working
        inactive_resp = client.get(reverse("payroll:employee_salary_setup"), {"status": "inactive"})
        self.assertEqual(inactive_resp.status_code, 200)
        inactive_pks = {e.pk for e in inactive_resp.context["employees"]}
        self.assertIn(self.terminated_emp.pk, inactive_pks)
        self.assertIn(self.suspended_emp.pk, inactive_pks)
        self.assertNotIn(self.working_emps[EmployeeStatus.PROBATION].pk, inactive_pks)

        # Payment destinations list includes probation, excludes terminated & suspended
        dest_resp = client.get(reverse("payroll:payment_destinations"))
        self.assertEqual(dest_resp.status_code, 200)
        dest_pks = {row["employee"].pk for row in dest_resp.context["destinations_data"]}
        self.assertIn(self.working_emps[EmployeeStatus.PROBATION].pk, dest_pks)
        self.assertNotIn(self.terminated_emp.pk, dest_pks)
        self.assertNotIn(self.suspended_emp.pk, dest_pks)

        # Unassigned warning includes probation
        run = PayrollRun.objects.create(
            name="WS Test Run",
            period_start=date(2026, 3, 1),
            period_end=date(2026, 3, 31),
        )
        readiness = PayrollService.check_run_readiness(
            run, employees=Employee.objects.filter(pk__in=[self.working_emps[EmployeeStatus.PROBATION].pk, self.terminated_emp.pk])
        )
        unassigned_pks = {r.employee.pk for r in readiness["incomplete_employees"]}
        self.assertIn(self.working_emps[EmployeeStatus.PROBATION].pk, unassigned_pks)
        self.assertNotIn(self.terminated_emp.pk, unassigned_pks)

        # Configuration simulate_payroll includes probation when sampled (with assignment)
        EmployeeSalaryAssignment.objects.create(
            employee=self.working_emps[EmployeeStatus.PROBATION],
            salary_structure=self.structure,
            gross_salary=Decimal("20000.00"),
            effective_from=date(2025, 1, 1),
            payment_mode=PaymentMode.CASH,
        )
        EmployeeSalaryAssignment.objects.create(
            employee=self.terminated_emp,
            salary_structure=self.structure,
            gross_salary=Decimal("20000.00"),
            effective_from=date(2025, 1, 1),
            payment_mode=PaymentMode.CASH,
        )
        sim = PayrollConfigurationService.simulate_payroll(
            tenant=None,
            user=self.superuser,
            sample_employees=[self.working_emps[EmployeeStatus.PROBATION], self.terminated_emp],
        )
        self.assertEqual(sim["summary"]["employee_count"], 1)

    def test_asset_reassign_form_and_dashboard_employee_list_parity(self):
        asset = Asset.objects.create(asset_tag="WS-LAP-1", asset_type=AssetType.LAPTOP, name="Laptop")
        assignment = AssetAssignment.objects.create(
            asset=asset,
            employee=self.working_emps[EmployeeStatus.ACTIVE],
            assigned_date=date(2025, 2, 1),
        )
        form = AssetReassignForm(current_assignment=assignment)
        reassign_pks = set(form.fields["new_employee"].queryset.values_list("pk", flat=True))
        self.assertIn(self.working_emps[EmployeeStatus.PROBATION].pk, reassign_pks)
        self.assertIn(self.working_emps[EmployeeStatus.NOTICE_PERIOD].pk, reassign_pks)
        self.assertNotIn(self.terminated_emp.pk, reassign_pks)
        self.assertNotIn(self.suspended_emp.pk, reassign_pks)

        # Dashboard active count == employee list ?status=active count
        client = Client()
        client.force_login(self.superuser)
        dash_data = get_hr_dashboard_data(self.superuser)
        list_active_resp = client.get(reverse("employees:master_list"), {"status": "active"})
        self.assertEqual(list_active_resp.status_code, 200)
        list_active_count = list_active_resp.context["paginator"].count
        self.assertEqual(dash_data["active_employees_count"], list_active_count)
        self.assertEqual(list_active_count, len(WORKING_STATUSES))

        list_inactive_resp = client.get(reverse("employees:master_list"), {"status": "inactive"})
        self.assertEqual(list_inactive_resp.status_code, 200)
        inactive_pks = {e.pk for e in list_inactive_resp.context["employees"]}
        self.assertIn(self.terminated_emp.pk, inactive_pks)
        self.assertIn(self.suspended_emp.pk, inactive_pks)
        self.assertNotIn(self.working_emps[EmployeeStatus.PROBATION].pk, inactive_pks)

        print(
            f"\n[WORKING STATUSES EXAMPLE] Dashboard active={dash_data['active_employees_count']} | "
            f"Employee list(?status=active)={list_active_count} | Working statuses={list(WORKING_STATUSES)}"
        )
