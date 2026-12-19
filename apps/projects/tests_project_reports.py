from datetime import date, timedelta
from decimal import Decimal

from django.db import connection
from django.http import StreamingHttpResponse
from django.test import RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import CustomUser
from apps.branches.models import Branch
from apps.employees.models import EmployeeProfile
from apps.projects.models import (
    DailyProgressLog,
    ManpowerDeployment,
    Project,
    ProjectMaterial,
    ProjectSignOff,
    ProjectTask,
    ProjectType,
)
from apps.projects.services.project_pdf import build_project_pdf


class ProjectReportExportTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch = Branch.objects.create(name="Dhaka HQ", latitude=23.8103, longitude=90.4125)
        cls.ptype, _ = ProjectType.objects.get_or_create(name="HVAC Installation")
        cls.admin = CustomUser.objects.create_superuser(
            email="report_admin@example.com",
            password="Password123!",
        )
        cls.pm_user = CustomUser.objects.create_user(
            email="report_pm@example.com",
            password="Password123!",
            role="staff",
        )
        cls.pm = EmployeeProfile.objects.create(
            user=cls.pm_user,
            employee_id="EMP-REP-PM",
            full_name="Tariqul Manager",
            phone="+8801700006001",
            joined_date=date(2026, 1, 1),
            branch=cls.branch,
            is_project_manager=True,
        )
        cls.se_user = CustomUser.objects.create_user(
            email="report_se@example.com",
            password="Password123!",
            role="staff",
        )
        cls.se = EmployeeProfile.objects.create(
            user=cls.se_user,
            employee_id="EMP-REP-SE",
            full_name="Nadia Engineer",
            phone="+8801700006002",
            joined_date=date(2026, 1, 1),
            branch=cls.branch,
        )
        cls.today = timezone.localdate()
        cls.project = Project.objects.create(
            name="Apex Tower HVAC",
            project_type=cls.ptype,
            client_name="Apex Holdings",
            consultant="Studio Consult",
            main_contractor="BuildCorp Ltd",
            location="Gulshan",
            branch=cls.branch,
            hvac_capacity_tr=Decimal("250.00"),
            system_type="VRF System",
            start_date=cls.today - timedelta(days=15),
            completion_date=cls.today + timedelta(days=30),
        )
        cls.project.project_managers.add(cls.pm)
        cls.project.site_engineers.add(cls.se)

        ProjectTask.objects.create(
            project=cls.project,
            order=1,
            activity="Chiller Foundation",
            responsible_person=cls.se,
            planned_start=cls.today - timedelta(days=10),
            planned_finish=cls.today - timedelta(days=2),
            actual_start=cls.today - timedelta(days=9),
            status="In Progress",
            progress_percent=60,
            is_milestone=True,
            remarks="Awaiting grouting",
        )
        DailyProgressLog.objects.create(
            project=cls.project,
            date=cls.today,
            planned_work="Install risers",
            completed_work="Welded risers",
            manpower_count=0,
            supervisor_name="Karim Supervisor",
        )
        ManpowerDeployment.objects.create(
            project=cls.project,
            date=cls.today,
            trade="HVAC Technician",
            required_count=5,
            present_count=0,
        )
        ProjectMaterial.objects.create(
            project=cls.project,
            material_name="Copper Pipe 1-1/8",
            unit="meter",
            required_qty=Decimal("100.00"),
            received_qty=Decimal("40.00"),
        )
        ProjectSignOff.objects.create(
            project=cls.project,
            project_manager_name="Tariqul Manager",
            project_manager_signed_at=timezone.now(),
        )

    def test_pdf_export_content_and_zero_queries_inside_builder(self):
        from apps.projects.views import ProjectExportPDFView

        rf = RequestFactory()
        req = rf.get(reverse("projects:export_pdf", kwargs={"project_id": self.project.pk}))
        req.user = self.admin
        with CaptureQueriesContext(connection) as ctx:
            resp = ProjectExportPDFView.as_view()(req, project_id=self.project.pk)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "application/pdf")
        # 1 project + 7 prefetches (no N+1)
        self.assertLessEqual(len(ctx.captured_queries), 10)

        pdf_text = resp.content.decode("latin-1", errors="ignore")
        for expected in (
            "Apex Tower HVAC",
            "Apex Holdings",
            "Studio Consult",
            "BuildCorp Ltd",
            "Tariqul Manager",
            "Nadia Engineer",
            "Dhaka HQ",
            "VRF System",
            "250.00",
            "Chiller Foundation",
            "Delayed",
            "60%",
            "Copper Pipe 1-1/8",
        ):
            self.assertIn(expected, pdf_text)

        # Verify build_project_pdf runs 0 queries on a prefetched Project
        prefetched = (
            Project.objects.select_related("branch", "sign_off", "project_type")
            .prefetch_related(
                "project_managers",
                "site_engineers",
                "project_members",
                "tasks__responsible_person",
                "progress_logs",
                "manpower_logs",
                "materials",
            )
            .get(pk=self.project.pk)
        )
        with CaptureQueriesContext(connection) as builder_ctx:
            build_project_pdf(prefetched)
        self.assertEqual(len(builder_ctx.captured_queries), 0)

    def test_streaming_csv_exports_include_new_columns_and_low_queries(self):
        from apps.projects.views import ExportProjectTasksCSVView

        rf = RequestFactory()
        tasks_url = reverse("projects:export_tasks_csv", kwargs={"pk": self.project.pk})
        req = rf.get(tasks_url)
        req.user = self.admin
        with CaptureQueriesContext(connection) as ctx:
            resp = ExportProjectTasksCSVView.as_view()(req, pk=self.project.pk)
            self.assertIsInstance(resp, StreamingHttpResponse)
            csv_text = b"".join(resp.streaming_content).decode("utf-8")
        self.assertLessEqual(len(ctx.captured_queries), 6)

        self.client.force_login(self.admin)
        self.assertIn("Effective Status", csv_text)
        self.assertIn("Actual Start", csv_text)
        self.assertIn("Milestone", csv_text)
        self.assertIn("Delayed", csv_text)

        man_url = reverse("projects:export_manpower_csv", kwargs={"pk": self.project.pk})
        resp_man = self.client.get(man_url)
        self.assertIsInstance(resp_man, StreamingHttpResponse)
        man_text = b"".join(resp_man.streaming_content).decode("utf-8")
        self.assertIn("HVAC Technician,5,0", man_text)

        mat_url = reverse("projects:export_materials_csv", kwargs={"pk": self.project.pk})
        resp_mat = self.client.get(mat_url)
        self.assertIsInstance(resp_mat, StreamingHttpResponse)
        mat_text = b"".join(resp_mat.streaming_content).decode("utf-8")
        self.assertIn("Copper Pipe 1-1/8", mat_text)
