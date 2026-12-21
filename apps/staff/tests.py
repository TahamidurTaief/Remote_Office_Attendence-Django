from datetime import date, datetime, timedelta
from decimal import Decimal
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from apps.attendance.models import Attendance
from apps.branches.models import Branch
from apps.employees.models import EmployeeProfile
from apps.expense.models import Expense
from apps.leave.models import LeaveBalance, LeaveType
from apps.notifications.models import Notification
from apps.projects.models import Project, ProjectTask

User = get_user_model()
BD_TZ = ZoneInfo("Asia/Dhaka")


class StaffHomeRealDataTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch = Branch.objects.create(
            name="Chattogram Hub",
            latitude=Decimal("22.356900"),
            longitude=Decimal("91.783200"),
            radius_meters=200,
        )
        cls.user = User.objects.create_user(
            email="new_staff@example.com",
            password="password123",
            role="staff",
        )
        cls.employee = EmployeeProfile.objects.create(
            user=cls.user,
            employee_id="EMP-STAFF-001",
            full_name="Amina Khatun",
            phone="01720000001",
            branch=cls.branch,
            is_active=True,
            joined_date=date(2026, 10, 1),
        )

    def setUp(self):
        cache.clear()
        self.client.force_login(self.user)

    def test_new_employee_with_no_data_sees_zeros_and_no_demo_text(self):
        """New employee with no data sees 0 tasks, ৳0 expenses, 0d days, no badge, and no demo text."""
        now_dt = datetime(2026, 12, 21, 14, 30, 0, tzinfo=BD_TZ)
        with patch("django.utils.timezone.now", return_value=now_dt):
            resp = self.client.get(reverse("staff:home"))

        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")

        self.assertEqual(resp.context["pending_tasks_count"], 0)
        self.assertEqual(resp.context["total_expenses"], 0)
        self.assertEqual(resp.context["month_days_count"], 0)
        self.assertEqual(resp.context["total_leave_left"], "0")
        self.assertEqual(resp.context["unread_notifications"], 0)

        self.assertIn("৳0", html)
        self.assertIn("0d", html)
        self.assertIn("No tasks due today", html)
        self.assertIn("Good afternoon, Amina Khatun", html)
        self.assertIn("Chattogram Hub", html)

        # Ensure all fake/demo strings and admin-only export link are gone
        self.assertNotIn("Client Meeting at ABC Ltd.", html)
        self.assertNotIn("Site Inspection Report", html)
        self.assertNotIn("Dhaka Head Office", html)
        self.assertNotIn("Rahim", html)
        self.assertNotIn("Synced just now", html)
        self.assertNotIn("/admin-panel/attendance/export/", html)
        self.assertNotIn("min-w-[17px] h-[17px] px-1 rounded-full bg-[#EF4444]", html)

    def test_home_computes_real_expenses_tasks_leave_and_notifications(self):
        """home() aggregates this month's expenses, real tasks, paid positive leave, and unread notifications."""
        now_dt = datetime(2026, 12, 21, 10, 0, 0, tzinfo=BD_TZ)
        today = now_dt.date()

        # Leave: paid 4.5d positive, paid -2d negative (ignored), unpaid 10d (ignored)
        paid_lt = LeaveType.objects.create(
            name="Annual Paid", default_days_per_year=0, deduction_percent=Decimal("0.00")
        )
        neg_lt = LeaveType.objects.create(
            name="Sick Paid", default_days_per_year=0, deduction_percent=Decimal("0.00")
        )
        unpaid_lt = LeaveType.objects.create(
            name="Unpaid Leave", default_days_per_year=10, deduction_percent=Decimal("100.00")
        )
        LeaveBalance.objects.create(
            employee=self.employee, leave_type=paid_lt, year=today.year,
            total_days=Decimal("10.00"), used_days=Decimal("5.50"),
        )
        LeaveBalance.objects.create(
            employee=self.employee, leave_type=neg_lt, year=today.year,
            total_days=Decimal("2.00"), used_days=Decimal("4.00"),
        )
        LeaveBalance.objects.create(
            employee=self.employee, leave_type=unpaid_lt, year=today.year,
            total_days=Decimal("10.00"), used_days=Decimal("0.00"),
        )

        # Expenses: 1 this month (500), 1 last month (9000 - must NOT be included)
        e_curr = Expense.objects.create(
            employee=self.employee, amount=Decimal("500.00"), description="Taxi"
        )
        e_prev = Expense.objects.create(
            employee=self.employee, amount=Decimal("9000.00"), description="Old Hotel"
        )
        Expense.objects.filter(pk=e_curr.pk).update(requested_at=now_dt)
        Expense.objects.filter(pk=e_prev.pk).update(requested_at=now_dt - timedelta(days=30))

        # Tasks: 1 completed, 4 due today/overdue (only 3 shown), 1 future
        ProjectTask.objects.create(
            project=None, order=1, activity="Completed Task",
            responsible_person=self.employee, status="Completed", planned_finish=today,
        )
        for i in range(4):
            ProjectTask.objects.create(
                project=None, order=i + 2, activity=f"Due Task {i + 1}",
                responsible_person=self.employee, status="In Progress", planned_finish=today,
            )
        ProjectTask.objects.create(
            project=None, order=6, activity="Future Task",
            responsible_person=self.employee, status="Not Started", planned_finish=today + timedelta(days=5),
        )

        # Attendance: 1 check-in this month
        Attendance.objects.create(
            employee=self.employee, date=today, check_in_time=now_dt,
            attendance_type="check_in", type="office", status="on_time",
        )

        # Unread notification
        Notification.objects.create(
            recipient=self.user, title="Test Alert", message="Hello", is_read=False
        )

        with patch("django.utils.timezone.now", return_value=now_dt):
            resp = self.client.get(reverse("staff:home"))

        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")

        self.assertEqual(resp.context["total_leave_left"], "4.5")
        self.assertEqual(resp.context["total_expenses"], 500)
        self.assertEqual(resp.context["month_days_count"], 1)
        self.assertEqual(resp.context["completed_tasks_count"], 1)
        self.assertEqual(resp.context["total_tasks_count"], 6)
        self.assertEqual(resp.context["pending_tasks_count"], 5)
        self.assertEqual(len(resp.context["pending_tasks"]), 3)
        self.assertEqual(resp.context["unread_notifications"], 1)

        self.assertIn("4.5d", html)
        self.assertIn("৳500", html)
        self.assertIn("1 of 6 tasks completed", html)
        self.assertIn("Due Task 1", html)
        self.assertIn("min-w-[17px] h-[17px] px-1 rounded-full bg-[#EF4444]", html)
