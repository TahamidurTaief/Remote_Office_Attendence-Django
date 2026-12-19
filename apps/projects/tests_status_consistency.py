from datetime import date, timedelta

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import CustomUser
from apps.admin_panel.analytics_service import get_work_analytics
from apps.branches.models import Branch
from apps.employees.models import EmployeeProfile
from apps.projects.forms import ProjectForm
from apps.projects.models import Project, ProjectTask, ProjectType
from apps.projects.services.status import task_effective_status


class StatusProgressConsistencyTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch = Branch.objects.create(name="HQ", latitude=23.8103, longitude=90.4125)
        cls.ptype = ProjectType.objects.create(name="General Construction")
        cls.admin = CustomUser.objects.create_superuser(
            email="consistency_admin@example.com",
            password="Password123!",
        )
        cls.emp_user = CustomUser.objects.create_user(
            email="consistency_emp@example.com",
            password="Password123!",
            role="staff",
        )
        cls.emp = EmployeeProfile.objects.create(
            user=cls.emp_user,
            employee_id="EMP-CONS-1",
            full_name="Consistency Employee",
            phone="+8801700007001",
            joined_date=date(2026, 1, 1),
            branch=cls.branch,
        )

    def test_overdue_task_counts_delayed_in_detail_analytics_and_pdf(self):
        today = timezone.localdate()
        project = Project.objects.create(
            name="Overdue Project",
            project_type=self.ptype,
            client_name="Client",
            location="Dhaka",
            branch=self.branch,
            start_date=today - timedelta(days=20),
            completion_date=today + timedelta(days=20),
        )
        project.project_members.add(self.emp)
        overdue_task = ProjectTask.objects.create(
            project=project,
            order=1,
            activity="Overdue Excavation",
            responsible_person=self.emp,
            planned_start=today - timedelta(days=10),
            planned_finish=today - timedelta(days=2),
            status="In Progress",
            progress_percent=50,
        )
        self.assertEqual(task_effective_status(overdue_task), "Delayed")

        self.client.force_login(self.admin)

        # 1. ProjectDetailView counts
        detail_resp = self.client.get(reverse("projects:project_detail", kwargs={"pk": project.pk}))
        self.assertEqual(detail_resp.status_code, 200)
        self.assertEqual(detail_resp.context["delayed_count"], 1)
        self.assertEqual(detail_resp.context["in_progress_count"], 0)

        # 2. get_work_analytics counts
        analytics = get_work_analytics(
            self.admin,
            params={
                "range": "custom",
                "start_date": (today - timedelta(days=15)).isoformat(),
                "end_date": (today + timedelta(days=5)).isoformat(),
            },
        )
        self.assertEqual(analytics["work_delayed_tasks"], 1)

        # 3. ProjectExportPDFView succeeds and uses effective_status
        pdf_resp = self.client.get(reverse("projects:export_pdf", kwargs={"project_id": project.pk}))
        self.assertEqual(pdf_resp.status_code, 200)
        self.assertEqual(pdf_resp["Content-Type"], "application/pdf")

    def test_project_becomes_completed_when_all_done_and_respects_status_locked(self):
        today = timezone.localdate()
        project = Project.objects.create(
            name="Auto Status Project",
            project_type=self.ptype,
            client_name="Client",
            location="Dhaka",
            branch=self.branch,
            start_date=today,
            completion_date=today + timedelta(days=30),
        )
        t1 = ProjectTask.objects.create(
            project=project,
            order=1,
            activity="Task 1",
            status="Not Started",
            progress_percent=0,
            points=10,
        )
        project.refresh_from_db()
        self.assertEqual(project.status, "Not Started")

        t1.status = "In Progress"
        t1.progress_percent = 50
        t1.save()
        project.refresh_from_db()
        self.assertEqual(project.status, "In Progress")

        t1.status = "Completed"
        t1.progress_percent = 100
        t1.save()
        project.refresh_from_db()
        self.assertEqual(project.status, "Completed")
        self.assertEqual(project.progress_percent, 100)

        # status_locked preserves manual status
        project.status_locked = True
        project.status = "In Progress"
        project.save(update_fields=["status_locked", "status"])
        project.recalculate_progress()
        project.refresh_from_db()
        self.assertEqual(project.status, "In Progress")

    def test_zero_point_tasks_use_simple_average_progress(self):
        today = timezone.localdate()
        project = Project.objects.create(
            name="Zero Point Project",
            project_type=self.ptype,
            client_name="Client",
            location="Dhaka",
            branch=self.branch,
            start_date=today,
            completion_date=today + timedelta(days=10),
        )
        ProjectTask.objects.create(
            project=project,
            order=1,
            activity="Zero Pt A",
            status="Completed",
            progress_percent=100,
            points=0,
        )
        ProjectTask.objects.create(
            project=project,
            order=2,
            activity="Zero Pt B",
            status="Not Started",
            progress_percent=0,
            points=0,
        )
        project.refresh_from_db()
        self.assertEqual(project.progress_percent, 50)

    def test_start_only_task_appears_in_work_analytics(self):
        today = timezone.localdate()
        project = Project.objects.create(
            name="Start Only Project",
            project_type=self.ptype,
            client_name="Client",
            location="Dhaka",
            branch=self.branch,
            start_date=today,
            completion_date=today + timedelta(days=10),
        )
        ProjectTask.objects.create(
            project=project,
            order=1,
            activity="Start Only Task",
            responsible_person=self.emp,
            planned_start=today,
            planned_finish=None,
            status="In Progress",
            progress_percent=20,
        )
        analytics = get_work_analytics(
            self.admin,
            params={
                "range": "custom",
                "start_date": (today - timedelta(days=1)).isoformat(),
                "end_date": (today + timedelta(days=5)).isoformat(),
            },
        )
        self.assertEqual(analytics["work_total_tasks"], 1)
        titles = [r["activity"] for r in analytics["work_page_obj"].object_list]
        self.assertIn("Start Only Task", titles)

    def test_global_task_list_uses_point_weighted_project_progress(self):
        today = timezone.localdate()
        project = Project.objects.create(
            name="Weighted Progress Project",
            project_type=self.ptype,
            client_name="Client",
            location="Dhaka",
            branch=self.branch,
            start_date=today,
            completion_date=today + timedelta(days=10),
        )
        ProjectTask.objects.create(
            project=project,
            order=1,
            activity="Heavy Task",
            status="Completed",
            progress_percent=100,
            points=90,
        )
        ProjectTask.objects.create(
            project=project,
            order=2,
            activity="Light Task",
            status="Not Started",
            progress_percent=0,
            points=10,
        )
        self.client.force_login(self.admin)
        resp = self.client.get(reverse("projects:global_task_list"), {"project": project.pk})
        self.assertEqual(resp.status_code, 200)
        plist = resp.context["project_list"]
        self.assertEqual(len(plist), 1)
        self.assertEqual(plist[0]["progress_percent"], 90)

    def test_progress_percent_removed_from_project_form(self):
        form = ProjectForm(user=self.admin)
        self.assertNotIn("progress_percent", form.fields)

    def test_overdue_under_review_task_is_not_delayed(self):
        from apps.projects.services.status import aggregate_task_counts, effective_status_expression

        today = timezone.localdate()
        project = Project.objects.create(
            name="Under Review Overdue Project",
            project_type=self.ptype,
            client_name="Client",
            location="Dhaka",
            branch=self.branch,
            start_date=today - timedelta(days=20),
            completion_date=today + timedelta(days=20),
        )
        task = ProjectTask.objects.create(
            project=project,
            order=1,
            activity="Submitted Overdue Task",
            responsible_person=self.emp,
            planned_start=today - timedelta(days=10),
            planned_finish=today - timedelta(days=2),
            status="Under Review",
            progress_percent=90,
        )

        self.assertFalse(task.is_delayed)
        self.assertEqual(task.effective_status, "Under Review")
        self.assertEqual(task_effective_status(task), "Under Review")

        counts = aggregate_task_counts(project.tasks.all())
        self.assertEqual(counts["under_review_count"], 1)
        self.assertEqual(counts["delayed_count"], 0)

        annotated = project.tasks.annotate(eff=effective_status_expression(today)).values_list("eff", flat=True).first()
        self.assertEqual(annotated, "Under Review")

        project.refresh_from_db()
        self.assertEqual(project.status, "In Progress")

    def test_apply_task_status_99_and_optional_progress(self):
        from apps.projects.services.task_status import apply_task_status

        today = timezone.localdate()
        project = Project.objects.create(
            name="Progress 99 Project",
            project_type=self.ptype,
            client_name="Client",
            location="Dhaka",
            branch=self.branch,
            start_date=today,
            completion_date=today + timedelta(days=10),
        )
        task = ProjectTask.objects.create(
            project=project,
            order=1,
            activity="Revert Task",
            status="Completed",
            progress_percent=100,
        )
        apply_task_status(task, "In Progress")
        self.assertEqual(task.progress_percent, 99)
        self.assertIsNone(task.completed_at)

        apply_task_status(task, "Delayed", progress_percent=40)
        self.assertEqual(task.progress_percent, 40)

        apply_task_status(task, "Completed")
        self.assertEqual(task.progress_percent, 100)
        apply_task_status(task, "Delayed")
        self.assertEqual(task.progress_percent, 99)
