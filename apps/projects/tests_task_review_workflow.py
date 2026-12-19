from datetime import date
from unittest.mock import patch

from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.accounts.models import CustomUser
from apps.branches.models import Branch
from apps.employees.models import EmployeeProfile
from apps.projects.models import Project, ProjectTask, ProjectTaskReply, ProjectType


class TaskReviewWorkflowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch = Branch.objects.create(name="HQ", latitude=23.8103, longitude=90.4125)
        cls.ptype = ProjectType.objects.create(name="General Construction")
        cls.admin = CustomUser.objects.create_superuser(
            email="review_admin@example.com",
            password="Password123!",
        )
        cls.pm_user = CustomUser.objects.create_user(
            email="review_pm@example.com",
            password="Password123!",
            role="staff",
        )
        cls.pm_profile = EmployeeProfile.objects.create(
            user=cls.pm_user,
            employee_id="EMP-REV-PM",
            full_name="Review PM",
            phone="+8801700008001",
            joined_date=date(2026, 1, 1),
            branch=cls.branch,
            is_project_manager=True,
        )
        cls.staff_user = CustomUser.objects.create_user(
            email="review_staff@example.com",
            password="Password123!",
            role="staff",
        )
        cls.staff_profile = EmployeeProfile.objects.create(
            user=cls.staff_user,
            employee_id="EMP-REV-ST",
            full_name="Review Staff",
            phone="+8801700008002",
            joined_date=date(2026, 1, 1),
            branch=cls.branch,
        )
        cls.project = Project.objects.create(
            name="Review Workflow Project",
            project_type=cls.ptype,
            client_name="Client",
            location="Dhaka",
            branch=cls.branch,
            start_date=date(2026, 1, 1),
            completion_date=date(2026, 12, 31),
        )
        cls.project.project_managers.add(cls.pm_profile)
        cls.project.project_members.add(cls.staff_profile)

    def test_approve_without_pending_submission_returns_400(self):
        task = ProjectTask.objects.create(
            project=self.project,
            order=1,
            activity="No Pending Task",
            responsible_person=self.staff_profile,
            status="Not Started",
            progress_percent=0,
        )
        self.client.force_login(self.admin)
        url = reverse("projects:task_approve_api", kwargs={"pk": task.pk})
        resp = self.client.post(url, {"action": "approve"})
        self.assertEqual(resp.status_code, 400)
        self.assertIn("no pending submission", resp.json()["error"].lower())

    def test_reject_restores_status_and_creates_reply(self):
        task = ProjectTask.objects.create(
            project=self.project,
            order=2,
            activity="Partially Done Task",
            responsible_person=self.staff_profile,
            status="Under Review",
            progress_percent=40,
            pending_progress_percent=100,
            pending_employee_note="Finished all",
        )
        self.client.force_login(self.admin)
        url = reverse("projects:task_approve_api", kwargs={"pk": task.pk})
        with self.captureOnCommitCallbacks(execute=True):
            with patch("apps.notifications.dispatch.log_activity") as mock_log:
                resp = self.client.post(url, {"action": "reject", "reason": "Missing test report"})
        self.assertEqual(resp.status_code, 200)
        task.refresh_from_db()
        self.assertEqual(task.status, "In Progress")
        self.assertEqual(task.progress_percent, 40)
        self.assertIsNone(task.pending_progress_percent)
        self.assertEqual(task.pending_employee_note, "")
        self.assertTrue(
            ProjectTaskReply.objects.filter(task=task, message__icontains="Missing test report").exists()
        )
        mock_log.assert_called_once()
        self.assertEqual(mock_log.call_args.kwargs["verb"], "task_rejected")
        self.assertEqual(mock_log.call_args.kwargs["notify_users"], [self.staff_user])

    def test_pm_notified_once_on_submit_under_review(self):
        task = ProjectTask.objects.create(
            project=self.project,
            order=3,
            activity="Submit Review Task",
            responsible_person=self.staff_profile,
            status="Not Started",
            progress_percent=0,
        )
        self.client.force_login(self.staff_user)
        submit_url = reverse("projects:staff_task_complete", kwargs={"pk": task.pk})
        with self.captureOnCommitCallbacks(execute=True):
            with patch("apps.notifications.dispatch.log_activity") as mock_log:
                resp = self.client.post(submit_url, {"progress_percent": 100, "note": "Ready for review"})
        self.assertEqual(resp.status_code, 200)
        task.refresh_from_db()
        self.assertEqual(task.status, "Under Review")
        mock_log.assert_called_once()
        self.assertEqual(mock_log.call_args.kwargs["verb"], "task_submitted")
        self.assertEqual(mock_log.call_args.kwargs["notify_users"], [self.pm_user])

    def test_bulk_status_completed_to_in_progress_clears_completed_at_and_recalculates_once(self):
        t1 = ProjectTask.objects.create(
            project=self.project,
            order=4,
            activity="Bulk Task 1",
            status="Completed",
            progress_percent=100,
            completed_at=timezone.now(),
        )
        t2 = ProjectTask.objects.create(
            project=self.project,
            order=5,
            activity="Bulk Task 2",
            status="Completed",
            progress_percent=100,
            completed_at=timezone.now(),
        )
        self.client.force_login(self.admin)
        url = reverse("projects:project_task_bulk_status", kwargs={"project_id": self.project.pk})
        with patch.object(Project, "recalculate_progress", autospec=True, wraps=Project.recalculate_progress) as mock_recalc:
            resp = self.client.post(url, {"task_ids": [t1.pk, t2.pk], "status": "In Progress"})
        self.assertEqual(resp.status_code, 302)
        t1.refresh_from_db()
        t2.refresh_from_db()
        self.assertEqual(t1.status, "In Progress")
        self.assertEqual(t1.progress_percent, 99)
        self.assertIsNone(t1.completed_at)
        self.assertEqual(t2.status, "In Progress")
        self.assertEqual(t2.progress_percent, 99)
        self.assertIsNone(t2.completed_at)
        self.assertEqual(mock_recalc.call_count, 1)

    def test_project_detail_shows_under_review_tab_and_approve_reject_buttons(self):
        ProjectTask.objects.create(
            project=self.project,
            order=6,
            activity="Pending Approval Task",
            responsible_person=self.staff_profile,
            status="Under Review",
            pending_progress_percent=100,
        )
        self.client.force_login(self.admin)
        resp = self.client.get(reverse("projects:project_detail", kwargs={"pk": self.project.pk}))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertIn("Under Review", html)
        self.assertIn("approveTask(", html)
        self.assertIn("openRejectModal(", html)
