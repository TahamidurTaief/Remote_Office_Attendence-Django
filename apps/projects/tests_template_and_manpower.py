from datetime import date, timedelta
from unittest.mock import patch

from django.contrib.messages import get_messages
from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import CustomUser
from apps.attendance.models import Attendance
from apps.branches.models import Branch, Holiday, OfficeSchedule
from apps.employees.models import Department, Designation, Employee, EmployeeProfile
from apps.projects.models import (
    ManpowerDeployment,
    Project,
    ProjectTask,
    ProjectType,
    TaskTemplate,
    TaskTemplateItem,
)


class TemplateApplyAndManpowerAutoFillTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch = Branch.objects.create(name="Site Branch", latitude=23.8103, longitude=90.4125)
        # Ensure Friday is weekly holiday (working days: Sat-Thu)
        OfficeSchedule.objects.update_or_create(
            branch=cls.branch,
            defaults={"working_days": ["saturday", "sunday", "monday", "tuesday", "wednesday", "thursday"]},
        )
        # Public holiday on Monday 2026-03-09
        Holiday.objects.create(name="Site Holiday", date=date(2026, 3, 9), branch=cls.branch)

        cls.ptype = ProjectType.objects.create(name="General Construction")
        cls.admin = CustomUser.objects.create_superuser(
            email="tmpl_admin@example.com",
            password="Password123!",
        )

        cls.dept = Department.objects.create(name="HVAC Dept", code="HVAC-D")
        cls.desig = Designation.objects.create(department=cls.dept, name="HVAC Technician", code="HVAC-T")

    def test_apply_template_schedules_after_last_task_skips_holidays_and_guards_duplicates(self):
        # Start on Thursday 2026-03-05
        project = Project.objects.create(
            name="Template Schedule Project",
            project_type=self.ptype,
            client_name="Client",
            location="Dhaka",
            branch=self.branch,
            start_date=date(2026, 3, 5),
            completion_date=date(2026, 4, 30),
        )
        # Existing task finishes Thursday 2026-03-05
        ProjectTask.objects.create(
            project=project,
            order=1,
            activity="Initial Survey",
            planned_start=date(2026, 3, 5),
            planned_finish=date(2026, 3, 5),
            status="Not Started",
        )

        tmpl = TaskTemplate.objects.create(name="Standard Install")
        TaskTemplateItem.objects.create(template=tmpl, order=1, activity="Ducting", default_duration_days=2)
        TaskTemplateItem.objects.create(template=tmpl, order=2, activity="Testing", default_duration_days=1)

        self.client.force_login(self.admin)
        url = reverse("projects:project_apply_template", kwargs={"project_id": project.pk})

        with patch.object(Project, "recalculate_progress", autospec=True, wraps=Project.recalculate_progress) as mock_recalc:
            resp = self.client.post(url, {"template_id": tmpl.pk})
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(mock_recalc.call_count, 1)

        tasks = list(project.tasks.order_by("order"))
        self.assertEqual(len(tasks), 3)
        # Friday 2026-03-06 skipped -> Ducting starts Saturday 2026-03-07, 2 working days -> Sun 2026-03-08
        self.assertEqual(tasks[1].activity, "Ducting")
        self.assertEqual(tasks[1].planned_start, date(2026, 3, 7))
        self.assertEqual(tasks[1].planned_finish, date(2026, 3, 8))
        # Monday 2026-03-09 is Holiday -> Testing starts Tuesday 2026-03-10
        self.assertEqual(tasks[2].activity, "Testing")
        self.assertEqual(tasks[2].planned_start, date(2026, 3, 10))

        # Re-applying without force shows duplicate modal warning and does not add tasks
        resp_dup = self.client.post(url, {"template_id": tmpl.pk}, follow=True)
        self.assertEqual(resp_dup.status_code, 200)
        self.assertEqual(project.tasks.count(), 3)
        self.assertIn("Apply anyway", resp_dup.content.decode("utf-8"))

        # Re-applying with force=true appends tasks
        resp_force = self.client.post(url, {"template_id": tmpl.pk, "force": "true"})
        self.assertEqual(resp_force.status_code, 302)
        self.assertEqual(project.tasks.count(), 5)

    def test_manpower_autofill_uses_master_and_profile_designation_and_handles_no_match(self):
        project = Project.objects.create(
            name="Manpower Project",
            project_type=self.ptype,
            client_name="Client",
            location="Dhaka",
            branch=self.branch,
            start_date=date(2026, 3, 1),
            completion_date=date(2026, 4, 1),
        )
        other_project = Project.objects.create(
            name="Other Project",
            project_type=self.ptype,
            client_name="Client",
            location="Dhaka",
            branch=self.branch,
            start_date=date(2026, 3, 1),
            completion_date=date(2026, 4, 1),
        )
        target_date = date(2026, 3, 10)

        # Employee 1: master_employee.designation.name matches (case-insensitive)
        u1 = CustomUser.objects.create_user(email="mp1@example.com", password="Password123!", role="staff")
        m1 = Employee.objects.create(
            employee_number="EMP-MP-1",
            first_name="Ali",
            last_name="One",
            phone="+8801700004001",
            branch=self.branch,
            department=self.dept,
            designation=self.desig,
            joined_date=date(2026, 1, 1),
            user=u1,
            status="active",
        )
        p1 = EmployeeProfile.objects.create(
            user=u1,
            master_employee=m1,
            employee_id="EMP-MP-1",
            full_name="Ali One",
            phone="+8801700004001",
            joined_date=date(2026, 1, 1),
            branch=self.branch,
            designation="",
        )

        # Employee 2: legacy EmployeeProfile.designation matches (case-insensitive)
        u2 = CustomUser.objects.create_user(email="mp2@example.com", password="Password123!", role="staff")
        p2 = EmployeeProfile.objects.create(
            user=u2,
            employee_id="EMP-MP-2",
            full_name="Babu Two",
            phone="+8801700004002",
            joined_date=date(2026, 1, 1),
            branch=self.branch,
            designation="hvac technician",
        )

        # Employee 3: absent / expired / wrong project (must NOT be counted)
        u3 = CustomUser.objects.create_user(email="mp3@example.com", password="Password123!", role="staff")
        p3 = EmployeeProfile.objects.create(
            user=u3,
            employee_id="EMP-MP-3",
            full_name="Cyrus Three",
            phone="+8801700004003",
            joined_date=date(2026, 1, 1),
            branch=self.branch,
            designation="HVAC Technician",
        )

        Attendance.objects.create(employee=p1, project=project, date=target_date, status="on_time", is_expired=False)
        Attendance.objects.create(employee=p2, project=project, date=target_date, status="late", is_expired=False)
        Attendance.objects.create(employee=p3, project=project, date=target_date, status="absent", is_expired=False)
        Attendance.objects.create(employee=p3, project=project, date=target_date, status="on_time", is_expired=True)
        Attendance.objects.create(employee=p3, project=other_project, date=target_date, status="on_time", is_expired=False)

        dep_match = ManpowerDeployment.objects.create(
            project=project,
            date=target_date,
            trade="HVAC Technician",
            required_count=4,
            present_count=None,
        )
        dep_empty = ManpowerDeployment.objects.create(
            project=project,
            date=target_date,
            trade="Welder",
            required_count=2,
            present_count=None,
        )

        self.client.force_login(self.admin)

        resp_ok = self.client.post(reverse("projects:manpower_autofill", kwargs={"pk": dep_match.pk}))
        self.assertEqual(resp_ok.status_code, 302)
        dep_match.refresh_from_db()
        self.assertEqual(dep_match.present_count, 2)

        resp_none = self.client.post(reverse("projects:manpower_autofill", kwargs={"pk": dep_empty.pk}))
        self.assertEqual(resp_none.status_code, 302)
        dep_empty.refresh_from_db()
        self.assertIsNone(dep_empty.present_count)
        msgs = [str(m).lower() for m in get_messages(resp_none.wsgi_request)]
        self.assertTrue(any("no attendance linked to this project and trade" in m for m in msgs))
