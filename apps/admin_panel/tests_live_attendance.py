from datetime import date, timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.accounts.engine import PermissionEngine
from apps.accounts.rbac_models import (
    Action,
    DataScope,
    Module,
    Permission,
    Role,
    RolePermission,
    UserRoleAssignment,
)
from apps.attendance.models import Attendance, AttendanceLocation
from apps.branches.models import Branch, Holiday, OfficeSchedule
from apps.employees.models import EmployeeProfile
from apps.leave.models import LeaveRequest, LeaveType

User = get_user_model()
ALL_WORKING_DAYS = [
    "saturday",
    "sunday",
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
]


class AdminLiveAttendanceBoardTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch_a = Branch.objects.create(
            name="Admin Live Branch A",
            latitude=Decimal("23.810300"),
            longitude=Decimal("90.412500"),
            radius_meters=200,
        )
        OfficeSchedule.objects.update_or_create(
            branch=cls.branch_a,
            defaults={"working_days": ALL_WORKING_DAYS},
        )
        cls.branch_b = Branch.objects.create(
            name="Admin Live Branch B",
            latitude=Decimal("22.356900"),
            longitude=Decimal("91.783200"),
            radius_meters=200,
        )
        OfficeSchedule.objects.update_or_create(
            branch=cls.branch_b,
            defaults={"working_days": ALL_WORKING_DAYS},
        )

        mod_att, _ = Module.objects.get_or_create(code="attendance", defaults={"name": "Attendance"})
        act_view, _ = Action.objects.get_or_create(code="view", defaults={"name": "View"})
        cls.perm_att, _ = Permission.objects.get_or_create(
            codename="attendance.view",
            defaults={"module": mod_att, "action": act_view, "name": "View Attendance"},
        )

        cls.leave_type, _ = LeaveType.objects.get_or_create(
            name="Casual Live Test",
            defaults={"default_days_per_year": 10, "category": "casual"},
        )

        # Admin / superuser with NO employee profile
        cls.admin_no_emp = User.objects.create_superuser(
            email="super_noemp_live@example.com",
            password="password123",
        )

        # Unprivileged staff user (no attendance.view permission)
        cls.unprivileged_user = User.objects.create_user(
            email="unpriv_live@example.com",
            password="password123",
            role="staff",
        )

        # Branch-scoped manager with attendance.view
        cls.mgr_user = User.objects.create_user(
            email="mgr_live@example.com",
            password="password123",
            role="manager",
        )
        cls.mgr_prof = EmployeeProfile.objects.create(
            user=cls.mgr_user,
            employee_id="EMP-ALIVE-MGR",
            full_name="Manager Live",
            phone="01750000001",
            branch=cls.branch_a,
            is_active=True,
            joined_date=date(2025, 1, 1),
        )
        role_branch = Role.objects.create(code="live_board_branch", name="Live Board Branch")
        RolePermission.objects.create(role=role_branch, permission=cls.perm_att, data_scope=DataScope.BRANCH)
        UserRoleAssignment.objects.create(user=cls.mgr_user, role=role_branch)

        # Employees in Branch A and Branch B
        cls.emp_a_user = User.objects.create_user(email="emp_a_live@example.com", password="password123", role="staff")
        cls.emp_a = EmployeeProfile.objects.create(
            user=cls.emp_a_user,
            employee_id="EMP-ALIVE-01",
            full_name="Alice Board",
            phone="01750000002",
            branch=cls.branch_a,
            is_active=True,
            joined_date=date(2025, 1, 1),
        )

        cls.emp_b_user = User.objects.create_user(email="emp_b_live@example.com", password="password123", role="staff")
        cls.emp_b = EmployeeProfile.objects.create(
            user=cls.emp_b_user,
            employee_id="EMP-ALIVE-02",
            full_name="Bob Board",
            phone="01750000003",
            branch=cls.branch_b,
            is_active=True,
            joined_date=date(2025, 1, 1),
        )

        for u in (cls.admin_no_emp, cls.unprivileged_user, cls.mgr_user, cls.emp_a_user, cls.emp_b_user):
            PermissionEngine.invalidate_user_cache(u)

    def test_admin_without_employee_profile_gets_200_and_sees_board(self):
        """Admin without an employee profile gets 200 on admin_panel:live_attendance."""
        now = timezone.now()
        today = timezone.localdate()

        # Alice checked in inside Branch A geofence
        att_a = Attendance.objects.create(
            employee=self.emp_a,
            date=today,
            attendance_type="check_in",
            check_in_time=now - timedelta(hours=1),
            is_expired=False,
        )
        AttendanceLocation.objects.create(
            attendance=att_a,
            event="check_in",
            latitude=Decimal("23.810350"),
            longitude=Decimal("90.412550"),
            address="Inside Branch A",
            timestamp=now - timedelta(minutes=15),
        )

        # Bob checked out in Branch B
        Attendance.objects.create(
            employee=self.emp_b,
            date=today,
            attendance_type="check_in",
            check_in_time=now - timedelta(hours=5),
            check_out_time=now - timedelta(hours=1),
            total_hours=Decimal("4.00"),
            is_expired=False,
        )

        self.client.force_login(self.admin_no_emp)
        url = reverse("admin_panel:live_attendance")
        self.assertEqual(url, "/admin-panel/attendance/live/")

        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertIn("Live Attendance Board", html)
        self.assertIn("Checked In Now", html)
        self.assertIn("Checked Out", html)
        self.assertIn("Missed Checkout", html)
        self.assertIn("Off Today / On Leave", html)
        self.assertIn("Not Yet In", html)
        self.assertIn("Alice Board", html)
        self.assertIn("Bob Board", html)
        self.assertIn("Admin Live Branch A", html)
        self.assertIn("Inside Geofence", html)
        self.assertIn(reverse("attendance:live_locations"), html)
        self.assertIn("window.location.reload()", html)
        self.assertIn(f'href="{url}"', html)
        self.assertNotIn('href="/attendance/status/"', html)

        # live-locations JSON includes geofence flag
        loc_resp = self.client.get(reverse("attendance:live_locations"))
        self.assertEqual(loc_resp.status_code, 200)
        emps = loc_resp.json()["employees"]
        self.assertEqual(len(emps), 1)
        self.assertEqual(emps[0]["employee_id"], "EMP-ALIVE-01")
        self.assertTrue(emps[0]["is_within_geofence"])

    def test_user_without_permission_gets_403(self):
        """User lacking attendance.view permission gets 403 on live_attendance."""
        self.client.force_login(self.unprivileged_user)
        resp = self.client.get(reverse("admin_panel:live_attendance"))
        self.assertEqual(resp.status_code, 403)

    def test_branch_scoped_manager_only_sees_own_branch(self):
        """Manager with BRANCH scope sees Branch A employees, not Branch B."""
        self.client.force_login(self.mgr_user)
        resp = self.client.get(reverse("admin_panel:live_attendance"))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertIn("Alice Board", html)
        self.assertNotIn("Bob Board", html)

    def test_stale_open_session_from_3_days_ago_is_missed_checkout(self):
        """Open session from 3 days ago is classified as Missed checkout, not Checked in."""
        now = timezone.now()
        three_days_ago = timezone.localdate() - timedelta(days=3)

        Attendance.objects.create(
            employee=self.emp_a,
            date=three_days_ago,
            attendance_type="check_in",
            check_in_time=now - timedelta(days=3),
            check_out_time=None,
            is_expired=False,
        )

        self.client.force_login(self.admin_no_emp)
        resp = self.client.get(reverse("admin_panel:live_attendance"))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["checked_in_count"], 0)
        self.assertEqual(resp.context["missed_checkout_count"], 1)

        html = resp.content.decode("utf-8")
        self.assertIn("Missed checkout", html)
        self.assertNotIn("72.00 hrs", html)

    def test_employee_on_approved_leave_or_holiday_is_off_today_on_leave(self):
        """Employee on approved leave or holiday gets Off today / On leave status."""
        today = timezone.localdate()
        LeaveRequest.objects.create(
            employee=self.emp_a,
            leave_type=self.leave_type,
            start_date=today,
            end_date=today,
            number_of_days=Decimal("1.0"),
            reason="Personal",
            status="approved",
        )
        Holiday.objects.create(
            branch=self.branch_b,
            name="Branch B Holiday",
            date=today,
        )

        self.client.force_login(self.admin_no_emp)
        resp = self.client.get(reverse("admin_panel:live_attendance"))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context["off_today_count"], 2)
        self.assertEqual(resp.context["not_yet_in_count"], 1)  # mgr_prof only

        html = resp.content.decode("utf-8")
        self.assertIn("On leave", html)
        self.assertIn("Off today / On leave", html)

    def test_queries_stay_bounded_as_employee_count_grows(self):
        """Query count does not grow linearly with employee count."""
        now = timezone.now()
        today = timezone.localdate()
        Attendance.objects.create(
            employee=self.emp_a,
            date=today,
            attendance_type="check_in",
            check_in_time=now - timedelta(hours=1),
            is_expired=False,
        )

        self.client.force_login(self.admin_no_emp)
        url = reverse("admin_panel:live_attendance")

        with CaptureQueriesContext(connection) as ctx_small:
            resp_small = self.client.get(url)
        self.assertEqual(resp_small.status_code, 200)

        # Add 10 more employees with mixed sessions, leaves, and locations
        for idx in range(10):
            u = User.objects.create_user(
                email=f"scale_live_{idx}@example.com",
                password="password123",
                role="staff",
            )
            emp = EmployeeProfile.objects.create(
                user=u,
                employee_id=f"EMP-SCL-{idx:02d}",
                full_name=f"Scale Emp {idx}",
                phone=f"017600000{idx:02d}",
                branch=self.branch_a if idx % 2 == 0 else self.branch_b,
                is_active=True,
                joined_date=date(2025, 1, 1),
            )
            if idx % 3 == 0:
                att = Attendance.objects.create(
                    employee=emp,
                    date=today,
                    attendance_type="check_in",
                    check_in_time=now - timedelta(minutes=30),
                    is_expired=False,
                )
                AttendanceLocation.objects.create(
                    attendance=att,
                    event="check_in",
                    latitude=Decimal("23.810310"),
                    longitude=Decimal("90.412510"),
                    address="Scale Loc",
                    timestamp=now - timedelta(minutes=10),
                )
            elif idx % 3 == 1:
                LeaveRequest.objects.create(
                    employee=emp,
                    leave_type=self.leave_type,
                    start_date=today,
                    end_date=today,
                    number_of_days=Decimal("1.0"),
                    reason="Scale Leave",
                    status="approved",
                )

        with CaptureQueriesContext(connection) as ctx_large:
            resp_large = self.client.get(url)
        self.assertEqual(resp_large.status_code, 200)
        self.assertLessEqual(len(ctx_large), len(ctx_small))
