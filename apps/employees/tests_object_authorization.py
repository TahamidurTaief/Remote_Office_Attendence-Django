import time
from datetime import date

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.accounts.engine import PermissionEngine
from apps.accounts.rbac_models import (
    Action,
    DataScope,
    Module,
    Permission,
    Role,
    RolePermission,
    UserPermissionOverride,
    UserRoleAssignment,
)
from apps.branches.models import Branch
from apps.employees.models import (
    Department,
    Designation,
    Employee,
    EmployeeProfile,
    EmployeeStatus,
    LifecycleTransitionRequest,
)
from apps.employees.scoping import get_scoped_employee_queryset
from apps.employees.wizard_service import DRAFT_SESSION_KEY

User = get_user_model()


class EmployeeObjectAuthorizationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch_a = Branch.objects.create(
            name="Auth Branch A", latitude=23.81, longitude=90.41, radius_meters=200
        )
        cls.branch_b = Branch.objects.create(
            name="Auth Branch B", latitude=23.82, longitude=90.42, radius_meters=200
        )
        cls.dept = Department.objects.create(name="Auth Dept", is_global=True)
        cls.desig = Designation.objects.create(name="Auth Officer")

        cls.mod_emp, _ = Module.objects.get_or_create(
            code="employees", defaults={"name": "Employees"}
        )
        cls.act_view, _ = Action.objects.get_or_create(
            code="view", defaults={"name": "View"}
        )
        cls.act_add, _ = Action.objects.get_or_create(
            code="add", defaults={"name": "Add"}
        )
        cls.act_edit, _ = Action.objects.get_or_create(
            code="edit", defaults={"name": "Edit"}
        )
        cls.act_approve, _ = Action.objects.get_or_create(
            code="approve", defaults={"name": "Approve"}
        )

        cls.perm_view, _ = Permission.objects.get_or_create(
            codename="employees.view",
            defaults={"module": cls.mod_emp, "action": cls.act_view, "name": "View Employees"},
        )
        cls.perm_add, _ = Permission.objects.get_or_create(
            codename="employees.add",
            defaults={"module": cls.mod_emp, "action": cls.act_add, "name": "Add Employees"},
        )
        cls.perm_edit, _ = Permission.objects.get_or_create(
            codename="employees.edit",
            defaults={"module": cls.mod_emp, "action": cls.act_edit, "name": "Edit Employees"},
        )
        cls.perm_approve, _ = Permission.objects.get_or_create(
            codename="employees.approve",
            defaults={"module": cls.mod_emp, "action": cls.act_approve, "name": "Approve Employees"},
        )

        # Users
        cls.superuser = User.objects.create_superuser(
            email="super_auth@example.com", password="Password123!"
        )
        cls.user_a = User.objects.create_user(
            email="editor_a@example.com", password="Password123!", role="admin"
        )
        cls.user_b = User.objects.create_user(
            email="target_b@example.com", password="Password123!", role="staff"
        )

        # Tests open profile and user ids of others as if they were employee ids. PostgreSQL counts each table on its own, so
        # one of them could be the editor's own employee id, which may be opened. This number is out of reach.
        cls.emp_a = Employee.objects.create(
            pk=900_001,
            user=cls.user_a,
            employee_number="AUTH-A-001",
            first_name="Alice",
            last_name="BranchA",
            personal_email="alice_a@example.com",
            phone="01710000101",
            branch=cls.branch_a,
            department=cls.dept,
            designation=cls.desig,
            joined_date=date(2025, 1, 1),
            status=EmployeeStatus.ACTIVE,
        )
        cls.prof_a = EmployeeProfile.objects.create(
            user=cls.user_a,
            master_employee=cls.emp_a,
            employee_id="AUTH-A-001",
            full_name="Alice BranchA",
            phone="01710000101",
            branch=cls.branch_a,
            is_active=True,
            joined_date=date(2025, 1, 1),
        )

        cls.emp_b = Employee.objects.create(
            user=cls.user_b,
            employee_number="AUTH-B-001",
            first_name="Bob",
            last_name="BranchB",
            personal_email="bob_b@example.com",
            phone="01710000202",
            branch=cls.branch_b,
            department=cls.dept,
            designation=cls.desig,
            joined_date=date(2025, 1, 1),
            status=EmployeeStatus.ACTIVE,
        )
        cls.prof_b = EmployeeProfile.objects.create(
            user=cls.user_b,
            master_employee=cls.emp_b,
            employee_id="AUTH-B-001",
            full_name="Bob BranchB",
            phone="01710000202",
            branch=cls.branch_b,
            is_active=True,
            joined_date=date(2025, 1, 1),
        )

    def _assign_role(self, user, code, perms_with_scope):
        role = Role.objects.create(name=f"Role {code}", code=code, is_active=True)
        for perm, scope in perms_with_scope:
            RolePermission.objects.create(role=role, permission=perm, data_scope=scope)
        UserRoleAssignment.objects.create(user=user, role=role)
        PermissionEngine.invalidate_user_cache(user.id)
        return role

    def test_1_branch_a_editor_blocked_from_branch_b_and_pk_fallback_without_writes(self):
        self._assign_role(
            self.user_a,
            "branch_a_editor",
            [
                (self.perm_view, DataScope.BRANCH),
                (self.perm_edit, DataScope.BRANCH),
            ],
        )
        unlinked_user_b = User.objects.create_user(
            email="unlinked_b@example.com", password="Password123!", role="staff"
        )
        unlinked_prof_b = EmployeeProfile.objects.create(
            user=unlinked_user_b,
            master_employee=None,
            employee_id="AUTH-B-UNLINKED",
            full_name="Unlinked B",
            phone="01710000999",
            branch=self.branch_b,
            is_active=True,
            joined_date=date(2025, 1, 1),
        )

        unlinked_prof_b.refresh_from_db()
        before_master_id = unlinked_prof_b.master_employee_id

        client = Client()
        client.force_login(self.user_a)

        # Direct PK, legacy profile PK, user PK, and unlinked profile PK must all return 404 without writes
        for target_pk in (self.emp_b.pk, self.prof_b.pk, self.user_b.pk, unlinked_prof_b.pk):
            with CaptureQueriesContext(connection) as ctx:
                resp = client.get(reverse("employees:master_detail", kwargs={"pk": target_pk}))
            self.assertEqual(resp.status_code, 404)
            self.assertLessEqual(len(ctx.captured_queries), 25)
            write_sqls = [
                q["sql"]
                for q in ctx.captured_queries
                if q["sql"].lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))
                and "django_session" not in q["sql"]
                and "user_session" not in q["sql"]
            ]
            self.assertEqual(write_sqls, [])

        unlinked_prof_b.refresh_from_db()
        self.assertEqual(unlinked_prof_b.master_employee_id, before_master_id)

        # Edit GET & POST, suspend POST must return 404; API subordinates GET returns 403 without mutating emp_b
        resp_edit_get = client.get(reverse("employees:master_edit", kwargs={"pk": self.emp_b.pk}))
        self.assertEqual(resp_edit_get.status_code, 404)

        resp_edit_post = client.post(
            reverse("employees:master_edit", kwargs={"pk": self.emp_b.pk}),
            {"first_name": "Hacked", "last_name": "BranchB", "employee_number": self.emp_b.employee_number},
        )
        self.assertEqual(resp_edit_post.status_code, 404)

        resp_suspend = client.post(
            reverse("employees:employee_suspend_toggle", kwargs={"pk": self.emp_b.pk}),
            {"reason": "Unauthorized suspend"},
        )
        self.assertEqual(resp_suspend.status_code, 404)

        resp_api = client.get(reverse("employees:api_subordinates", kwargs={"pk": self.emp_b.pk}))
        self.assertEqual(resp_api.status_code, 403)

        self.emp_b.refresh_from_db()
        self.assertEqual(self.emp_b.first_name, "Bob")
        self.assertFalse(self.emp_b.is_suspended)

    def test_2_wizard_requires_add_edit_approve_and_prevents_uuid_escape(self):
        creator = User.objects.create_user(
            email="creator_a@example.com", password="Password123!", role="admin"
        )
        Employee.objects.create(
            user=creator,
            employee_number="AUTH-A-CREATOR",
            first_name="Creator",
            last_name="A",
            phone="01710000105",
            branch=self.branch_a,
            department=self.dept,
            designation=self.desig,
            status=EmployeeStatus.ACTIVE,
        )
        self._assign_role(creator, "branch_a_creator_only", [(self.perm_add, DataScope.BRANCH)])

        client = Client()
        client.force_login(creator)

        # Creation Step 1 allowed with employees.add
        resp_s1 = client.post(
            reverse("employees:employee_wizard"),
            {
                "employee_number": "AUTH-A-NEW-1",
                "first_name": "New",
                "last_name": "Hire",
                "personal_email": "newhire@example.com",
                "phone": "+8801711000333",
                "target_step": "2",
            },
            HTTP_HX_REQUEST="true",
        )
        self.assertEqual(resp_s1.status_code, 200)
        new_emp = Employee.objects.get(employee_number="AUTH-A-NEW-1")
        self.assertEqual(new_emp.branch, self.branch_a)

        # Existing UUID requires employees.edit -> 403 for add-only user
        resp_edit_denied = client.get(
            reverse("employees:employee_wizard_step", kwargs={"uuid": new_emp.uuid, "step": 2})
        )
        self.assertEqual(resp_edit_denied.status_code, 403)

        # Grant employees.edit (Branch-A): can edit Branch-A UUID, blocked on Branch-B UUID and Step 8 approve
        self._assign_role(creator, "branch_a_editor_2", [(self.perm_edit, DataScope.BRANCH)])
        resp_edit_a = client.get(
            reverse("employees:employee_wizard_step", kwargs={"uuid": new_emp.uuid, "step": 2})
        )
        self.assertEqual(resp_edit_a.status_code, 200)

        resp_edit_b = client.get(
            reverse("employees:employee_wizard_step", kwargs={"uuid": self.emp_b.uuid, "step": 2})
        )
        self.assertEqual(resp_edit_b.status_code, 404)

        resp_approve_denied = client.post(
            reverse("employees:employee_wizard_step", kwargs={"uuid": new_emp.uuid, "step": 8}),
            {"action": "approve"},
        )
        self.assertEqual(resp_approve_denied.status_code, 403)

        # Grant employees.approve (Branch-A): blocked on Branch-B UUID (404), succeeds on Branch-A UUID
        self._assign_role(creator, "branch_a_approver", [(self.perm_approve, DataScope.BRANCH)])
        resp_approve_b = client.post(
            reverse("employees:employee_wizard_step", kwargs={"uuid": self.emp_b.uuid, "step": 8}),
            {"action": "approve"},
        )
        self.assertEqual(resp_approve_b.status_code, 404)

        session = client.session
        session[DRAFT_SESSION_KEY] = {
            f"emp_{new_emp.uuid}": {
                "user_id": creator.id,
                "employee_uuid": str(new_emp.uuid),
                "updated_at": time.time(),
                "step_data": {},
                "step_statuses": {"1": "complete"},
                "step_errors": {},
            }
        }
        session.save()

        resp_approve_a = client.post(
            reverse("employees:employee_wizard_step", kwargs={"uuid": new_emp.uuid, "step": 8}),
            {"action": "approve"},
        )
        self.assertEqual(resp_approve_a.status_code, 302)
        new_emp.refresh_from_db()
        self.assertEqual(new_emp.status, EmployeeStatus.ACTIVE)

    def test_3_lifecycle_actions_and_review_enforce_scope_and_approve_permission(self):
        self._assign_role(
            self.user_a,
            "branch_a_lifecycle",
            [
                (self.perm_view, DataScope.BRANCH),
                (self.perm_edit, DataScope.BRANCH),
                (self.perm_approve, DataScope.BRANCH),
            ],
        )

        req_b = LifecycleTransitionRequest.objects.create(
            employee=self.emp_b,
            from_status=EmployeeStatus.ACTIVE,
            to_status=EmployeeStatus.RESIGNED,
            reason="Branch B exit",
            requested_by=self.superuser,
            effective_date=date(2026, 2, 1),
        )
        req_a = LifecycleTransitionRequest.objects.create(
            employee=self.emp_a,
            from_status=EmployeeStatus.ACTIVE,
            to_status=EmployeeStatus.NOTICE_PERIOD,
            reason="Branch A notice",
            requested_by=self.superuser,
            effective_date=date(2026, 2, 1),
        )

        client = Client()
        client.force_login(self.user_a)
        session = client.session
        session["reauth_verified_at"] = time.time()
        session.save()

        # Lifecycle action on Branch-B employee -> 404
        resp_action_b = client.post(
            reverse("employees:lifecycle_action", kwargs={"pk": self.emp_b.pk}),
            {"to_status": EmployeeStatus.INACTIVE, "reason": "Cross branch", "effective_date": "2026-02-01"},
        )
        self.assertEqual(resp_action_b.status_code, 404)

        # Lifecycle pending list only includes Branch-A request
        resp_list = client.get(reverse("employees:lifecycle_requests"))
        self.assertEqual(resp_list.status_code, 200)
        listed_ids = [r.pk for r in resp_list.context["requests"]]
        self.assertIn(req_a.pk, listed_ids)
        self.assertNotIn(req_b.pk, listed_ids)

        # Lifecycle review on Branch-B request -> 404 without mutation
        resp_review_b = client.post(
            reverse("employees:lifecycle_review", kwargs={"req_pk": req_b.pk}),
            {"action": "approve"},
        )
        self.assertEqual(resp_review_b.status_code, 404)
        req_b.refresh_from_db()
        self.assertEqual(req_b.review_status, LifecycleTransitionRequest.ReviewStatus.PENDING)

    def test_4_explicit_revocation_overrides_role_permission(self):
        self._assign_role(
            self.user_a,
            "branch_a_revoked_edit",
            [
                (self.perm_view, DataScope.BRANCH),
                (self.perm_edit, DataScope.BRANCH),
            ],
        )
        UserPermissionOverride.objects.create(
            user=self.user_a,
            permission=self.perm_edit,
            is_granted=False,
        )
        PermissionEngine.invalidate_user_cache(self.user_a.id)

        self.assertFalse(
            get_scoped_employee_queryset(self.user_a, codename="employees.edit", action="edit").exists()
        )

        client = Client()
        client.force_login(self.user_a)
        self.assertEqual(
            client.get(reverse("employees:master_detail", kwargs={"pk": self.emp_a.pk})).status_code,
            200,
        )
        self.assertEqual(
            client.get(reverse("employees:master_edit", kwargs={"pk": self.emp_a.pk})).status_code,
            403,
        )

    def test_5_superuser_and_in_scope_authorized_workflows_preserved(self):
        self._assign_role(
            self.user_a,
            "branch_a_authorized",
            [
                (self.perm_view, DataScope.BRANCH),
                (self.perm_edit, DataScope.BRANCH),
            ],
        )

        client = Client()
        client.force_login(self.user_a)

        with CaptureQueriesContext(connection) as ctx_a:
            resp_a = client.get(reverse("employees:master_detail", kwargs={"pk": self.emp_a.pk}))
        self.assertEqual(resp_a.status_code, 200)
        self.assertLessEqual(len(ctx_a.captured_queries), 35)

        resp_list = client.get(reverse("employees:master_list"))
        self.assertEqual(resp_list.status_code, 200)
        list_pks = [e.pk for e in resp_list.context["employees"]]
        self.assertIn(self.emp_a.pk, list_pks)
        self.assertNotIn(self.emp_b.pk, list_pks)

        # Superuser retains global access across branches
        su_client = Client()
        su_client.force_login(self.superuser)
        self.assertEqual(
            su_client.get(reverse("employees:master_detail", kwargs={"pk": self.emp_b.pk})).status_code,
            200,
        )
