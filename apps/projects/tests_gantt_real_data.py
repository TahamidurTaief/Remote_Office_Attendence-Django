import io
import json
from datetime import date, timedelta

import openpyxl
from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import CustomUser
from apps.accounts.rbac_models import Role, RolePermission, UserRoleAssignment
from apps.accounts.rbac_registry import RBACRegistryService
from apps.branches.models import Branch
from apps.employees.models import EmployeeProfile
from apps.projects.models import Project, ProjectTask, ProjectType


class RealProjectGanttTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch_a = Branch.objects.create(name="Branch A", latitude=23.8103, longitude=90.4125)
        cls.branch_b = Branch.objects.create(name="Branch B", latitude=23.8203, longitude=90.4225)
        cls.ptype = ProjectType.objects.create(name="General Construction")

        cls.admin = CustomUser.objects.create_superuser(
            email="gantt_admin@example.com",
            password="Password123!",
        )

        # Scoped branch viewer
        cls.viewer = CustomUser.objects.create_user(
            email="gantt_viewer@example.com",
            password="Password123!",
            role="staff",
        )
        cls.viewer_profile = EmployeeProfile.objects.create(
            user=cls.viewer,
            employee_id="EMP-GV-1",
            full_name="Gantt Viewer",
            phone="+8801700009001",
            joined_date=date(2026, 1, 1),
            branch=cls.branch_a,
        )
        view_perm = RBACRegistryService.ensure_permission("projects.view")
        viewer_role, _ = Role.objects.get_or_create(
            code="gantt_viewer",
            defaults={"name": "Gantt Viewer", "is_active": True},
        )
        RolePermission.objects.get_or_create(role=viewer_role, permission=view_perm, defaults={"data_scope": "branch"})
        UserRoleAssignment.objects.create(user=cls.viewer, role=viewer_role, assigned_by=cls.admin)

        cls.project_a = Project.objects.create(
            name="Real Solar Plant",
            project_type=cls.ptype,
            client_name="Solar Corp",
            location="Gazipur",
            branch=cls.branch_a,
            start_date=date(2026, 3, 1),
            completion_date=date(2026, 6, 30),
        )
        cls.project_a.project_members.add(cls.viewer_profile)

        cls.project_b = Project.objects.create(
            name="Out-of-Scope Warehouse",
            project_type=cls.ptype,
            client_name="Other Corp",
            location="Chattogram",
            branch=cls.branch_b,
            start_date=date(2026, 3, 1),
            completion_date=date(2026, 6, 30),
        )

        cls.t1 = ProjectTask.objects.create(
            project=cls.project_a,
            order=1,
            activity="Foundation Excavation",
            planned_start=date(2026, 3, 1),
            planned_finish=date(2026, 3, 15),
            status="Completed",
            progress_percent=100,
        )
        cls.t2 = ProjectTask.objects.create(
            project=cls.project_a,
            order=2,
            activity="Inverter Mounting",
            planned_start=date(2026, 3, 16),
            planned_finish=date(2026, 4, 20),
            status="In Progress",
            progress_percent=50,
        )
        cls.t3 = ProjectTask.objects.create(
            project=cls.project_a,
            order=3,
            activity="Grid Synchronization",
            planned_start=date(2026, 6, 1),
            planned_finish=date(2026, 6, 10),
            is_milestone=True,
            status="Not Started",
            progress_percent=0,
        )

        cls.empty_project = Project.objects.create(
            name="Empty Schedule Project",
            project_type=cls.ptype,
            client_name="Empty Corp",
            location="Dhaka",
            branch=cls.branch_a,
            start_date=date(2026, 4, 1),
            completion_date=date(2026, 5, 1),
        )

    def test_gantt_shows_only_real_three_tasks_and_no_reference_data(self):
        self.client.force_login(self.admin)
        url = reverse("projects:project_gantt", kwargs={"pk": self.project_a.pk})
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)

        payload = resp.context["gantt_payload"]
        self.assertEqual(len(payload["allTasks"]), 3)
        self.assertEqual(len(payload["monthlySchedule"]), 3)
        self.assertEqual(len(payload["plannerTasks"]), 3)
        self.assertEqual(
            [t["activity"] for t in payload["allTasks"]],
            ["Foundation Excavation", "Inverter Mounting", "Grid Synchronization"],
        )
        self.assertEqual(payload["monthlyRangeLabel"], "Mar 2026 – Jun 2026")
        self.assertEqual(payload["monthlyMonthCount"], 4)
        self.assertEqual(len(payload["plannerDays"]), 60)

        html = resp.content.decode("utf-8")
        self.assertNotIn("GANTT CHART (2).xlsx", html)
        self.assertNotIn("KNITTING & MAINT WORKSHOP", html)
        self.assertNotIn("CEILING/ ACP OPENING", html)
        self.assertNotIn("May 2024", html)
        self.assertNotIn("Zone Schedule Matrix", html)

    def test_gantt_planner_pagination_caps_60_days(self):
        self.client.force_login(self.admin)
        url = reverse("projects:project_gantt", kwargs={"pk": self.project_a.pk})
        resp = self.client.get(url, {"planner_offset": 60})
        self.assertEqual(resp.status_code, 200)
        payload = resp.context["gantt_payload"]
        self.assertLessEqual(len(payload["plannerDays"]), 60)
        self.assertTrue(resp.context["planner_has_prev"])

    def test_empty_project_gantt_renders_empty_state(self):
        self.client.force_login(self.admin)
        url = reverse("projects:project_gantt", kwargs={"pk": self.empty_project.pk})
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertIn("No scheduled tasks yet", html)
        self.assertIn("Add task", html)

    def test_global_gantt_route_200_and_scoped(self):
        self.client.force_login(self.viewer)
        url = reverse("projects:project_gantt_global")
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertIn("Real Solar Plant", html)
        self.assertNotIn("Out-of-Scope Warehouse", html)

    def test_gantt_export_uses_real_tasks_only(self):
        self.client.force_login(self.admin)
        url = reverse("projects:project_gantt_export", kwargs={"pk": self.project_a.pk})
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)

        wb = openpyxl.load_workbook(io.BytesIO(resp.content))
        ws_sched = wb["Schedule"]
        sheet_text = " ".join(
            str(cell.value)
            for row in ws_sched.iter_rows()
            for cell in row
            if cell.value is not None
        )
        self.assertIn("Foundation Excavation", sheet_text)
        self.assertNotIn("KNITTING & MAINT WORKSHOP", sheet_text)
        self.assertNotIn("CEILING/ ACP OPENING", sheet_text)
