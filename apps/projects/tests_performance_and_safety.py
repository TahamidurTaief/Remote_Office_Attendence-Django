from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import patch

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import CustomUser
from apps.branches.models import Branch
from apps.employees.models import EmployeeProfile
from apps.projects.forms import ProjectForm
from apps.projects.models import (
    DailyProgressLog,
    ManpowerDeployment,
    Project,
    ProjectMaterial,
    ProjectSignOff,
    ProjectTask,
    ProjectType,
)


class ProjectPerformanceAndSafetyTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch = Branch.objects.create(name="HQ", latitude=23.8103, longitude=90.4125)
        cls.ptype, _ = ProjectType.objects.get_or_create(name="HVAC Installation")
        cls.admin = CustomUser.objects.create_superuser(
            email="perf_admin@example.com",
            password="Password123!",
        )
        cls.pm_user = CustomUser.objects.create_user(
            email="perf_pm@example.com",
            password="Password123!",
            role="staff",
        )
        cls.pm = EmployeeProfile.objects.create(
            user=cls.pm_user,
            employee_id="EMP-PERF-PM",
            full_name="Perf PM",
            phone="+8801700003001",
            joined_date=date(2026, 1, 1),
            branch=cls.branch,
            is_project_manager=True,
        )
        cls.today = timezone.localdate()
        cls.project = Project.objects.create(
            name="Perf Project",
            project_type=cls.ptype,
            client_name="Client",
            location="Dhaka",
            branch=cls.branch,
            start_date=cls.today - timedelta(days=5),
            completion_date=cls.today + timedelta(days=3),
        )
        cls.project.project_managers.add(cls.pm)
        ProjectTask.objects.create(
            project=cls.project,
            order=1,
            activity="Task 1",
            responsible_person=cls.pm,
            planned_start=cls.today,
            planned_finish=cls.today + timedelta(days=2),
            status="In Progress",
            progress_percent=40,
        )

    def test_material_zero_received_alerts_pm_once_per_day_via_on_commit(self):
        with patch("apps.notifications.dispatch.send_email_notification") as mock_mail:
            with self.captureOnCommitCallbacks(execute=True):
                mat = ProjectMaterial.objects.create(
                    project=self.project,
                    material_name="Copper Tube",
                    unit="m",
                    required_qty=Decimal("50.00"),
                    received_qty=Decimal("0.00"),
                )
        self.assertEqual(mock_mail.call_count, 1)
        mat.refresh_from_db()
        self.assertIsNotNone(mat.last_alert_at)

        # Second save on the same day must not send a duplicate alert
        with patch("apps.notifications.dispatch.send_email_notification") as mock_mail2:
            with self.captureOnCommitCallbacks(execute=True):
                mat.remarks = "Still waiting"
                mat.save()
        self.assertEqual(mock_mail2.call_count, 0)

    def test_global_task_list_ignores_invalid_params_instead_of_500(self):
        self.client.force_login(self.admin)
        url = reverse("projects:global_task_list")
        resp = self.client.get(
            url,
            {
                "employee": "not-an-int",
                "project": "abc",
                "date_start": "bad-date",
                "date_end": "2026-99-99",
            },
        )
        self.assertEqual(resp.status_code, 200)

    def test_project_detail_does_not_create_signoff_on_get_and_lazy_partials_render_zero(self):
        DailyProgressLog.objects.create(
            project=self.project,
            date=self.today,
            planned_work="Work A",
            completed_work="Done A",
            manpower_count=0,
            supervisor_name="Sup",
        )
        ManpowerDeployment.objects.create(
            project=self.project,
            date=self.today,
            trade="Technician",
            required_count=3,
            present_count=0,
        )
        ProjectMaterial.objects.create(
            project=self.project,
            material_name="Bolt",
            unit="pcs",
            required_qty=Decimal("10.00"),
            received_qty=Decimal("5.00"),
        )

        self.client.force_login(self.admin)
        self.assertFalse(ProjectSignOff.objects.filter(project=self.project).exists())
        detail_resp = self.client.get(reverse("projects:project_detail", kwargs={"pk": self.project.pk}))
        self.assertEqual(detail_resp.status_code, 200)
        self.assertFalse(ProjectSignOff.objects.filter(project=self.project).exists())

        logs_resp = self.client.get(reverse("projects:project_partial_logs", kwargs={"pk": self.project.pk}))
        self.assertEqual(logs_resp.status_code, 200)
        self.assertIn(">0<", logs_resp.content.decode("utf-8"))

        mp_resp = self.client.get(reverse("projects:project_partial_manpower", kwargs={"pk": self.project.pk}))
        self.assertEqual(mp_resp.status_code, 200)
        self.assertIn(">0<", mp_resp.content.decode("utf-8"))

        mat_resp = self.client.get(reverse("projects:project_partial_materials", kwargs={"pk": self.project.pk}))
        self.assertEqual(mat_resp.status_code, 200)
        self.assertIn("Bolt", mat_resp.content.decode("utf-8"))

        act_resp = self.client.get(reverse("projects:project_partial_activities", kwargs={"pk": self.project.pk}))
        self.assertEqual(act_resp.status_code, 200)

    def test_requires_hvac_fields_flag_drives_project_form_validation(self):
        custom_hvac = ProjectType.objects.create(name="Chilled Water Plant", requires_hvac_fields=True)
        form = ProjectForm(
            data={
                "name": "Custom HVAC",
                "project_type": custom_hvac.pk,
                "client_name": "Client",
                "location": "Dhaka",
                "start_date": self.today.isoformat(),
                "completion_date": (self.today + timedelta(days=10)).isoformat(),
                "status": "Not Started",
                "branch": self.branch.pk,
            },
            user=self.admin,
        )
        self.assertFalse(form.is_valid())
        self.assertIn("system_type", form.errors)

    def test_project_pages_stay_under_25_queries(self):
        self.client.force_login(self.admin)
        for name, kwargs in (
            ("projects:project_list", {}),
            ("projects:project_detail", {"pk": self.project.pk}),
            ("projects:project_gantt", {"pk": self.project.pk}),
        ):
            with self.subTest(route=name):
                url = reverse(name, kwargs=kwargs)
                with CaptureQueriesContext(connection) as ctx:
                    resp = self.client.get(url)
                self.assertEqual(resp.status_code, 200)
                self.assertLess(len(ctx.captured_queries), 25, f"{name} ran {len(ctx.captured_queries)} queries")
