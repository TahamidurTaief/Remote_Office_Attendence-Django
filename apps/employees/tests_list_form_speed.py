from datetime import date
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import connection
from django.test import Client, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.accounts.models import DataScope
from apps.accounts.rbac_models import Action, Module, Permission, Role, RolePermission, UserRoleAssignment
from apps.branches.models import Branch
from apps.employees.forms import EmployeeMasterForm, WizardStep2Form
from apps.employees.models import Department, Designation, Employee, EmployeeProfile, EmployeeStatus

User = get_user_model()


class EmployeeListAndFormSpeedTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch_dhaka = Branch.objects.create(
            name="Dhaka HQ", address="Dhaka", latitude=23.81, longitude=90.41
        )
        cls.branch_ctg = Branch.objects.create(
            name="Chattogram", address="Ctg", latitude=22.35, longitude=91.78
        )
        cls.dept = Department.objects.create(name="Engineering", code="ENG", is_global=True)
        cls.desig = Designation.objects.create(name="Engineer", code="SWE", department=cls.dept)

        cls.superuser = User.objects.create_superuser(
            email="su_speed@example.com", password="Password123!"
        )
        cls.hr_user = User.objects.create_user(
            email="hr_speed@example.com", password="Password123!", role="hr"
        )
        hr_role = Role.objects.create(name="Branch HR Speed", code="branch_hr_speed", is_active=True)
        for code in ("employees.view", "employees.add", "employees.edit", "dashboard.view"):
            mod_code, act_code = code.split(".")
            mod, _ = Module.objects.get_or_create(code=mod_code, defaults={"name": mod_code.title()})
            act, _ = Action.objects.get_or_create(code=act_code, defaults={"name": act_code.title()})
            perm, _ = Permission.objects.get_or_create(
                codename=code, defaults={"name": code, "module": mod, "action": act}
            )
            RolePermission.objects.create(role=hr_role, permission=perm, data_scope=DataScope.BRANCH)
        UserRoleAssignment.objects.create(user=cls.hr_user, role=hr_role)

        cls.hr_emp = Employee.objects.create(
            employee_number="HR-SPD-001",
            first_name="HR",
            last_name="Dhaka",
            branch=cls.branch_dhaka,
            department=cls.dept,
            designation=cls.desig,
            user=cls.hr_user,
            status=EmployeeStatus.ACTIVE,
            joined_date=date(2025, 1, 1),
        )
        EmployeeProfile.objects.create(
            user=cls.hr_user,
            master_employee=cls.hr_emp,
            branch=cls.branch_dhaka,
            employee_id=cls.hr_emp.employee_number,
            full_name="HR Dhaka",
            department="Engineering",
            designation="Engineer",
            phone="+8801711111111",
            joined_date=date(2025, 1, 1),
            is_active=True,
        )

    def _seed_employees(self, count, prefix="EMP", first_name_prefix="User", offset=0):
        emps = [
            Employee(
                employee_number=f"{prefix}-{i:04d}",
                first_name=f"{first_name_prefix}{i:03d}",
                last_name=f"Last{i:03d}",
                personal_email=f"{prefix.lower()}{i:04d}@example.com",
                phone=f"+88018{offset + i:08d}",
                branch=self.branch_dhaka if i % 2 == 0 else self.branch_ctg,
                department=self.dept,
                designation=self.desig,
                reporting_manager=self.hr_emp,
                status=EmployeeStatus.ACTIVE,
                joined_date=date(2025, 1, 1),
            )
            for i in range(count)
        ]
        Employee.objects.bulk_create(emps)
        created = list(Employee.objects.filter(employee_number__startswith=f"{prefix}-").order_by("id"))
        EmployeeProfile.objects.bulk_create(
            [
                EmployeeProfile(
                    master_employee=e,
                    branch=e.branch,
                    employee_id=e.employee_number,
                    full_name=f"{e.first_name} {e.last_name}",
                    department=self.dept.name,
                    designation=self.desig.name,
                    phone=e.phone,
                    joined_date=e.joined_date,
                    is_active=True,
                )
                for e in created
            ]
        )
        return created

    def _login_and_warmup(self, user):
        client = Client()
        client.force_login(user)
        # Warm session/user_session + cache once before strict query count assertions
        client.get(reverse("employees:employee_list"))
        return client

    @override_settings(SESSION_SAVE_EVERY_REQUEST=False)
    def test_list_page_query_count_constant_10_vs_50_and_zero_writes(self):
        client = self._login_and_warmup(self.superuser)
        url = reverse("employees:employee_list")

        self._seed_employees(9, prefix="TEN")  # +1 hr_emp = 10 total
        with CaptureQueriesContext(connection) as ctx_10:
            resp_10 = client.get(url)
        self.assertEqual(resp_10.status_code, 200)
        q_10 = len(ctx_10)
        writes_10 = [
            q["sql"] for q in ctx_10
            if q["sql"].lstrip().startswith(("INSERT", "UPDATE", "DELETE"))
        ]
        self.assertEqual(writes_10, [])
        self.assertLess(q_10, 15)

        self._seed_employees(40, prefix="FIFTY", offset=100)  # 50 total
        with self.assertNumQueries(q_10):
            resp_50 = client.get(url)
        self.assertEqual(resp_50.status_code, 200)

        with CaptureQueriesContext(connection) as ctx_htmx:
            resp_htmx = client.get(url, HTTP_HX_REQUEST="true")
        self.assertEqual(resp_htmx.status_code, 200)
        self.assertLessEqual(len(ctx_htmx), 10)
        self.assertNotIn("employee-drawer-", resp_htmx.content.decode("utf-8"))

    @override_settings(SESSION_SAVE_EVERY_REQUEST=False)
    def test_list_page_500_employees_under_15_queries_zero_writes(self):
        self._seed_employees(500, prefix="FIVEH")
        client = self._login_and_warmup(self.superuser)

        with CaptureQueriesContext(connection) as ctx:
            resp = client.get(reverse("employees:employee_list"))
        self.assertEqual(resp.status_code, 200)
        self.assertLess(len(ctx), 15)
        writes = [
            q["sql"] for q in ctx
            if q["sql"].lstrip().startswith(("INSERT", "UPDATE", "DELETE"))
        ]
        self.assertEqual(writes, [])

    def test_reconcile_removed_from_get_runs_via_banner_post_and_idempotent_command(self):
        # Create unlinked profile via bulk_create (simulates legacy/unlinked rows)
        EmployeeProfile.objects.bulk_create(
            [
                EmployeeProfile(
                    branch=self.branch_dhaka,
                    employee_id="UNLINK-100",
                    full_name="Unlinked One",
                    department="Engineering",
                    designation="Engineer",
                    phone="+8801912345678",
                    joined_date=date(2025, 1, 1),
                    is_active=True,
                )
            ]
        )

        client = self._login_and_warmup(self.superuser)
        with patch(
            "apps.employees.reconciliation.reconcile_all_employee_profiles",
            side_effect=AssertionError("reconcile_all_employee_profiles must not run on GET"),
        ):
            resp = client.get(reverse("employees:employee_list"))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertIn("1 profile need sync", html)
        self.assertTrue(EmployeeProfile.objects.filter(employee_id="UNLINK-100", master_employee__isnull=True).exists())

        # POST sync button runs reconciliation
        post_resp = client.post(reverse("employees:reconcile_profiles"))
        self.assertEqual(post_resp.status_code, 302)
        prof = EmployeeProfile.objects.get(employee_id="UNLINK-100")
        self.assertIsNotNone(prof.master_employee_id)

        # Management command is idempotent when run twice
        EmployeeProfile.objects.bulk_create(
            [
                EmployeeProfile(
                    branch=self.branch_dhaka,
                    employee_id="UNLINK-200",
                    full_name="Unlinked Two",
                    department="Engineering",
                    designation="Engineer",
                    phone="+8801912345679",
                    joined_date=date(2025, 1, 1),
                    is_active=True,
                )
            ]
        )
        out1 = StringIO()
        call_command("reconcile_employee_profiles", stdout=out1)
        self.assertIn("Reconciled 1 employee profile(s).", out1.getvalue())
        emp_count_after_1 = Employee.objects.filter(employee_number="UNLINK-200").count()
        self.assertEqual(emp_count_after_1, 1)

        out2 = StringIO()
        call_command("reconcile_employee_profiles", stdout=out2)
        self.assertIn("Reconciled 0 employee profile(s).", out2.getvalue())
        self.assertEqual(Employee.objects.filter(employee_number="UNLINK-200").count(), 1)

    def test_manager_and_user_autocomplete_limits_20_and_enforces_scope(self):
        # 25 Dhaka managers named "Rahim..." + 10 Chattogram managers named "Rahim..."
        dhaka_rahs = [
            Employee(
                employee_number=f"RAH-D-{i:02d}",
                first_name=f"RahimD{i:02d}",
                last_name="Khan",
                branch=self.branch_dhaka,
                department=self.dept,
                designation=self.desig,
                status=EmployeeStatus.ACTIVE,
                joined_date=date(2025, 1, 1),
            )
            for i in range(25)
        ]
        ctg_rahs = [
            Employee(
                employee_number=f"RAH-C-{i:02d}",
                first_name=f"RahimC{i:02d}",
                last_name="Ahmed",
                branch=self.branch_ctg,
                department=self.dept,
                designation=self.desig,
                status=EmployeeStatus.ACTIVE,
                joined_date=date(2025, 1, 1),
            )
            for i in range(10)
        ]
        Employee.objects.bulk_create(dhaka_rahs + ctg_rahs)

        # 25 unlinked users
        User.objects.bulk_create(
            [User(email=f"cand{i:02d}@example.com", phone=f"+8801500{i:06d}") for i in range(25)]
        )

        su_client = self._login_and_warmup(self.superuser)
        with CaptureQueriesContext(connection) as ctx_mgr:
            resp_su = su_client.get(
                reverse("employees:api_manager_autocomplete"),
                {"q": "rah"},
                HTTP_HX_REQUEST="true",
            )
        self.assertEqual(resp_su.status_code, 200)
        html_su = resp_su.content.decode("utf-8")
        self.assertEqual(html_su.count("data-autocomplete-item"), 20)
        emp_queries = [q for q in ctx_mgr if 'FROM "employees_employee"' in q["sql"]]
        self.assertEqual(len(emp_queries), 1)

        # Branch-scoped HR user only sees Dhaka employees in autocomplete
        hr_client = self._login_and_warmup(self.hr_user)
        resp_hr = hr_client.get(
            reverse("employees:api_manager_autocomplete"),
            {"q": "rah"},
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(resp_hr.status_code, 200)
        html_hr = resp_hr.content.decode("utf-8")
        self.assertEqual(html_hr.count("data-autocomplete-item"), 20)
        self.assertIn("RAH-D-", html_hr)
        self.assertNotIn("RAH-C-", html_hr)

        # Out-of-scope manager rejected on form validation
        ctg_target = Employee.objects.get(employee_number="RAH-C-00")
        form_hr = EmployeeMasterForm(
            data={
                "employee_number": self.hr_emp.employee_number,
                "first_name": "HR",
                "last_name": "Dhaka",
                "branch": str(self.branch_dhaka.pk),
                "department": str(self.dept.pk),
                "designation": str(self.desig.pk),
                "reporting_manager": str(ctg_target.pk),
                "employment_type": "full_time",
            },
            instance=self.hr_emp,
            user=self.hr_user,
        )
        self.assertFalse(form_hr.is_valid())
        self.assertIn("reporting_manager", form_hr.errors)

        wiz_form_hr = WizardStep2Form(
            data={
                "branch": str(self.branch_dhaka.pk),
                "department": str(self.dept.pk),
                "designation": str(self.desig.pk),
                "reporting_manager": str(ctg_target.pk),
                "employment_type": "full_time",
                "joined_date": "2025-01-01",
            },
            instance=self.hr_emp,
            user=self.hr_user,
        )
        self.assertFalse(wiz_form_hr.is_valid())
        self.assertIn("reporting_manager", wiz_form_hr.errors)

        # User autocomplete caps at 20 and enforces employees.manage_access
        resp_usr_su = su_client.get(
            reverse("employees:api_user_autocomplete"),
            {"q": "cand"},
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(resp_usr_su.status_code, 200)
        self.assertEqual(resp_usr_su.content.decode("utf-8").count("data-autocomplete-item"), 20)

        resp_usr_hr = hr_client.get(
            reverse("employees:api_user_autocomplete"),
            {"q": "cand"},
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(resp_usr_hr.status_code, 403)

        # Edit and wizard step 2 pages do not dump full dropdown options
        edit_resp = su_client.get(reverse("employees:master_edit", args=[self.hr_emp.pk]))
        self.assertEqual(edit_resp.status_code, 200)
        edit_html = edit_resp.content.decode("utf-8")
        self.assertNotIn("RahimC00", edit_html)
        self.assertNotIn("cand00@example.com", edit_html)
        self.assertIn(reverse("employees:api_manager_autocomplete"), edit_html)
        self.assertIn(reverse("employees:api_user_autocomplete"), edit_html)

        wiz_resp = su_client.get(
            reverse("employees:employee_wizard_step", kwargs={"uuid": self.hr_emp.uuid, "step": 2})
        )
        self.assertEqual(wiz_resp.status_code, 200)
        wiz_html = wiz_resp.content.decode("utf-8")
        self.assertNotIn("RahimC00", wiz_html)
        self.assertIn(reverse("employees:api_manager_autocomplete"), wiz_html)

        # Quick card drawer respects branch scope
        self.assertEqual(
            hr_client.get(reverse("employees:employee_quick_card", args=[ctg_target.pk])).status_code,
            404,
        )
        self.assertEqual(
            hr_client.get(reverse("employees:employee_quick_card", args=[self.hr_emp.pk])).status_code,
            200,
        )
