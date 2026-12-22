from datetime import date
from io import StringIO

from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import CustomUser
from apps.accounts.rbac_models import Role, UserRoleAssignment
from apps.accounts.services import RoleAssignmentService
from apps.branches.models import Branch
from apps.employees.forms import EmployeeMasterForm, WizardStep4Form
from apps.employees.models import Employee, EmployeeProfile
from apps.projects.forms import ProjectForm, ProjectTaskForm
from apps.projects.models import Project, ProjectTask, ProjectType


class ProjectManagerAssignmentEndToEndTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch_a = Branch.objects.create(name="Branch A", latitude=23.8103, longitude=90.4125)
        cls.branch_b = Branch.objects.create(name="Branch B", latitude=23.8203, longitude=90.4225)
        cls.project_type = ProjectType.objects.create(name="General Construction")

        cls.admin = CustomUser.objects.create_superuser(
            email="admin_pm_test@example.com",
            password="Password123!",
        )
        cls.pm_role, _ = Role.objects.get_or_create(
            code="project_manager",
            defaults={"name": "Project Manager", "is_active": True},
        )
        cls.staff_role, _ = Role.objects.get_or_create(
            code="staff",
            defaults={"name": "Staff", "is_active": True},
        )

    def _make_employee_with_user(self, suffix, branch=None, is_pm=False, is_active=True):
        user = CustomUser.objects.create_user(
            email=f"emp_{suffix}@example.com",
            password="Password123!",
            role="staff",
        )
        emp = Employee.objects.create(
            employee_number=f"EMP-PM-{suffix}",
            first_name="Test",
            last_name=f"User{suffix}",
            phone=f"+880170000{suffix}",
            branch=branch or self.branch_a,
            joined_date=date(2026, 1, 1),
            user=user,
            status="active",
        )
        profile = EmployeeProfile.objects.create(
            user=user,
            master_employee=emp,
            employee_id=emp.employee_number,
            full_name=emp.get_full_name(),
            phone=emp.phone,
            joined_date=emp.joined_date,
            branch=emp.branch,
            is_project_manager=is_pm,
            is_active=is_active,
        )
        return user, emp, profile

    def test_wizard_step4_pm_toggle_and_role_sync(self):
        emp = Employee.objects.create(
            employee_number="EMP-WIZ-1",
            first_name="Wiz",
            last_name="Manager",
            phone="+8801711000001",
            branch=self.branch_a,
            joined_date=date(2026, 1, 1),
            status="active",
        )
        form = WizardStep4Form(
            data={
                "login_method": "email",
                "login_email": "wiz_pm@example.com",
                "password1": "Secret123!",
                "password2": "Secret123!",
                "roles": [str(self.staff_role.pk)],
                "data_scope": "branch",
                "is_project_manager": True,
            },
            employee=emp,
            actor=self.admin,
        )
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        emp.refresh_from_db()
        profile = emp.legacy_profile
        self.assertTrue(profile.is_project_manager)

        # PM appears in ProjectForm project_managers queryset
        p_form = ProjectForm(user=self.admin)
        self.assertIn(profile, p_form.fields["project_managers"].queryset)

        # Unchecking toggle when role is staff syncs is_project_manager back to False
        form_edit = WizardStep4Form(
            data={
                "login_method": "email",
                "login_email": "wiz_pm@example.com",
                "roles": [str(self.staff_role.pk)],
                "data_scope": "branch",
                "is_project_manager": False,
            },
            employee=emp,
            actor=self.admin,
        )
        self.assertTrue(form_edit.is_valid(), form_edit.errors)
        form_edit.save()
        profile.refresh_from_db()
        self.assertFalse(profile.is_project_manager)

        # Selecting project_manager role auto-sets is_project_manager=True even if toggle is False
        form_role = WizardStep4Form(
            data={
                "login_method": "email",
                "login_email": "wiz_pm@example.com",
                "roles": [str(self.pm_role.pk)],
                "data_scope": "branch",
                "is_project_manager": False,
            },
            employee=emp,
            actor=self.admin,
        )
        self.assertTrue(form_role.is_valid(), form_role.errors)
        form_role.save()
        profile.refresh_from_db()
        self.assertTrue(profile.is_project_manager)

    def test_employee_master_form_pm_toggle_saves(self):
        user, emp, profile = self._make_employee_with_user("101", is_pm=False)
        form = EmployeeMasterForm(
            data={
                "employee_number": emp.employee_number,
                "first_name": emp.first_name,
                "last_name": emp.last_name,
                "phone": emp.phone,
                "branch": self.branch_a.pk,
                "joined_date": "2026-01-01",
                "user": user.pk,
                "data_scope": "branch",
                "is_project_manager": True,
            },
            instance=emp,
        )
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        profile.refresh_from_db()
        self.assertTrue(profile.is_project_manager)

    def test_sync_project_manager_flag_command(self):
        u_role, _, p_role = self._make_employee_with_user("201", is_pm=False)
        UserRoleAssignment.objects.create(user=u_role, role=self.pm_role, assigned_by=self.admin)

        _, _, p_proj = self._make_employee_with_user("202", is_pm=False)
        proj = Project.objects.create(
            name="Legacy PM Project",
            project_type=self.project_type,
            client_name="Client",
            location="Dhaka",
            branch=self.branch_a,
            start_date=date(2026, 1, 1),
            completion_date=date(2026, 12, 31),
        )
        proj.project_managers.add(p_proj)

        _, _, p_plain = self._make_employee_with_user("203", is_pm=False)

        out = StringIO()
        call_command("sync_project_manager_flag", stdout=out)

        p_role.refresh_from_db()
        p_proj.refresh_from_db()
        p_plain.refresh_from_db()
        self.assertTrue(p_role.is_project_manager)
        self.assertTrue(p_proj.is_project_manager)
        self.assertFalse(p_plain.is_project_manager)

    def test_project_form_preserves_existing_inactive_or_unflagged_members(self):
        _, _, old_pm = self._make_employee_with_user("301", branch=self.branch_b, is_pm=False, is_active=False)
        _, _, old_se = self._make_employee_with_user("302", branch=self.branch_b, is_active=False)
        _, _, old_mem = self._make_employee_with_user("303", branch=self.branch_b, is_active=False)
        _, _, active_pm = self._make_employee_with_user("304", branch=self.branch_a, is_pm=True, is_active=True)

        proj = Project.objects.create(
            name="Existing Team Project",
            project_type=self.project_type,
            client_name="Client",
            location="Dhaka",
            branch=self.branch_a,
            start_date=date(2026, 1, 1),
            completion_date=date(2026, 12, 31),
        )
        proj.project_managers.add(old_pm)
        proj.site_engineers.add(old_se)
        proj.project_members.add(old_mem)

        form = ProjectForm(instance=proj, user=self.admin)
        self.assertIn(old_pm, form.fields["project_managers"].queryset)
        self.assertIn(active_pm, form.fields["project_managers"].queryset)
        self.assertIn(old_se, form.fields["site_engineers"].queryset)
        self.assertIn(old_mem, form.fields["project_members"].queryset)

        self.assertIn("(inactive)", form.fields["project_managers"].label_from_instance(old_pm))
        self.assertNotIn("(inactive)", form.fields["project_managers"].label_from_instance(active_pm))
        self.assertIn("(inactive)", form.fields["site_engineers"].label_from_instance(old_se))
        self.assertIn("(inactive)", form.fields["project_members"].label_from_instance(old_mem))

    def test_project_task_form_includes_current_rp_and_auto_adds_non_member(self):
        _, _, team_pm = self._make_employee_with_user("401", is_pm=True)
        _, _, outsider = self._make_employee_with_user("402", is_pm=False)

        # Case 1: Editing a task whose responsible_person is not on the project team
        proj_with_team = Project.objects.create(
            name="Team Project",
            project_type=self.project_type,
            client_name="Client",
            location="Dhaka",
            branch=self.branch_a,
            start_date=date(2026, 1, 1),
            completion_date=date(2026, 12, 31),
        )
        proj_with_team.project_managers.add(team_pm)
        task = ProjectTask.objects.create(
            project=proj_with_team,
            order=1,
            activity="Initial Task",
            responsible_person=outsider,
            status="Not Started",
        )
        edit_form = ProjectTaskForm(instance=task, user=self.admin, project=proj_with_team)
        self.assertIn(outsider, edit_form.fields["responsible_person"].queryset)

        # Case 2: Assigning a task to a non-member auto-adds them to project_members
        proj_empty = Project.objects.create(
            name="Empty Team Project",
            project_type=self.project_type,
            client_name="Client",
            location="Dhaka",
            branch=self.branch_a,
            start_date=date(2026, 1, 1),
            completion_date=date(2026, 12, 31),
        )
        create_form = ProjectTaskForm(
            data={
                "order": 1,
                "activity": "Site Survey",
                "responsible_person": outsider.pk,
                "status": "Not Started",
            },
            user=self.admin,
            project=proj_empty,
        )
        self.assertTrue(create_form.is_valid(), create_form.errors)
        new_task = create_form.save(commit=False)
        new_task.project = proj_empty
        new_task.save()
        # Simulate ProjectTaskForm.save(commit=True) when project is set on instance
        create_form2 = ProjectTaskForm(
            data={
                "order": 2,
                "activity": "Install Ducts",
                "responsible_person": outsider.pk,
                "status": "Not Started",
            },
            instance=ProjectTask(project=proj_empty),
            user=self.admin,
            project=proj_empty,
        )
        self.assertTrue(create_form2.is_valid(), create_form2.errors)
        create_form2.save()
        self.assertTrue(proj_empty.project_members.filter(pk=outsider.pk).exists())

    def test_no_login_warning_shown_on_employee_detail(self):
        emp = Employee.objects.create(
            employee_number="EMP-NOLOGIN-1",
            first_name="No",
            last_name="Login",
            phone="+8801799000001",
            branch=self.branch_a,
            joined_date=date(2026, 1, 1),
            status="active",
        )
        self.client.force_login(self.admin)
        resp = self.client.get(reverse("employees:employee_detail", kwargs={"pk": emp.pk}))
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "No Login Account Linked")
        self.assertContains(resp, "Create login")
        self.assertContains(
            resp,
            reverse("employees:employee_wizard_step", kwargs={"uuid": emp.uuid, "step": 4}),
        )

        # Once user is linked, warning and Create login button disappear
        _, emp_with_user, _ = self._make_employee_with_user("402")
        resp_linked = self.client.get(reverse("employees:employee_detail", kwargs={"pk": emp_with_user.pk}))
        self.assertEqual(resp_linked.status_code, 200)
        self.assertNotContains(resp_linked, "No Login Account Linked")
        self.assertNotContains(resp_linked, "Create login")

    def test_rbac_registry_sync_ensures_project_manager_role_active(self):
        from apps.accounts.rbac_registry import RBACRegistryService

        Role.objects.filter(code="project_manager").delete()
        self.assertFalse(Role.objects.filter(code="project_manager").exists())
        RBACRegistryService.sync_database()
        pm_role = Role.objects.filter(code="project_manager").first()
        self.assertIsNotNone(pm_role)
        self.assertTrue(pm_role.is_active)

    def test_pm_toggle_off_removes_flag_but_keeps_existing_projects(self):
        user, emp, profile = self._make_employee_with_user("401", is_pm=True)
        proj = Project.objects.create(
            name="Assigned PM Project",
            project_type=self.project_type,
            client_name="Client",
            location="Dhaka",
            branch=self.branch_a,
            start_date=date(2026, 1, 1),
            completion_date=date(2026, 12, 31),
        )
        proj.project_managers.add(profile)

        # Toggle off via EmployeeMasterForm
        form = EmployeeMasterForm(
            data={
                "employee_number": emp.employee_number,
                "first_name": emp.first_name,
                "last_name": emp.last_name,
                "phone": emp.phone,
                "branch": self.branch_a.pk,
                "joined_date": "2026-01-01",
                "user": user.pk,
                "data_scope": "branch",
                "is_project_manager": False,
            },
            instance=emp,
        )
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        profile.refresh_from_db()
        self.assertFalse(profile.is_project_manager)

        # Existing project remains assigned, and profile stays in instance's ProjectForm queryset
        self.assertTrue(proj.project_managers.filter(pk=profile.pk).exists())
        p_form = ProjectForm(instance=proj, user=self.admin)
        self.assertIn(profile, p_form.fields["project_managers"].queryset)
        # But for a brand new project, unflagged profile is excluded
        new_p_form = ProjectForm(user=self.admin)
        self.assertNotIn(profile, new_p_form.fields["project_managers"].queryset)

    def test_role_assigned_later_updates_pm_flag_and_project_dropdown(self):
        user, emp, profile = self._make_employee_with_user("501", is_pm=False)
        RoleAssignmentService.sync_user_roles(
            user=user,
            target_roles=[self.staff_role],
            actor=self.admin,
        )
        self.assertNotIn(profile, ProjectForm(user=self.admin).fields["project_managers"].queryset)

        # Assign project_manager role later -> profile appears in ProjectForm dropdown
        RoleAssignmentService.sync_user_roles(
            user=user,
            target_roles=[self.staff_role, self.pm_role],
            actor=self.admin,
        )
        profile.refresh_from_db()
        self.assertTrue(profile.is_project_manager)
        self.assertIn(profile, ProjectForm(user=self.admin).fields["project_managers"].queryset)

        # Revoke project_manager role -> profile is no longer flagged and leaves dropdown
        RoleAssignmentService.sync_user_roles(
            user=user,
            target_roles=[self.staff_role],
            actor=self.admin,
        )
        profile.refresh_from_db()
        self.assertFalse(profile.is_project_manager)
        self.assertNotIn(profile, ProjectForm(user=self.admin).fields["project_managers"].queryset)

        # Removing project_manager role via WizardStep4Form with checkbox ON keeps is_project_manager=True
        RoleAssignmentService.sync_user_roles(
            user=user,
            target_roles=[self.pm_role],
            actor=self.admin,
        )
        form_keep_checkbox = WizardStep4Form(
            data={
                "login_method": "email",
                "login_email": user.email,
                "roles": [str(self.staff_role.pk)],
                "data_scope": "branch",
                "is_project_manager": True,
            },
            employee=emp,
            actor=self.admin,
        )
        self.assertTrue(form_keep_checkbox.is_valid(), form_keep_checkbox.errors)
        form_keep_checkbox.save()
        profile.refresh_from_db()
        self.assertTrue(profile.is_project_manager)

    def test_no_login_employee_in_project_managers_dropdown(self):
        emp = Employee.objects.create(
            employee_number="EMP-NOLOGIN-PM-1",
            first_name="NoLogin",
            last_name="Manager",
            phone="+8801799000099",
            branch=self.branch_a,
            joined_date=date(2026, 1, 1),
            status="active",
        )
        self.assertFalse(EmployeeProfile.objects.filter(master_employee=emp).exists())

        # sync_project_manager_flag creates legacy EmployeeProfile for no-login employee
        out = StringIO()
        call_command("sync_project_manager_flag", stdout=out)
        profile = EmployeeProfile.objects.filter(master_employee=emp).first()
        self.assertIsNotNone(profile)
        self.assertIsNone(profile.user)
        self.assertTrue(profile.is_active)
        self.assertFalse(profile.is_project_manager)

        # Toggling is_project_manager=True on no-login employee includes them in ProjectForm dropdown
        form = EmployeeMasterForm(
            data={
                "employee_number": emp.employee_number,
                "first_name": emp.first_name,
                "last_name": emp.last_name,
                "phone": emp.phone,
                "branch": self.branch_a.pk,
                "joined_date": "2026-01-01",
                "data_scope": "branch",
                "is_project_manager": True,
            },
            instance=emp,
        )
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        profile.refresh_from_db()
        self.assertTrue(profile.is_project_manager)
        self.assertIn(profile, ProjectForm(user=self.admin).fields["project_managers"].queryset)
