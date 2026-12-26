from datetime import date, timedelta
from unittest.mock import patch

from django.core import mail
from django.core.signing import TimestampSigner
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import CustomUser
from apps.accounts.permissions import PermissionEngine
from apps.accounts.rbac_models import Role, RolePermission, UserRoleAssignment
from apps.accounts.rbac_registry import RBACRegistryService
from apps.admin_panel.analytics_service import get_work_analytics
from apps.branches.models import Branch, Holiday, OfficeSchedule
from apps.employees.forms import WizardStep4Form
from apps.employees.models import Employee, EmployeeProfile
from apps.notifications import outbox
from apps.projects.forms import ProjectForm
from apps.projects.models import (
    Project,
    ProjectSignOff,
    ProjectTask,
    ProjectTaskReply,
    ProjectType,
    TaskTemplate,
    TaskTemplateItem,
)


@override_settings(EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
class ProjectEndToEndFlowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        RBACRegistryService.sync_database()
        cls.branch = Branch.objects.create(name="E2E HQ", latitude=23.8103, longitude=90.4125)
        # Friday & Saturday off (working_days = Sun..Thu)
        OfficeSchedule.objects.update_or_create(
            branch=cls.branch,
            defaults={"working_days": ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday"]},
        )
        # Add a mid-week holiday on Tuesday 2027-06-01
        Holiday.objects.create(
            name="Midweek Holiday",
            date=date(2027, 6, 1),
            branch=cls.branch,
        )

        cls.ptype, _ = ProjectType.objects.get_or_create(name="HVAC Installation")
        cls.template = TaskTemplate.objects.create(name="E2E HVAC Template")
        TaskTemplateItem.objects.create(
            template=cls.template,
            order=1,
            activity="Site Preparation",
            default_duration_days=2,
        )
        TaskTemplateItem.objects.create(
            template=cls.template,
            order=2,
            activity="Duct Installation",
            default_duration_days=2,
        )

        cls.admin = CustomUser.objects.create_superuser(
            email="e2e_admin@example.com",
            password="Password123!",
        )

        cls.staff_role = Role.objects.get(code="staff")
        cls.pm_role = Role.objects.get(code="project_manager")
        # Ensure project_manager has projects.approve for sign-off & review
        approve_perm = RBACRegistryService.ensure_permission("projects.approve")
        RolePermission.objects.get_or_create(
            role=cls.pm_role,
            permission=approve_perm,
            defaults={"data_scope": "branch"},
        )

        # Staff employee
        cls.staff_user = CustomUser.objects.create_user(
            email="e2e_staff@example.com",
            password="Password123!",
            role="staff",
        )
        UserRoleAssignment.objects.create(user=cls.staff_user, role=cls.staff_role, assigned_by=cls.admin)
        cls.staff_emp = Employee.objects.create(
            employee_number="EMP-E2E-STAFF",
            first_name="E2E",
            last_name="Staff",
            phone="+8801788000001",
            branch=cls.branch,
            joined_date=date(2026, 1, 1),
            user=cls.staff_user,
            status="active",
        )
        cls.staff_profile = EmployeeProfile.objects.create(
            user=cls.staff_user,
            master_employee=cls.staff_emp,
            employee_id=cls.staff_emp.employee_number,
            full_name="E2E Staff",
            phone=cls.staff_emp.phone,
            joined_date=date(2026, 1, 1),
            branch=cls.branch,
        )

        # Second staff employee for team-edit preservation check
        cls.extra_user = CustomUser.objects.create_user(
            email="e2e_extra@example.com",
            password="Password123!",
            role="staff",
        )
        cls.extra_profile = EmployeeProfile.objects.create(
            user=cls.extra_user,
            employee_id="EMP-E2E-EXTRA",
            full_name="E2E Extra",
            phone="+8801788000002",
            joined_date=date(2026, 1, 1),
            branch=cls.branch,
        )

        # PM master employee (initially without PM flag; enabled via WizardStep4Form in test)
        cls.pm_master = Employee.objects.create(
            employee_number="EMP-E2E-PM",
            first_name="E2E",
            last_name="Manager",
            phone="+8801788000003",
            branch=cls.branch,
            joined_date=date(2026, 1, 1),
            status="active",
        )

    def _enable_pm_via_wizard(self):
        form = WizardStep4Form(
            data={
                "login_method": "email",
                "login_email": "e2e_pm@example.com",
                "password1": "Password123!",
                "password2": "Password123!",
                "roles": [str(self.pm_role.pk)],
                "data_scope": "branch",
                "is_project_manager": True,
            },
            employee=self.pm_master,
            actor=self.admin,
        )
        self.assertTrue(form.is_valid(), form.errors)
        pm_user = form.save()
        self.pm_master.refresh_from_db()
        pm_profile = self.pm_master.legacy_profile
        PermissionEngine.invalidate_user_cache(pm_user)
        return pm_user, pm_profile

    def test_full_end_to_end_project_workflow(self):
        # 1. Employee wizard step 4: set Project Manager toggle -> PM shows in ProjectForm list
        pm_user, pm_profile = self._enable_pm_via_wizard()
        self.assertTrue(pm_profile.is_project_manager)
        p_form = ProjectForm(user=self.admin)
        self.assertIn(pm_profile, p_form.fields["project_managers"].queryset)

        # 2. Create project with template -> tasks scheduled sequentially, skipping weekly holidays & Holiday rows
        self.client.force_login(self.admin)
        create_resp = self.client.post(
            reverse("projects:project_add"),
            {
                "name": "E2E Tower HVAC",
                "project_type": self.ptype.pk,
                "client_name": "Apex Client",
                "client_email": "apex_client@example.com",
                "consultant": "Apex Consult",
                "consultant_email": "apex_consult@example.com",
                "location": "Dhaka",
                "branch": self.branch.pk,
                "start_date": "2027-05-31",  # Monday
                "completion_date": "2027-06-20",
                "status": "Not Started",
                "task_template": self.template.pk,
                "system_type": "VRF",
                "hvac_capacity_tr": "100.00",
                "project_managers": [pm_profile.pk],
                "project_members": [self.staff_profile.pk],
            },
        )
        self.assertEqual(
            create_resp.status_code,
            302,
            create_resp.context["form"].errors if create_resp.context and "form" in create_resp.context else "",
        )
        project = Project.objects.get(name="E2E Tower HVAC")
        tasks = list(project.tasks.order_by("order"))
        self.assertEqual(len(tasks), 2)
        t1, t2 = tasks
        # 2027-05-31 (Mon) is working, 2027-06-01 (Tue) is Holiday -> t1 finishes 2027-06-02 (Wed)
        self.assertEqual(t1.planned_start, date(2027, 5, 31))
        self.assertEqual(t1.planned_finish, date(2027, 6, 2))
        # t2 starts next working day 2027-06-03 (Thu), skips Fri 06-04 & Sat 06-05 -> finishes 2027-06-06 (Sun)
        self.assertEqual(t2.planned_start, date(2027, 6, 3))
        self.assertEqual(t2.planned_finish, date(2027, 6, 6))

        # 3. Edit project, change team -> old members stay when preserved/re-submitted and existing PM stays
        edit_resp = self.client.post(
            reverse("projects:project_edit", kwargs={"pk": project.pk}),
            {
                "name": project.name,
                "project_type": self.ptype.pk,
                "client_name": project.client_name,
                "client_email": project.client_email,
                "consultant": project.consultant,
                "consultant_email": project.consultant_email,
                "location": project.location,
                "branch": self.branch.pk,
                "start_date": "2027-05-31",
                "completion_date": "2027-06-20",
                "status": project.status,
                "system_type": "VRF",
                "hvac_capacity_tr": "100.00",
                "project_managers": [pm_profile.pk],
                "project_members": [self.staff_profile.pk, self.extra_profile.pk],
            },
        )
        self.assertEqual(
            edit_resp.status_code,
            302,
            edit_resp.context["form"].errors if edit_resp.context and "form" in edit_resp.context else "",
        )
        self.assertTrue(project.project_members.filter(pk=self.staff_profile.pk).exists())
        self.assertTrue(project.project_members.filter(pk=self.extra_profile.pk).exists())

        # 4. Assign task to staff -> staff gets email notification
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            assign_resp = self.client.post(
                reverse("projects:project_task_edit", kwargs={"pk": t1.pk}),
                {
                    "order": t1.order,
                    "activity": t1.activity,
                    "responsible_person": self.staff_profile.pk,
                    "planned_start": "2027-05-31",
                    "planned_finish": "2027-06-02",
                    "status": "In Progress",
                    "progress_percent": 20,
                    "points": t1.points,
                },
            )
        self.assertEqual(
            assign_resp.status_code,
            302,
            assign_resp.context["form"].errors if assign_resp.context and "form" in assign_resp.context else "",
        )
        t1.refresh_from_db()
        self.assertEqual(t1.responsible_person_id, self.staff_profile.pk)
        outbox.drain()
        self.assertTrue(any(self.staff_user.email in m.to for m in mail.outbox))

        # 5. Staff submits task via staff_task_complete -> status Under Review, PM notified
        self.client.force_login(self.staff_user)
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            submit_resp = self.client.post(
                reverse("projects:staff_task_complete", kwargs={"pk": t1.pk}),
                {"note": "Work done", "progress_percent": 100},
            )
        self.assertEqual(submit_resp.status_code, 200)
        t1.refresh_from_db()
        self.assertEqual(t1.status, "Under Review")
        outbox.drain()
        self.assertTrue(any(pm_user.email in m.to for m in mail.outbox))

        # 6. PM rejects (restores status & stores reason), then staff re-submits & PM approves
        self.client.force_login(pm_user)
        rej_resp = self.client.post(
            reverse("projects:task_approve_api", kwargs={"pk": t1.pk}),
            {"action": "reject", "reason": "Missing photo"},
        )
        self.assertEqual(rej_resp.status_code, 200)
        t1.refresh_from_db()
        self.assertEqual(t1.status, "Not Started")
        self.assertTrue(ProjectTaskReply.objects.filter(task=t1, message__icontains="Missing photo").exists())

        self.client.force_login(self.staff_user)
        self.assertEqual(
            self.client.post(
                reverse("projects:staff_task_complete", kwargs={"pk": t1.pk}),
                {"note": "Photo attached", "progress_percent": 100},
            ).status_code,
            200,
        )
        self.client.force_login(pm_user)
        app_resp = self.client.post(
            reverse("projects:task_approve_api", kwargs={"pk": t1.pk}),
            {"action": "approve"},
        )
        self.assertEqual(app_resp.status_code, 200)
        t1.refresh_from_db()
        project.refresh_from_db()
        self.assertEqual(t1.status, "Completed")
        self.assertEqual(project.progress_percent, 50)
        self.assertEqual(project.status, "In Progress")

        # 7. Bulk status change to Completed then back to In Progress -> completed_at cleared, progress consistent
        self.client.force_login(self.admin)
        self.client.post(
            reverse("projects:project_task_bulk_status", kwargs={"project_id": project.pk}),
            {"task_ids": [t2.pk], "new_status": "Completed"},
        )
        t2.refresh_from_db()
        project.refresh_from_db()
        self.assertEqual(t2.status, "Completed")
        self.assertIsNotNone(t2.completed_at)
        self.assertEqual(project.progress_percent, 100)

        self.client.post(
            reverse("projects:project_task_bulk_status", kwargs={"project_id": project.pk}),
            {"task_ids": [t2.pk], "new_status": "In Progress"},
        )
        t2.refresh_from_db()
        project.refresh_from_db()
        self.assertEqual(t2.status, "In Progress")
        self.assertEqual(t2.progress_percent, 99)
        self.assertIsNone(t2.completed_at)
        self.assertEqual(project.status, "In Progress")

        self.client.post(
            reverse("projects:project_task_bulk_status", kwargs={"project_id": project.pk}),
            {"task_ids": [t2.pk], "new_status": "In Progress", "progress_percent": "60"},
        )
        t2.refresh_from_db()
        project.refresh_from_db()
        self.assertEqual(t2.progress_percent, 60)
        self.assertLess(project.progress_percent, 100)

        # 8. Overdue incomplete task counts as Delayed in detail, global task list, analytics & PDF; Under Review does not
        today = timezone.localdate()
        project.completion_date = today + timedelta(days=30)
        project.save(update_fields=["completion_date"])
        t2.responsible_person = self.staff_profile
        t2.planned_start = today - timedelta(days=5)
        t2.planned_finish = today - timedelta(days=1)
        t2.status = "In Progress"
        t2.save()

        detail_resp = self.client.get(reverse("projects:project_detail", kwargs={"pk": project.pk}))
        self.assertEqual(detail_resp.context["delayed_count"], 1)

        global_resp = self.client.get(reverse("projects:global_task_list"), {"project": project.pk, "status": "Delayed"})
        self.assertEqual(global_resp.status_code, 200)
        self.assertEqual(len(global_resp.context["tasks"]), 1)

        analytics = get_work_analytics(
            self.admin,
            params={
                "range": "custom",
                "start_date": (today - timedelta(days=10)).isoformat(),
                "end_date": (today + timedelta(days=5)).isoformat(),
            },
        )
        self.assertEqual(analytics["work_delayed_tasks"], 1)

        # Switch overdue t2 to Under Review -> delayed_count becomes 0
        t2.status = "Under Review"
        t2.save()
        detail_ur = self.client.get(reverse("projects:project_detail", kwargs={"pk": project.pk}))
        self.assertEqual(detail_ur.context["delayed_count"], 0)
        self.assertEqual(detail_ur.context["under_review_count"], 1)

        # 9. Export PDF & CSV
        pdf_resp = self.client.get(reverse("projects:export_pdf", kwargs={"project_id": project.pk}))
        self.assertEqual(pdf_resp.status_code, 200)
        self.assertEqual(pdf_resp["Content-Type"], "application/pdf")
        pdf_text = pdf_resp.content.decode("latin-1", errors="ignore")
        self.assertIn("E2E Tower HVAC", pdf_text)

        csv_resp = self.client.get(reverse("projects:export_tasks_csv", kwargs={"pk": project.pk}))
        self.assertEqual(csv_resp.status_code, 200)
        self.assertTrue(csv_resp.streaming)
        csv_body = b"".join(csv_resp.streaming_content).decode("utf-8")
        self.assertIn("Site Preparation", csv_body)
        self.assertIn("Duct Installation", csv_body)

        # 10. Gantt page & global Gantt page: 200, show only real tasks, no demo names
        gantt_resp = self.client.get(reverse("projects:project_gantt", kwargs={"pk": project.pk}))
        self.assertEqual(gantt_resp.status_code, 200)
        gantt_html = gantt_resp.content.decode("utf-8")
        self.assertIn("Site Preparation", gantt_html)
        self.assertNotIn("GANTT CHART (2).xlsx", gantt_html)

        global_gantt_resp = self.client.get(reverse("projects:project_gantt_global"))
        self.assertEqual(global_gantt_resp.status_code, 200)

        # 11. Sign-off: staff cannot sign PM role; PM can; external consultant link works once only
        self.client.force_login(self.staff_user)
        self.assertEqual(
            self.client.post(
                reverse("projects:confirm_signoff", kwargs={"project_id": project.pk}),
                {"role": "project_manager", "name": "Impostor"},
            ).status_code,
            403,
        )
        self.client.force_login(pm_user)
        self.assertEqual(
            self.client.post(
                reverse("projects:confirm_signoff", kwargs={"project_id": project.pk}),
                {"role": "project_manager", "name": "E2E Manager"},
            ).status_code,
            302,
        )
        self.client.logout()
        token = TimestampSigner(salt="project-signoff").sign_object(
            {"project_id": project.pk, "role": "consultant"}
        )
        pub_url = reverse("projects:public_signoff", kwargs={"token": token})
        self.assertEqual(
            self.client.post(pub_url, {"name": "External Consult"}, REMOTE_ADDR="198.51.100.7").status_code,
            200,
        )
        self.assertEqual(
            self.client.post(pub_url, {"name": "Reuse Attempt"}, REMOTE_ADDR="198.51.100.7").status_code,
            400,
        )

        # 12. Query-count: each page under 25 queries
        self.client.force_login(self.admin)
        for url in [
            reverse("projects:project_list"),
            reverse("projects:project_detail", kwargs={"pk": project.pk}),
            reverse("projects:project_gantt", kwargs={"pk": project.pk}),
            reverse("projects:global_task_list"),
        ]:
            with CaptureQueriesContext(connection) as ctx:
                resp = self.client.get(url)
            self.assertEqual(resp.status_code, 200, url)
            self.assertLess(len(ctx), 25, f"{url} took {len(ctx)} queries")

        # 13. Staff user cannot open /projects/add/ (403)
        self.client.force_login(self.staff_user)
        self.assertEqual(self.client.get(reverse("projects:project_add")).status_code, 403)
