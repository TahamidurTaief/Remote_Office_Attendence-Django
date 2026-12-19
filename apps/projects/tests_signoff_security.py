from datetime import date, timedelta
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.core.signing import TimestampSigner
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import CustomUser
from apps.accounts.permissions import PermissionEngine
from apps.accounts.rbac_models import Role, RolePermission, UserRoleAssignment
from apps.accounts.rbac_registry import RBACRegistryService
from apps.audit.models import AuditEvent
from apps.branches.models import Branch
from apps.employees.models import EmployeeProfile
from apps.projects.models import Project, ProjectSignOff, ProjectType


class SignOffAndRoleSecurityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch = Branch.objects.create(name="HQ", latitude=23.8103, longitude=90.4125)
        cls.ptype = ProjectType.objects.create(name="General Construction")
        cls.admin = CustomUser.objects.create_superuser(
            email="signoff_admin@example.com",
            password="Password123!",
        )

        cls.pm_user = CustomUser.objects.create_user(
            email="signoff_pm@example.com",
            password="Password123!",
            role="staff",
        )
        cls.pm_profile = EmployeeProfile.objects.create(
            user=cls.pm_user,
            employee_id="EMP-SO-PM",
            full_name="Assigned PM",
            phone="+8801700005001",
            joined_date=date(2026, 1, 1),
            branch=cls.branch,
            is_project_manager=True,
        )

        cls.other_user = CustomUser.objects.create_user(
            email="signoff_other@example.com",
            password="Password123!",
            role="staff",
        )
        cls.other_profile = EmployeeProfile.objects.create(
            user=cls.other_user,
            employee_id="EMP-SO-OT",
            full_name="Other Approver",
            phone="+8801700005002",
            joined_date=date(2026, 1, 1),
            branch=cls.branch,
        )

        approve_perm = RBACRegistryService.ensure_permission("projects.approve")
        view_perm = RBACRegistryService.ensure_permission("projects.view")
        approver_role, _ = Role.objects.get_or_create(
            code="project_approver_test",
            defaults={"name": "Approver Test", "is_active": True},
        )
        RolePermission.objects.get_or_create(role=approver_role, permission=approve_perm, defaults={"data_scope": "company"})
        RolePermission.objects.get_or_create(role=approver_role, permission=view_perm, defaults={"data_scope": "company"})
        UserRoleAssignment.objects.create(user=cls.pm_user, role=approver_role, assigned_by=cls.admin)
        UserRoleAssignment.objects.create(user=cls.other_user, role=approver_role, assigned_by=cls.admin)

        cls.project = Project.objects.create(
            name="SignOff Security Project",
            project_type=cls.ptype,
            client_name="Client Corp",
            client_email="client@example.com",
            consultant="Consult Co",
            consultant_email="consultant@example.com",
            location="Dhaka",
            branch=cls.branch,
            start_date=date(2026, 1, 1),
            completion_date=date(2026, 12, 31),
        )
        cls.project.project_managers.add(cls.pm_profile)

    def test_wrong_user_cannot_sign_pm_role_and_assigned_pm_cannot_overwrite(self):
        url = reverse("projects:confirm_signoff", kwargs={"project_id": self.project.pk})

        # Unassigned user (even with projects.approve) gets 403
        self.client.force_login(self.other_user)
        resp = self.client.post(url, {"role": "project_manager", "name": "Impostor"})
        self.assertEqual(resp.status_code, 403)

        # Assigned PM succeeds and logs audit
        self.client.force_login(self.pm_user)
        resp_ok = self.client.post(url, {"role": "project_manager", "name": "Assigned PM"})
        self.assertEqual(resp_ok.status_code, 302)
        sign_off = ProjectSignOff.objects.get(project=self.project)
        self.assertEqual(sign_off.project_manager_name, "Assigned PM")
        self.assertFalse(sign_off.on_behalf)
        self.assertEqual(sign_off.signed_by, self.pm_user)
        self.assertTrue(
            AuditEvent.objects.filter(module="projects", action="project_signoff", object_id=str(self.project.pk)).exists()
        )

        # Re-signing by non-superuser is blocked (403)
        resp_dup = self.client.post(url, {"role": "project_manager", "name": "Changed Name"})
        self.assertEqual(resp_dup.status_code, 403)

    def test_superuser_signs_on_behalf_and_renders_in_ui_and_pdf(self):
        url = reverse("projects:confirm_signoff", kwargs={"project_id": self.project.pk})
        self.client.force_login(self.admin)
        resp = self.client.post(url, {"role": "site_engineer", "name": "Site Eng"})
        self.assertEqual(resp.status_code, 302)

        sign_off = ProjectSignOff.objects.get(project=self.project)
        self.assertTrue(sign_off.on_behalf)
        self.assertEqual(sign_off.signed_by, self.admin)

        detail_html = self.client.get(reverse("projects:project_detail", kwargs={"pk": self.project.pk})).content.decode("utf-8")
        self.assertIn(f"signed by {self.admin.email} (on behalf)", detail_html)

        pdf_resp = self.client.get(reverse("projects:export_pdf", kwargs={"project_id": self.project.pk}))
        self.assertEqual(pdf_resp.status_code, 200)
        pdf_text = pdf_resp.content.decode("latin-1", errors="ignore")
        self.assertIn("on behalf", pdf_text)

    def test_public_signoff_token_works_once_and_rejects_expired(self):
        # 1. Request sign-off emails public token link
        self.client.force_login(self.admin)
        req_url = reverse("projects:request_signoff", kwargs={"project_id": self.project.pk})
        with self.captureOnCommitCallbacks(execute=True):
            with patch("apps.notifications.dispatch.send_email_notification", return_value=True) as mock_mail:
                resp = self.client.post(req_url, {"role": "consultant"})
        self.assertEqual(resp.status_code, 302)
        mock_mail.assert_called_once()
        email_body = mock_mail.call_args[0][2]
        self.assertIn("/projects/signoff/", email_body)

        # 2. Public user (logged out) can sign once
        self.client.logout()
        signer = TimestampSigner(salt="project-signoff")
        token = signer.sign_object({"project_id": self.project.pk, "role": "consultant"})
        pub_url = reverse("projects:public_signoff", kwargs={"token": token})

        get_resp = self.client.get(pub_url)
        self.assertEqual(get_resp.status_code, 200)
        html = get_resp.content.decode("utf-8")
        self.assertIn(self.project.name, html)
        self.assertNotIn("Client Corp", html)

        post_resp = self.client.post(pub_url, {"name": "External Consultant"}, REMOTE_ADDR="203.0.113.10")
        self.assertEqual(post_resp.status_code, 200)
        sign_off = ProjectSignOff.objects.get(project=self.project)
        self.assertEqual(sign_off.consultant_name, "External Consultant")
        self.assertEqual(sign_off.consultant_ip, "203.0.113.10")

        # 3. Reusing token is rejected (400)
        reuse_resp = self.client.post(pub_url, {"name": "Second Try"})
        self.assertEqual(reuse_resp.status_code, 400)

        # 4. Expired token is rejected (400)
        with patch("django.core.signing.TimestampSigner.unsign_object") as mock_unsign:
            from django.core.signing import SignatureExpired
            mock_unsign.side_effect = SignatureExpired("expired")
            exp_resp = self.client.get(pub_url)
            self.assertEqual(exp_resp.status_code, 400)
            self.assertIn("expired", exp_resp.content.decode("utf-8").lower())

    def test_staff_cannot_reach_project_create_and_fix_command_removes_perms(self):
        staff_role, _ = Role.objects.get_or_create(code="staff", defaults={"name": "Staff", "is_active": True})
        add_perm = RBACRegistryService.ensure_permission("projects.add")
        edit_perm = RBACRegistryService.ensure_permission("projects.edit")
        RolePermission.objects.get_or_create(role=staff_role, permission=add_perm, defaults={"data_scope": "team"})
        RolePermission.objects.get_or_create(role=staff_role, permission=edit_perm, defaults={"data_scope": "team"})

        # Dry run leaves permissions intact
        out_dry = StringIO()
        call_command("fix_staff_project_perms", "--dry-run", stdout=out_dry)
        self.assertTrue(RolePermission.objects.filter(role=staff_role, permission=add_perm).exists())

        # Actual run removes projects.add / projects.edit / projects.delete from staff
        out = StringIO()
        call_command("fix_staff_project_perms", stdout=out)
        self.assertFalse(RolePermission.objects.filter(role=staff_role, permission=add_perm).exists())
        self.assertFalse(RolePermission.objects.filter(role=staff_role, permission=edit_perm).exists())

        # Staff user assigned to staff role cannot reach ProjectCreateView (403)
        staff_user = CustomUser.objects.create_user(
            email="plain_staff@example.com",
            password="Password123!",
            role="staff",
        )
        UserRoleAssignment.objects.create(user=staff_user, role=staff_role, assigned_by=self.admin)
        PermissionEngine.invalidate_user_cache(staff_user)

        self.client.force_login(staff_user)
        resp = self.client.get(reverse("projects:project_add"))
        self.assertEqual(resp.status_code, 403)

    def test_public_signoff_ignores_forged_xff_and_get_does_not_create_row(self):
        self.client.logout()
        signer = TimestampSigner(salt="project-signoff")
        token = signer.sign_object({"project_id": self.project.pk, "role": "client_representative"})
        pub_url = reverse("projects:public_signoff", kwargs={"token": token})

        # GET must not create a ProjectSignOff row
        self.assertFalse(ProjectSignOff.objects.filter(project=self.project).exists())
        get_resp = self.client.get(pub_url)
        self.assertEqual(get_resp.status_code, 200)
        self.assertFalse(ProjectSignOff.objects.filter(project=self.project).exists())

        # POST with forged X-Forwarded-For must store REMOTE_ADDR, not the forged IP
        post_resp = self.client.post(
            pub_url,
            {"name": "Client Rep"},
            REMOTE_ADDR="198.51.100.42",
            HTTP_X_FORWARDED_FOR="203.0.113.99, 10.0.0.1",
        )
        self.assertEqual(post_resp.status_code, 200)
        sign_off = ProjectSignOff.objects.get(project=self.project)
        self.assertEqual(sign_off.client_representative_ip, "198.51.100.42")

        # Used token cannot be reused
        reuse_resp = self.client.post(pub_url, {"name": "Another Rep"}, REMOTE_ADDR="198.51.100.43")
        self.assertEqual(reuse_resp.status_code, 400)
        sign_off.refresh_from_db()
        self.assertEqual(sign_off.client_representative_name, "Client Rep")
