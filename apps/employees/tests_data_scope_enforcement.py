from datetime import date
import io
import csv

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase
from django.urls import reverse

from apps.accounts.engine import PermissionEngine
from apps.accounts.rbac_models import (
    Action,
    DataScope,
    Module,
    Permission,
    Role,
    RolePermission,
    UserRoleAssignment,
)
from apps.branches.models import Branch
from apps.employees.forms import EmployeeMasterForm
from apps.employees.models import (
    Department,
    Designation,
    Employee,
    EmployeeDocument,
    EmployeeStatus,
    DocumentType,
    Asset,
    AssetType,
    AssetAssignment,
)
from apps.employees.scoping import get_scoped_master_employee_queryset

User = get_user_model()


class EmployeeDataScopeEnforcementTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.dhaka = Branch.objects.create(
            name="Dhaka", latitude=23.81, longitude=90.41, radius_meters=200
        )
        cls.chittagong = Branch.objects.create(
            name="Chittagong", latitude=22.35, longitude=91.78, radius_meters=200
        )
        cls.dept = Department.objects.create(name="HR Ops", is_global=True)
        cls.desig = Designation.objects.create(name="Specialist")

        cls.mod_emp, _ = Module.objects.get_or_create(
            code="employees", defaults={"name": "Employees"}
        )
        cls.mod_pay, _ = Module.objects.get_or_create(
            code="payroll", defaults={"name": "Payroll"}
        )

        def _perm(mod, action_code, codename, name):
            act, _ = Action.objects.get_or_create(
                code=action_code, defaults={"name": action_code.replace("_", " ").title()}
            )
            perm, _ = Permission.objects.get_or_create(
                codename=codename,
                defaults={"module": mod, "action": act, "name": name},
            )
            return perm

        cls.perm_view = _perm(cls.mod_emp, "view", "employees.view", "View Employees")
        cls.perm_add = _perm(cls.mod_emp, "add", "employees.add", "Add Employees")
        cls.perm_edit = _perm(cls.mod_emp, "edit", "employees.edit", "Edit Employees")
        cls.perm_delete = _perm(cls.mod_emp, "delete", "employees.delete", "Delete Employees")
        cls.perm_export = _perm(cls.mod_emp, "export", "employees.export", "Export Employees")
        cls.perm_manage_access = _perm(
            cls.mod_emp, "manage_access", "employees.manage_access", "Manage Employee Access"
        )
        cls.perm_payroll_view = _perm(cls.mod_pay, "view", "payroll.view", "View Payroll")

        cls.superuser = User.objects.create_superuser(
            email="super_scope@example.com", password="Password123!"
        )
        cls.dhaka_hr_user = User.objects.create_user(
            email="dhaka_hr@example.com", password="Password123!", role="admin"
        )
        cls.dhaka_staff_user = User.objects.create_user(
            email="dhaka_staff@example.com", password="Password123!", role="staff"
        )
        cls.ctg_staff_user = User.objects.create_user(
            email="ctg_staff@example.com", password="Password123!", role="staff"
        )
        cls.unlinked_user = User.objects.create_user(
            email="unlinked_login@example.com", password="Password123!", role="staff"
        )
        cls.no_branch_hr_user = User.objects.create_user(
            email="nobrach_hr@example.com", password="Password123!", role="admin"
        )

        cls.dhaka_hr_emp = Employee.objects.create(
            user=cls.dhaka_hr_user,
            employee_number="DHK-HR-001",
            first_name="Dhaka",
            last_name="HR",
            personal_email="dhaka_hr@example.com",
            phone="01711110001",
            branch=cls.dhaka,
            department=cls.dept,
            designation=cls.desig,
            joined_date=date(2025, 1, 1),
            status=EmployeeStatus.ACTIVE,
        )
        cls.dhaka_emp = Employee.objects.create(
            user=cls.dhaka_staff_user,
            employee_number="DHK-001",
            first_name="Dhaka",
            last_name="Worker",
            personal_email="dhaka_worker@example.com",
            phone="01711110002",
            branch=cls.dhaka,
            department=cls.dept,
            designation=cls.desig,
            joined_date=date(2025, 1, 1),
            status=EmployeeStatus.ACTIVE,
        )
        cls.ctg_emp = Employee.objects.create(
            user=cls.ctg_staff_user,
            employee_number="CTG-001",
            first_name="Chittagong",
            last_name="Worker",
            personal_email="ctg_worker@example.com",
            phone="01711110003",
            branch=cls.chittagong,
            department=cls.dept,
            designation=cls.desig,
            joined_date=date(2025, 1, 1),
            status=EmployeeStatus.ACTIVE,
        )

        role_hr = Role.objects.create(name="Dhaka Branch HR", code="dhaka_branch_hr", is_active=True)
        for p in (cls.perm_view, cls.perm_add, cls.perm_edit, cls.perm_delete, cls.perm_export, cls.perm_payroll_view):
            RolePermission.objects.create(role=role_hr, permission=p, data_scope=DataScope.BRANCH)
        UserRoleAssignment.objects.create(user=cls.dhaka_hr_user, role=role_hr)
        UserRoleAssignment.objects.create(user=cls.no_branch_hr_user, role=role_hr)
        PermissionEngine.invalidate_user_cache(cls.dhaka_hr_user)
        PermissionEngine.invalidate_user_cache(cls.no_branch_hr_user)

    def test_out_of_scope_employee_views_return_404(self):
        client = Client()
        client.force_login(self.dhaka_hr_user)

        # Detail, Edit, Archive, Delete, Lifecycle, OrgChartNode -> 404 for Chittagong employee
        self.assertEqual(
            client.get(reverse("employees:master_detail", kwargs={"pk": self.ctg_emp.pk})).status_code,
            404,
        )
        self.assertEqual(
            client.get(reverse("employees:master_edit", kwargs={"pk": self.ctg_emp.pk})).status_code,
            404,
        )
        self.assertEqual(
            client.post(reverse("employees:master_archive", kwargs={"pk": self.ctg_emp.pk})).status_code,
            404,
        )
        self.assertEqual(
            client.get(reverse("employees:master_delete", kwargs={"pk": self.ctg_emp.pk})).status_code,
            404,
        )
        self.assertEqual(
            client.get(reverse("employees:lifecycle_action", kwargs={"pk": self.ctg_emp.pk})).status_code,
            404,
        )
        self.assertEqual(
            client.get(reverse("employees:org_chart_node", kwargs={"pk": self.ctg_emp.pk})).status_code,
            404,
        )

        # Document & Asset views for Chittagong employee -> 404
        doc_ctg = EmployeeDocument.objects.create(
            employee_master=self.ctg_emp,
            document_type=DocumentType.NID,
            title="CTG NID",
        )
        self.assertEqual(
            client.post(reverse("employees:document_archive", kwargs={"pk": doc_ctg.pk})).status_code,
            404,
        )
        asset = Asset.objects.create(asset_tag="LAP-CTG-1", asset_type=AssetType.LAPTOP, name="ThinkPad")
        assignment = AssetAssignment.objects.create(
            asset=asset, employee=self.ctg_emp, assigned_date=date(2025, 1, 1)
        )
        self.assertEqual(
            client.get(reverse("employees:asset_return", kwargs={"pk": assignment.pk})).status_code,
            404,
        )

    def test_dhaka_hr_edits_dhaka_emp_forged_user_and_data_scope_ignored(self):
        client = Client()
        client.force_login(self.dhaka_hr_user)

        before_scope = self.dhaka_emp.data_scope
        resp = client.post(
            reverse("employees:master_edit", kwargs={"pk": self.dhaka_emp.pk}),
            {
                "employee_number": self.dhaka_emp.employee_number,
                "first_name": "DhakaUpdated",
                "last_name": "Worker",
                "branch": self.dhaka.pk,
                "department": self.dept.pk,
                "designation": self.desig.pk,
                "phone": self.dhaka_emp.phone,
                "personal_email": self.dhaka_emp.personal_email,
                "user": self.unlinked_user.pk,
                "data_scope": DataScope.GLOBAL,
            },
        )
        self.assertEqual(resp.status_code, 302)
        self.dhaka_emp.refresh_from_db()
        self.assertEqual(self.dhaka_emp.first_name, "DhakaUpdated")
        self.assertEqual(self.dhaka_emp.user_id, self.dhaka_staff_user.pk)
        self.assertEqual(self.dhaka_emp.data_scope, before_scope)
        self.assertNotEqual(self.dhaka_emp.data_scope, DataScope.GLOBAL)

    def test_manage_access_and_superuser_dropdown_filters_linked_users(self):
        form_hr = EmployeeMasterForm(instance=self.dhaka_emp, user=self.dhaka_hr_user)
        self.assertNotIn("user", form_hr.fields)
        self.assertNotIn("data_scope", form_hr.fields)

        form_su = EmployeeMasterForm(instance=self.dhaka_emp, user=self.superuser)
        self.assertIn("user", form_su.fields)
        self.assertIn("data_scope", form_su.fields)
        user_pks = set(form_su.fields["user"].queryset.values_list("pk", flat=True))
        self.assertIn(self.unlinked_user.pk, user_pks)
        self.assertIn(self.dhaka_staff_user.pk, user_pks)  # current instance's own user
        self.assertNotIn(self.ctg_staff_user.pk, user_pks)  # linked to another employee

        # Grant employees.manage_access to a role
        role_access = Role.objects.create(name="Access Mgr", code="access_mgr", is_active=True)
        RolePermission.objects.create(
            role=role_access, permission=self.perm_manage_access, data_scope=DataScope.BRANCH
        )
        access_user = User.objects.create_user(
            email="access_mgr@example.com", password="Password123!", role="admin"
        )
        UserRoleAssignment.objects.create(user=access_user, role=role_access)
        PermissionEngine.invalidate_user_cache(access_user)

        form_mgr = EmployeeMasterForm(user=access_user)
        self.assertIn("user", form_mgr.fields)
        self.assertIn("data_scope", form_mgr.fields)
        mgr_user_pks = set(form_mgr.fields["user"].queryset.values_list("pk", flat=True))
        self.assertIn(self.unlinked_user.pk, mgr_user_pks)
        self.assertNotIn(self.dhaka_staff_user.pk, mgr_user_pks)

    def test_csv_export_and_import_scoping(self):
        client = Client()
        client.force_login(self.dhaka_hr_user)

        export_resp = client.get(reverse("employees:employee_export_csv"))
        self.assertEqual(export_resp.status_code, 200)
        rows = list(csv.reader(io.StringIO(export_resp.content.decode("utf-8"))))
        emp_numbers = [r[4] for r in rows[1:]]
        self.assertIn("DHK-001", emp_numbers)
        self.assertNotIn("CTG-001", emp_numbers)

        csv_body = (
            "First Name,Last Name,Email,Phone,Employee Number,Branch,Department,Designation,Status,Joined Date\n"
            "InScope,Person,,01799990001,DHK-NEW-1,Dhaka,HR Ops,Specialist,active,2026-01-10\n"
            "OutScope,Person,,01799990002,CTG-NEW-1,Chittagong,HR Ops,Specialist,active,2026-01-10\n"
        )
        import_resp = client.post(
            reverse("employees:employee_import_csv"),
            {"file": SimpleUploadedFile("emp.csv", csv_body.encode("utf-8"), content_type="text/csv")},
        )
        self.assertEqual(import_resp.status_code, 302)
        self.assertTrue(Employee.objects.filter(employee_number="DHK-NEW-1").exists())
        self.assertFalse(Employee.objects.filter(employee_number="CTG-NEW-1").exists())

        import_result = client.session.get("employee_import_result")
        self.assertIsNotNone(import_result)
        skipped_reasons = [r["reason"] for r in import_result["rows"] if r["outcome"] == "skipped"]
        self.assertIn("outside your scope", skipped_reasons)
        print(
            f"\n[DATA SCOPE EXAMPLE] Exported={emp_numbers} | "
            f"Import created={import_result['created']}, skipped={import_result['skipped']}, reasons={skipped_reasons}"
        )

    def test_fail_closed_branch_scope_without_branch_shows_empty_state(self):
        client = Client()
        client.force_login(self.no_branch_hr_user)

        resp = client.get(reverse("employees:master_list"))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(list(resp.context["employees"]), [])
        self.assertContains(resp, "No Branch Assigned")

    def test_shared_master_scoping_helper_for_payroll_and_superuser(self):
        dhaka_pks = set(
            get_scoped_master_employee_queryset(
                self.dhaka_hr_user, permission_code="payroll.view", action_type="view"
            ).values_list("pk", flat=True)
        )
        self.assertIn(self.dhaka_emp.pk, dhaka_pks)
        self.assertNotIn(self.ctg_emp.pk, dhaka_pks)

        su_pks = set(
            get_scoped_master_employee_queryset(
                self.superuser, permission_code="payroll.view", action_type="view"
            ).values_list("pk", flat=True)
        )
        self.assertIn(self.dhaka_emp.pk, su_pks)
        self.assertIn(self.ctg_emp.pk, su_pks)
