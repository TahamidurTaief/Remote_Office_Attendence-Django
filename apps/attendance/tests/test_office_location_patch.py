from datetime import datetime, time
from decimal import Decimal
import json
import uuid
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.accounts.engine import PermissionEngine
from apps.accounts.rbac_models import (
    Action,
    DataScope,
    Module,
    Permission,
    Role,
    RolePermission,
    UserPermissionOverride,
    UserRoleAssignment,
)
from apps.attendance.models import Attendance, AttendancePolicy
from apps.attendance.reporting_service import OptimizedSchedule
from apps.attendance.schedule_utils import (
    DynamicSchedule,
    resolve_employee_holiday,
    resolve_shift_schedule_times,
)
from apps.attendance.transaction_service import (
    AttendanceTransactionError,
    AttendanceTransactionService,
)
from apps.branches.forms import BranchForm
from apps.branches.models import Branch, Holiday, OfficeSchedule
from apps.branches.views import _has_branch_action_perm
from apps.branches.utils import (
    get_cached_branches,
    haversine,
    is_within_geofence,
    resolve_employee_office,
    serialize_office_config,
    validate_coordinates,
)
from apps.employees.models import Employee, EmployeeProfile
from apps.notifications.models import AuditLog

User = get_user_model()
UTC = ZoneInfo("UTC")


class OfficeLocationPatchTests(TestCase):
    def setUp(self):
        cache.clear()
        self.branch = Branch.objects.create(
            name="Dhaka HQ",
            address="Panthapath, Dhaka",
            latitude=Decimal("23.750510"),
            longitude=Decimal("90.387060"),
            radius_meters=200,
            is_active=True,
        )
        self.other_branch = Branch.objects.create(
            name="Chittagong Branch",
            address="Agrabad, Chattogram",
            latitude=Decimal("22.326000"),
            longitude=Decimal("91.812000"),
            radius_meters=150,
            is_active=True,
        )
        AttendancePolicy.objects.update_or_create(
            branch=self.branch,
            defaults={
                "gps_required": "required",
                "photo_required": False,
                "max_gps_accuracy_meters": 100,
                "geofencing_policy": "block",
                "allow_outside_geofence": False,
            },
        )
        self.staff_user = User.objects.create_user(
            email="staff_loc@example.com",
            password="pass1234",
            role="staff",
        )
        self.emp_profile = EmployeeProfile.objects.create(
            user=self.staff_user,
            full_name="Location Staff",
            employee_id="EMP-LOC-01",
            branch=self.branch,
            joined_date=datetime(2025, 1, 1).date(),
            is_active=True,
        )

    def test_1_coordinate_and_radius_validation_rejects_malformed_and_swapped(self):
        """BranchForm rejects lat>90 (no silent swap), (0,0), incomplete pairs, non-positive radius; allows single zero."""
        bad_swapped = BranchForm(data={
            "name": "Bad Branch",
            "address": "Test",
            "latitude": "90.412500",
            "longitude": "23.810300",
            "radius_meters": "200",
            "is_active": True,
        })
        self.assertFalse(bad_swapped.is_valid())
        self.assertIn("latitude", bad_swapped.errors)

        bad_zero_pair = BranchForm(data={
            "name": "Zero Pair",
            "address": "Test",
            "latitude": "0",
            "longitude": "0",
            "radius_meters": "100",
            "is_active": True,
        })
        self.assertFalse(bad_zero_pair.is_valid())
        self.assertIn("latitude", bad_zero_pair.errors)

        bad_radius = BranchForm(data={
            "name": "Bad Radius",
            "address": "Test",
            "latitude": "23.750510",
            "longitude": "90.387060",
            "radius_meters": "0",
            "is_active": True,
        })
        self.assertFalse(bad_radius.is_valid())
        self.assertIn("radius_meters", bad_radius.errors)
        self.assertEqual(Branch.objects.count(), 2)

        good_single_zero = BranchForm(data={
            "name": "Equator Office",
            "address": "Equator",
            "latitude": "0.000000",
            "longitude": "90.000000",
            "radius_meters": "150",
            "is_active": True,
        })
        self.assertTrue(good_single_zero.is_valid(), good_single_zero.errors)
        ok, _, _, status = validate_coordinates(0.0, 90.0)
        self.assertTrue(ok)
        self.assertEqual(status, "valid")

    def test_2_known_distance_units_exact_radius_boundary_and_no_20km_cap(self):
        """Haversine returns ~111.19 m for 0.001 deg lat, handles exact radius boundary, and never caps at 20 km."""
        d_nearby = haversine(23.75051, 90.38706, 23.75151, 90.38706)
        self.assertIsNotNone(d_nearby)
        self.assertAlmostEqual(d_nearby, 111.19, delta=0.5)

        within, dist = is_within_geofence(23.75151, 90.38706, self.branch)
        self.assertTrue(within)
        self.assertAlmostEqual(dist, 111.19, delta=0.5)

        # Real unrounded float comparison (no int rounding) and exact distance == radius boundary
        within_112, _ = is_within_geofence(23.75151, 90.38706, self.branch, radius_meters=112)
        outside_111, _ = is_within_geofence(23.75151, 90.38706, self.branch, radius_meters=111)
        self.assertTrue(within_112)
        self.assertFalse(outside_111)

        with patch("apps.branches.utils.haversine", return_value=200.0):
            exact_at_boundary, dist_eq = is_within_geofence(23.75151, 90.38706, self.branch)
            self.assertTrue(exact_at_boundary)
            self.assertEqual(dist_eq, 200.0)
        with patch("apps.branches.utils.haversine", return_value=200.0001):
            just_outside, dist_gt = is_within_geofence(23.75151, 90.38706, self.branch)
            self.assertFalse(just_outside)
            self.assertGreater(dist_gt, 200.0)

        # > 20 km away (Dhaka to Chattogram ~216 km) is never capped at 20 km
        d_far = haversine(23.75051, 90.38706, 22.32600, 91.81200)
        self.assertGreater(d_far, 200000.0)

    def test_3_canonical_branch_selection_inactive_handling_and_permission_scope(self):
        """canonical_branch prefers master_employee.branch, inactive branch does not fallback, and DataScope is enforced."""
        master = Employee.objects.create(
            user=self.staff_user,
            employee_number="EMP-LOC-01",
            first_name="Location",
            last_name="Staff",
            personal_email="staff_loc@example.com",
            phone="01700000099",
            branch=self.other_branch,
            joined_date=datetime(2025, 1, 1).date(),
            status="active",
        )
        self.emp_profile.master_employee = master
        self.emp_profile.save(update_fields=["master_employee"])

        office = resolve_employee_office(self.emp_profile)
        self.assertTrue(office["is_usable"])
        self.assertEqual(office["branch_id"], self.other_branch.id)

        # Inactive canonical branch must NOT fall back to profile.branch or another active branch
        self.other_branch.is_active = False
        self.other_branch.save()
        office_inactive = resolve_employee_office(self.emp_profile)
        self.assertFalse(office_inactive["is_usable"])
        self.assertEqual(office_inactive["status"], "inactive_branch")

        # Permission scope enforcement via real RBAC roles & overrides:
        # BRANCH scope sees only own canonical branch; OWN is denied; COMPANY override sees all
        self.other_branch.is_active = True
        self.other_branch.save()
        mgr_user = User.objects.create_user(
            email="branch_mgr@example.com",
            password="pass1234",
            role="manager",
        )
        EmployeeProfile.objects.create(
            user=mgr_user,
            full_name="Branch Mgr",
            employee_id="EMP-MGR-01",
            branch=self.other_branch,
            joined_date=datetime(2025, 1, 1).date(),
            is_active=True,
        )
        mod_branches, _ = Module.objects.get_or_create(code="branches", defaults={"name": "Branches"})
        act_view, _ = Action.objects.get_or_create(code="view", defaults={"name": "View"})
        act_edit, _ = Action.objects.get_or_create(code="edit", defaults={"name": "Edit"})
        perm_view, _ = Permission.objects.get_or_create(
            codename="branches.view",
            defaults={"module": mod_branches, "action": act_view, "name": "View Branches"},
        )
        perm_edit, _ = Permission.objects.get_or_create(
            codename="branches.edit",
            defaults={"module": mod_branches, "action": act_edit, "name": "Edit Branches"},
        )
        role_branch_mgr = Role.objects.create(name="Branch Manager", code="branch_mgr_test")
        RolePermission.objects.create(role=role_branch_mgr, permission=perm_view, data_scope=DataScope.BRANCH)
        RolePermission.objects.create(role=role_branch_mgr, permission=perm_edit, data_scope=DataScope.BRANCH)
        UserRoleAssignment.objects.create(user=mgr_user, role=role_branch_mgr)

        self.client.force_login(mgr_user)
        r_list = self.client.get(reverse("branches:branch_list"))
        self.assertEqual(r_list.status_code, 200)
        self.assertContains(r_list, "Chittagong Branch")
        self.assertNotContains(r_list, "Dhaka HQ")

        r_forbidden = self.client.get(reverse("branches:branch_edit", args=[self.branch.pk]))
        self.assertEqual(r_forbidden.status_code, 403)

        # Real UserPermissionOverride: explicit revoke denies access
        ov_view = UserPermissionOverride.objects.create(
            user=mgr_user, permission=perm_view, is_granted=False
        )
        PermissionEngine.invalidate_user_cache(mgr_user)
        r_revoked = self.client.get(reverse("branches:branch_list"))
        self.assertEqual(r_revoked.status_code, 403)

        # Real UserPermissionOverride: COMPANY scope grant sees all branches
        ov_view.is_granted = True
        ov_view.data_scope = DataScope.COMPANY
        ov_view.save()
        PermissionEngine.invalidate_user_cache(mgr_user)
        r_company = self.client.get(reverse("branches:branch_list"))
        self.assertEqual(r_company.status_code, 200)
        self.assertContains(r_company, "Dhaka HQ")
        self.assertContains(r_company, "Chittagong Branch")

    def test_4_missing_config_and_geofence_policy_semantics_preserve_checkout_and_field_visit(self):
        """Strict block rejects invalid branch config; warning records exception; checkout & field_visit stay unblocked."""
        self.branch.latitude = Decimal("0.000000")
        self.branch.longitude = Decimal("0.000000")
        self.branch.save()

        now = datetime(2026, 12, 9, 4, 30, 0, tzinfo=UTC)
        with patch("django.utils.timezone.now", return_value=now), \
             patch("apps.attendance.transaction_service.notify_admins"):
            with self.assertRaises(AttendanceTransactionError) as cm:
                AttendanceTransactionService.check_in(
                    self.staff_user,
                    {
                        "latitude": 23.75051,
                        "longitude": 90.38706,
                        "accuracy": 15,
                        "submission_mode": "online",
                    },
                    validate_photo=False,
                )
            self.assertEqual(cm.exception.status_code, 400)

            # Warning policy allows check-in with explicit policy exception and is_outside_geofence=False
            policy = AttendancePolicy.objects.get(branch=self.branch)
            policy.geofencing_policy = "warning"
            policy.allow_outside_geofence = True
            policy.save()

            res_in = AttendanceTransactionService.check_in(
                self.staff_user,
                {
                    "latitude": 23.75051,
                    "longitude": 90.38706,
                    "accuracy": 15,
                    "submission_mode": "online",
                    "sync_uuid": str(uuid.uuid4()),
                },
                validate_photo=False,
            )
            att = Attendance.objects.get(pk=res_in["session_id"])
            self.assertTrue(att.is_policy_exception)
            self.assertFalse(att.is_outside_geofence)

            # Checkout and field_visit remain unblocked even with unconfigured office
            res_out = AttendanceTransactionService.check_out(
                self.staff_user,
                {
                    "session_id": att.id,
                    "latitude": 23.75051,
                    "longitude": 90.38706,
                    "accuracy": 15,
                    "submission_mode": "online",
                    "sync_uuid": str(uuid.uuid4()),
                },
                validate_photo=False,
            )
            self.assertTrue(res_out["success"])

            res_fv = AttendanceTransactionService.field_visit(
                self.staff_user,
                {
                    "latitude": 23.80000,
                    "longitude": 90.40000,
                    "accuracy": 15,
                    "visit_title": "Client Site",
                    "submission_mode": "online",
                    "sync_uuid": str(uuid.uuid4()),
                },
                validate_photo=False,
            )
            self.assertTrue(res_fv["success"])

    def test_5_cache_invalidation_audit_safe_json_and_stale_page_rejection(self):
        """Branch edit invalidates active_branches post-commit, audits change, renders safe JSON, rejects stale snapshot."""
        # Prime active_branches cache
        cached = get_cached_branches()
        self.assertGreaterEqual(len(cached), 2)
        self.assertIsNotNone(cache.get("active_branches"))

        admin_user = User.objects.create_user(
            email="admin_loc@example.com",
            password="pass1234",
            role="admin",
            is_staff=True,
        )
        mod_branches, _ = Module.objects.get_or_create(code="branches", defaults={"name": "Branches"})
        act_edit, _ = Action.objects.get_or_create(code="edit", defaults={"name": "Edit"})
        perm_edit, _ = Permission.objects.get_or_create(
            codename="branches.edit",
            defaults={"module": mod_branches, "action": act_edit, "name": "Edit Branches"},
        )
        role_admin_test, _ = Role.objects.get_or_create(name="Branch Admin Test", code="branch_admin_test")
        RolePermission.objects.get_or_create(
            role=role_admin_test, permission=perm_edit, defaults={"data_scope": DataScope.COMPANY}
        )
        UserRoleAssignment.objects.create(user=admin_user, role=role_admin_test)
        self.client.force_login(admin_user)
        with self.captureOnCommitCallbacks(execute=True):
            r_edit = self.client.post(
                reverse("branches:branch_edit", args=[self.branch.pk]),
                data={
                    "name": "Dhaka HQ",
                    "address": "Panthapath, Dhaka",
                    "latitude": "23.751000",
                    "longitude": "90.388000",
                    "radius_meters": "250",
                    "wifi_ip": "",
                    "is_active": "on",
                },
            )
        self.assertEqual(r_edit.status_code, 302)
        self.assertIsNone(cache.get("active_branches"))
        self.assertTrue(AuditLog.objects.filter(action="branch_updated", actor=admin_user).exists())

        # Staff check-in page renders structured office-config-data without hardcoded 23.8103 fallback
        self.client.force_login(self.staff_user)
        with CaptureQueriesContext(connection) as ctx:
            r_page = self.client.get(reverse("staff:check_in"))
        self.assertLessEqual(len(ctx), 27)
        self.assertEqual(r_page.status_code, 200)
        self.assertContains(r_page, "office-config-data")
        self.assertNotContains(r_page, "23.8103")

        # Stale open-page snapshot (old coords) is rejected with 409 + refreshed office_config; retry with same sync_uuid succeeds
        retry_uuid = str(uuid.uuid4())
        with self.assertRaises(AttendanceTransactionError) as cm:
            AttendanceTransactionService.check_in(
                self.staff_user,
                {
                    "latitude": 23.751000,
                    "longitude": 90.388000,
                    "accuracy": 15,
                    "submission_mode": "online",
                    "sync_uuid": retry_uuid,
                    "expected_branch_id": self.branch.id,
                    "expected_office_lat": 23.750510,
                    "expected_office_lng": 90.387060,
                    "expected_office_radius": 200,
                },
                validate_photo=False,
            )
        self.assertEqual(cm.exception.status_code, 409)
        refreshed = cm.exception.payload.get("office_config")
        self.assertIsNotNone(refreshed)
        self.assertAlmostEqual(refreshed["latitude"], 23.751, places=5)
        self.assertEqual(refreshed["radius_meters"], 250)

        with patch("apps.attendance.transaction_service.notify_admins"):
            r_retry = AttendanceTransactionService.check_in(
                self.staff_user,
                {
                    "latitude": 23.751000,
                    "longitude": 90.388000,
                    "accuracy": 15,
                    "submission_mode": "online",
                    "sync_uuid": retry_uuid,
                    "expected_branch_id": refreshed["branch_id"],
                    "expected_office_lat": refreshed["latitude"],
                    "expected_office_lng": refreshed["longitude"],
                    "expected_office_radius": refreshed["radius_meters"],
                },
                validate_photo=False,
            )
        self.assertTrue(r_retry["success"])
        self.assertEqual(Attendance.objects.filter(employee=self.emp_profile, sync_uuid=retry_uuid).count(), 1)

    def test_6_canonical_branch_schedule_and_holiday_resolution(self):
        """Schedule and holiday resolution follow canonical master_employee.branch while preserving historical snapshots."""
        OfficeSchedule.objects.update_or_create(
            branch=self.branch,
            defaults={
                "office_start_time": time(9, 0),
                "office_end_time": time(18, 0),
                "working_days": ["monday", "tuesday", "wednesday", "thursday"],
            },
        )
        OfficeSchedule.objects.update_or_create(
            branch=self.other_branch,
            defaults={
                "office_start_time": time(10, 30),
                "office_end_time": time(19, 30),
                "working_days": ["sunday", "monday", "tuesday", "wednesday", "thursday"],
            },
        )
        self.branch.refresh_from_db()
        self.other_branch.refresh_from_db()
        master = Employee.objects.create(
            user=self.staff_user,
            employee_number="EMP-LOC-SCHED",
            first_name="Location",
            last_name="Staff",
            personal_email="staff_loc@example.com",
            phone="01700000099",
            branch=self.other_branch,
            joined_date=datetime(2025, 1, 1).date(),
            status="active",
        )
        self.emp_profile.master_employee = master
        self.emp_profile.save(update_fields=["master_employee"])

        dyn = DynamicSchedule(self.emp_profile)
        opt = OptimizedSchedule(self.emp_profile)
        self.assertEqual(dyn.office_start_time, time(10, 30))
        self.assertEqual(opt.office_start_time, time(10, 30))
        self.assertIn("sunday", dyn.working_days)

        s_time, e_time, src, _ = resolve_shift_schedule_times(self.emp_profile)
        self.assertEqual((s_time, e_time, src), (time(10, 30), time(19, 30), "branch_schedule"))

        # Historical snapshot remains authoritative and is not altered
        snap_s, snap_e, snap_src, _ = resolve_shift_schedule_times(
            self.emp_profile,
            snapshot={"shift_start_time": time(8, 0), "shift_end_time": time(17, 0)},
        )
        self.assertEqual((snap_s, snap_e, snap_src), (time(8, 0), time(17, 0), "snapshot"))

        hol_date = datetime(2026, 12, 7).date()  # Monday
        Holiday.objects.create(name="Chittagong Holiday", date=hol_date, branch=self.other_branch)
        self.assertTrue(resolve_employee_holiday(self.emp_profile, hol_date, schedule=dyn))

    def test_7_role_name_bypass_removed_and_explicit_revocation_enforced(self):
        """role='admin' does not bypass RBAC or explicit revocation; superuser policy is preserved."""
        admin_user = User.objects.create_user(
            email="revoked_admin@example.com",
            password="pass1234",
            role="admin",
            is_staff=True,
        )
        mod_branches, _ = Module.objects.get_or_create(code="branches", defaults={"name": "Branches"})
        act_view, _ = Action.objects.get_or_create(code="view", defaults={"name": "View"})
        act_edit, _ = Action.objects.get_or_create(code="edit", defaults={"name": "Edit"})
        perm_view, _ = Permission.objects.get_or_create(
            codename="branches.view",
            defaults={"module": mod_branches, "action": act_view, "name": "View Branches"},
        )
        perm_edit, _ = Permission.objects.get_or_create(
            codename="branches.edit",
            defaults={"module": mod_branches, "action": act_edit, "name": "Edit Branches"},
        )
        role_admin, _ = Role.objects.get_or_create(name="Admin Test", code="admin_revoke_test")
        RolePermission.objects.get_or_create(role=role_admin, permission=perm_view, defaults={"data_scope": DataScope.COMPANY})
        RolePermission.objects.get_or_create(role=role_admin, permission=perm_edit, defaults={"data_scope": DataScope.COMPANY})
        UserRoleAssignment.objects.create(user=admin_user, role=role_admin)
        UserPermissionOverride.objects.create(user=admin_user, permission=perm_edit, is_granted=False)

        self.assertFalse(_has_branch_action_perm(admin_user, "branches.edit", "edit", required_scope=DataScope.BRANCH))
        self.client.force_login(admin_user)
        self.assertEqual(self.client.get(reverse("branches:branch_list")).status_code, 200)
        self.assertEqual(self.client.get(reverse("branches:branch_edit", args=[self.branch.pk])).status_code, 403)

        su = User.objects.create_superuser(email="su_loc@example.com", password="pass1234")
        self.assertTrue(_has_branch_action_perm(su, "branches.edit", "edit", required_scope=DataScope.BRANCH))
        self.client.force_login(su)
        self.assertEqual(self.client.get(reverse("branches:branch_edit", args=[self.branch.pk])).status_code, 200)

    def test_8_branch_audit_exception_is_logged_not_swallowed(self):
        """_audit_branch_change logs structured error when log_audit fails instead of silently swallowing."""
        su = User.objects.create_superuser(email="su_audit@example.com", password="pass1234")
        self.client.force_login(su)
        with patch("apps.branches.views.log_audit", side_effect=RuntimeError("audit db unavailable")), \
             self.assertLogs("apps.branches.views", level="ERROR") as cm, \
             self.captureOnCommitCallbacks(execute=True):
            res = self.client.post(
                reverse("branches:branch_edit", args=[self.branch.pk]),
                data={
                    "name": "Dhaka HQ",
                    "address": "Panthapath, Dhaka",
                    "latitude": "23.751000",
                    "longitude": "90.388000",
                    "radius_meters": "250",
                    "wifi_ip": "",
                    "is_active": "on",
                },
            )
        self.assertEqual(res.status_code, 302)
        self.assertTrue(any("Failed to record branch audit log" in msg for msg in cm.output))
