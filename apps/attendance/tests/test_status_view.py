from datetime import date
import decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.branches.models import Branch
from apps.employees.models import Employee, EmployeeProfile

User = get_user_model()


class AttendanceStatusViewTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.unlinked_user = User.objects.create_user(
            email="unlinked_status@example.com",
            password="password123",
            role="staff",
        )

        cls.inactive_user = User.objects.create_user(
            email="inactive_status@example.com",
            password="password123",
            role="staff",
        )
        cls.inactive_master = Employee.objects.create(
            user=cls.inactive_user,
            employee_number="EMP-STAT-01",
            first_name="Inactive",
            last_name="User",
            joined_date=date(2025, 1, 1),
        )
        EmployeeProfile.objects.create(
            user=cls.inactive_user,
            master_employee=cls.inactive_master,
            employee_id="EMP-STAT-01",
            full_name="Inactive User",
            phone="01711111112",
            branch=None,
            is_active=False,
            joined_date=date(2025, 1, 1),
        )

        cls.no_branch_user = User.objects.create_user(
            email="nobranch_status@example.com",
            password="password123",
            role="staff",
        )
        cls.no_branch_master = Employee.objects.create(
            user=cls.no_branch_user,
            employee_number="EMP-STAT-02",
            first_name="NoBranch",
            last_name="User",
            joined_date=date(2025, 1, 1),
        )
        EmployeeProfile.objects.create(
            user=cls.no_branch_user,
            master_employee=cls.no_branch_master,
            employee_id="EMP-STAT-02",
            full_name="NoBranch User",
            phone="01711111113",
            branch=None,
            is_active=True,
            joined_date=date(2025, 1, 1),
        )

        cls.branch = Branch.objects.create(
            name="Chittagong Hub",
            latitude=decimal.Decimal("22.356900"),
            longitude=decimal.Decimal("91.783200"),
            radius_meters=150,
        )
        cls.branch_user = User.objects.create_user(
            email="branch_status@example.com",
            password="password123",
            role="staff",
        )
        cls.branch_master = Employee.objects.create(
            user=cls.branch_user,
            employee_number="EMP-STAT-03",
            first_name="Branch",
            last_name="User",
            joined_date=date(2025, 1, 1),
        )
        EmployeeProfile.objects.create(
            user=cls.branch_user,
            master_employee=cls.branch_master,
            employee_id="EMP-STAT-03",
            full_name="Branch User",
            phone="01711111114",
            branch=cls.branch,
            is_active=True,
            joined_date=date(2025, 1, 1),
        )

    def test_unlinked_employee_html_renders_empty_state_with_200(self):
        """Missing employee profile renders empty state with 200 and hides status panels."""
        self.client.force_login(self.unlinked_user)
        resp = self.client.get(reverse("attendance:status"), HTTP_ACCEPT="text/html")
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertIn(
            "Your account is not linked to an employee profile. Ask HR/admin to create one.",
            html,
        )
        for hidden_text in (
            "Current Status",
            "Today's Attendance Sessions",
            "Geofence &amp; Tracking",
            "Geofence & Tracking",
            "Head Office",
            "200 meters",
            "Check In Now",
        ):
            self.assertNotIn(hidden_text, html)

    def test_unlinked_employee_json_keeps_404(self):
        """Missing employee profile still returns 404 for JSON requests."""
        self.client.force_login(self.unlinked_user)
        resp = self.client.get(reverse("attendance:status") + "?format=json")
        self.assertEqual(resp.status_code, 404)

    def test_inactive_employee_html_renders_empty_state_with_200(self):
        """Inactive employee profile renders empty state with 200 and hides status panels."""
        self.client.force_login(self.inactive_user)
        resp = self.client.get(reverse("attendance:status"), HTTP_ACCEPT="text/html")
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertIn(
            "Your account is not linked to an employee profile. Ask HR/admin to create one.",
            html,
        )
        self.assertNotIn("Current Status", html)
        self.assertNotIn("Today's Attendance Sessions", html)
        self.assertNotIn("Head Office", html)
        self.assertNotIn("Check In Now", html)

    def test_inactive_employee_json_keeps_403(self):
        """Inactive employee profile still returns 403 for JSON requests."""
        self.client.force_login(self.inactive_user)
        resp = self.client.get(reverse("attendance:status") + "?format=json")
        self.assertEqual(resp.status_code, 403)

    def test_real_employee_without_branch_shows_not_assigned(self):
        """Real employee with no assigned branch sees Not assigned instead of Head Office/200."""
        self.client.force_login(self.no_branch_user)
        resp = self.client.get(reverse("attendance:status"), HTTP_ACCEPT="text/html")
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertIn("Current Status", html)
        self.assertIn("Not assigned", html)
        self.assertNotIn("Head Office", html)
        self.assertNotIn("200 meters", html)
        self.assertIn(reverse("staff:check_in"), html)

    def test_real_employee_with_branch_shows_branch_details(self):
        """Real employee with assigned branch sees branch name and radius_meters."""
        self.client.force_login(self.branch_user)
        resp = self.client.get(reverse("attendance:status"), HTTP_ACCEPT="text/html")
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertIn("Chittagong Hub", html)
        self.assertIn("150 meters", html)
