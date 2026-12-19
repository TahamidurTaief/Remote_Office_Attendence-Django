from datetime import date, datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse

from apps.attendance.lifecycle_service import AttendanceLifecycleService
from apps.attendance.models import Attendance, AttendancePolicy, OvertimeRequest
from apps.attendance.schedule_utils import calculate_daily_overtime
from apps.attendance.services import recalculate_session
from apps.attendance.transaction_service import AttendanceTransactionService
from apps.branches.models import Branch, OfficeSchedule
from apps.employees.models import Department, Designation, Employee, EmployeeProfile
from apps.workflow.models import WorkflowDefinition, WorkflowStep
from apps.workflow.services import record_action

User = get_user_model()
BD_TZ = ZoneInfo("Asia/Dhaka")


class DailyOvertimeAndApprovalSyncTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch = Branch.objects.create(
            name="OT Merge HQ",
            latitude=23.8103,
            longitude=90.4125,
            radius_meters=500,
        )
        cls.schedule, _ = OfficeSchedule.objects.update_or_create(
            branch=cls.branch,
            defaults={
                "office_start_time": datetime.strptime("09:00", "%H:%M").time(),
                "office_end_time": datetime.strptime("18:00", "%H:%M").time(),
                "late_after_minutes": 15,
                "early_checkout_before_minutes": 30,
                "overtime_after_minutes": 0,
                "working_days": ["saturday", "sunday", "monday", "tuesday", "wednesday", "thursday"],
            },
        )
        AttendancePolicy.objects.update_or_create(
            branch=cls.branch,
            defaults={
                "photo_required": False,
                "shift_lifecycle_enforced": False,
                "late_grace_minutes": 15,
            },
        )
        cls.dept = Department.objects.create(name="Engineering")
        cls.desig = Designation.objects.create(name="Engineer")

    def _make_employee(self, code, role="staff", reporting_manager=None, overtime_enabled=True):
        user = User.objects.create_user(email=f"{code.lower()}@example.com", password="pass", role=role)
        master = Employee.objects.create(
            user=user,
            employee_number=code,
            first_name="Test",
            last_name=code,
            department=self.dept,
            designation=self.desig,
            branch=self.branch,
            reporting_manager=reporting_manager,
            joined_date=date(2026, 1, 1),
        )
        profile = EmployeeProfile.objects.create(
            user=user,
            master_employee=master,
            employee_id=code,
            full_name=f"Test {code}",
            department="Engineering",
            phone=f"017{abs(hash(code)) % 100000000:08d}",
            branch=self.branch,
            is_active=True,
            overtime_enabled=overtime_enabled,
            joined_date=date(2026, 1, 1),
        )
        return user, master, profile

    def test_1_two_sessions_0900_1900_and_1930_2000_give_90_ot_minutes(self):
        _, _, profile = self._make_employee("OT-90")
        d = date(2026, 11, 24)  # Tuesday

        att1 = Attendance.objects.create(
            employee=profile,
            date=d,
            attendance_type="check_in",
            type="office",
            status="on_time",
            check_in_time=datetime(2026, 11, 24, 9, 0, tzinfo=BD_TZ),
            check_out_time=datetime(2026, 11, 24, 19, 0, tzinfo=BD_TZ),
        )
        att2 = Attendance.objects.create(
            employee=profile,
            date=d,
            attendance_type="check_in",
            type="office",
            status="on_time",
            check_in_time=datetime(2026, 11, 24, 19, 30, tzinfo=BD_TZ),
            check_out_time=datetime(2026, 11, 24, 20, 0, tzinfo=BD_TZ),
        )

        self.assertEqual(calculate_daily_overtime(profile, d), 90)

        recalculate_session(att2)
        att2.save()
        att1.refresh_from_db()
        att2.refresh_from_db()

        self.assertEqual(att1.overtime_minutes, 60)
        self.assertEqual(att2.overtime_minutes, 30)
        self.assertEqual(att1.overtime_minutes + att2.overtime_minutes, 90)

        # Verify overtime_after_minutes offset is counted once
        self.schedule.overtime_after_minutes = 30
        self.schedule.save()
        self.addCleanup(lambda: OfficeSchedule.objects.filter(pk=self.schedule.pk).update(overtime_after_minutes=0))
        fresh_profile = EmployeeProfile.objects.select_related(
            "branch__schedule", "master_employee__branch__schedule"
        ).get(pk=profile.pk)
        self.assertEqual(calculate_daily_overtime(fresh_profile, d), 60)

    def test_2_checkout_stores_per_session_share_of_merged_daily_ot(self):
        user, _, profile = self._make_employee("OT-CHK")
        d = date(2026, 11, 24)

        ci1 = datetime(2026, 11, 24, 9, 0, tzinfo=BD_TZ)
        co1 = datetime(2026, 11, 24, 19, 0, tzinfo=BD_TZ)
        ci2 = datetime(2026, 11, 24, 19, 30, tzinfo=BD_TZ)
        co2 = datetime(2026, 11, 24, 20, 0, tzinfo=BD_TZ)

        with patch("django.utils.timezone.now", return_value=ci1):
            AttendanceTransactionService.check_in(
                user,
                {"latitude": 23.8103, "longitude": 90.4125, "type": "office", "accuracy": 10},
                validate_photo=False,
            )
        with patch("django.utils.timezone.now", return_value=co1):
            AttendanceTransactionService.check_out(
                user,
                {"latitude": 23.8103, "longitude": 90.4125, "accuracy": 10},
                validate_photo=False,
            )

        att1 = Attendance.objects.get(employee=profile, date=d, check_in_time=ci1)
        self.assertEqual(att1.overtime_minutes, 60)
        self.assertEqual(att1.ot_status, "pending")

        with patch("django.utils.timezone.now", return_value=ci2):
            AttendanceTransactionService.check_in(
                user,
                {"latitude": 23.8103, "longitude": 90.4125, "type": "office", "accuracy": 10},
                validate_photo=False,
            )
        with patch("django.utils.timezone.now", return_value=co2):
            AttendanceTransactionService.check_out(
                user,
                {"latitude": 23.8103, "longitude": 90.4125, "accuracy": 10},
                validate_photo=False,
            )

        att1.refresh_from_db()
        att2 = Attendance.objects.get(employee=profile, date=d, check_in_time=ci2)
        self.assertEqual(att1.overtime_minutes, 60)
        self.assertEqual(att2.overtime_minutes, 30)
        self.assertEqual(att1.overtime_minutes + att2.overtime_minutes, 90)
        self.assertEqual(calculate_daily_overtime(profile, d), 90)

    def test_3_overlapping_and_cleared_checkout_recalculate_sibling_shares(self):
        _, _, profile = self._make_employee("OT-OVL")
        d = date(2026, 11, 24)

        att2 = Attendance.objects.create(
            employee=profile,
            date=d,
            attendance_type="check_in",
            type="office",
            status="on_time",
            check_in_time=datetime(2026, 11, 24, 19, 0, tzinfo=BD_TZ),
            check_out_time=datetime(2026, 11, 24, 21, 0, tzinfo=BD_TZ),
            overtime_minutes=180,
            ot_status="pending",
        )
        att1 = Attendance.objects.create(
            employee=profile,
            date=d,
            attendance_type="check_in",
            type="office",
            status="on_time",
            check_in_time=datetime(2026, 11, 24, 18, 0, tzinfo=BD_TZ),
            check_out_time=datetime(2026, 11, 24, 20, 0, tzinfo=BD_TZ),
        )

        self.assertEqual(calculate_daily_overtime(profile, d), 180)
        recalculate_session(att1)
        att1.save()
        att1.refresh_from_db()
        att2.refresh_from_db()

        self.assertEqual(att1.overtime_minutes, 120)
        self.assertEqual(att2.overtime_minutes, 60)
        self.assertEqual(att1.overtime_minutes + att2.overtime_minutes, 180)

        # Clear att1 checkout -> att2 becomes full 18:00..21:00 share (120 mins after 19:00)
        att1.check_out_time = None
        recalculate_session(att1)
        att1.save()
        att1.refresh_from_db()
        att2.refresh_from_db()
        self.assertEqual(att1.overtime_minutes, 0)
        self.assertEqual(att1.ot_status, "none")
        self.assertEqual(att2.overtime_minutes, 120)
        self.assertEqual(calculate_daily_overtime(profile, d), 120)

    def test_4_generate_ot_candidates_uses_calculate_daily_overtime(self):
        _, _, profile = self._make_employee("OT-CMD")
        d = date(2026, 11, 24)

        Attendance.objects.create(
            employee=profile,
            date=d,
            attendance_type="check_in",
            type="office",
            status="on_time",
            check_in_time=datetime(2026, 11, 24, 9, 0, tzinfo=BD_TZ),
            check_out_time=datetime(2026, 11, 24, 19, 0, tzinfo=BD_TZ),
            overtime_minutes=60,
        )
        # Intentionally stale overtime_minutes=120 on second row; command must use merged 90
        Attendance.objects.create(
            employee=profile,
            date=d,
            attendance_type="check_in",
            type="office",
            status="on_time",
            check_in_time=datetime(2026, 11, 24, 19, 30, tzinfo=BD_TZ),
            check_out_time=datetime(2026, 11, 24, 20, 0, tzinfo=BD_TZ),
            overtime_minutes=120,
        )

        call_command("generate_ot_candidates", date="2026-11-24", dry_run=True)
        self.assertEqual(OvertimeRequest.objects.filter(employee=profile, date=d).count(), 0)

        call_command("generate_ot_candidates", date="2026-11-24")
        ot_req = OvertimeRequest.objects.get(employee=profile, date=d)
        self.assertEqual(ot_req.ot_minutes, 90)
        self.assertEqual(ot_req.status, "pending")

    def test_5_overtime_request_and_workflow_signal_sync_attendance_ot_status(self):
        self.assertFalse(hasattr(AttendanceLifecycleService, "process_overtime"))

        mgr_user, mgr_master, _ = self._make_employee("OT-MGR", role="manager", overtime_enabled=False)
        _, _, profile = self._make_employee("OT-WF", reporting_manager=mgr_master)
        d = date(2026, 11, 24)

        att_morning = Attendance.objects.create(
            employee=profile,
            date=d,
            attendance_type="check_in",
            type="office",
            status="on_time",
            check_in_time=datetime(2026, 11, 24, 9, 0, tzinfo=BD_TZ),
            check_out_time=datetime(2026, 11, 24, 12, 0, tzinfo=BD_TZ),
            overtime_minutes=0,
            ot_status="none",
        )
        att_ot1 = Attendance.objects.create(
            employee=profile,
            date=d,
            attendance_type="check_in",
            type="office",
            status="on_time",
            check_in_time=datetime(2026, 11, 24, 13, 0, tzinfo=BD_TZ),
            check_out_time=datetime(2026, 11, 24, 19, 0, tzinfo=BD_TZ),
            overtime_minutes=60,
            ot_status="pending",
        )
        att_ot2 = Attendance.objects.create(
            employee=profile,
            date=d,
            attendance_type="check_in",
            type="office",
            status="on_time",
            check_in_time=datetime(2026, 11, 24, 19, 30, tzinfo=BD_TZ),
            check_out_time=datetime(2026, 11, 24, 20, 0, tzinfo=BD_TZ),
            overtime_minutes=30,
            ot_status="pending",
        )

        # Workflow-backed OvertimeRequest approval syncs both OT rows via signal
        wf_def = WorkflowDefinition.objects.create(
            name="Overtime Approval",
            code="ot_approval",
            module="attendance",
        )
        WorkflowStep.objects.create(
            workflow=wf_def,
            step_number=1,
            name="Manager Approval",
            approver_role="manager",
            approver_resolution_type="reporting_manager",
            from_status="pending",
            to_status="approved",
        )

        ot_req = OvertimeRequest.objects.create(
            employee=profile,
            date=d,
            attendance=att_ot1,
            ot_minutes=90,
            status="pending",
        )
        wf_inst = ot_req.workflow_instance
        self.assertIsNotNone(wf_inst)

        record_action(wf_inst, mgr_user, "approve", "Approved OT")
        ot_req.refresh_from_db()
        att_morning.refresh_from_db()
        att_ot1.refresh_from_db()
        att_ot2.refresh_from_db()

        self.assertEqual(ot_req.status, "approved")
        self.assertEqual(att_morning.ot_status, "none")
        self.assertEqual(att_ot1.ot_status, "approved")
        self.assertEqual(att_ot2.ot_status, "approved")

        # Direct OvertimeRequest update to rejected also syncs Attendance rows
        d2 = date(2026, 11, 23)
        att_d2 = Attendance.objects.create(
            employee=profile,
            date=d2,
            attendance_type="check_in",
            type="office",
            status="on_time",
            check_in_time=datetime(2026, 11, 23, 9, 0, tzinfo=BD_TZ),
            check_out_time=datetime(2026, 11, 23, 19, 30, tzinfo=BD_TZ),
            overtime_minutes=90,
            ot_status="pending",
        )
        ot_req2 = OvertimeRequest.objects.create(
            employee=profile,
            date=d2,
            attendance=att_d2,
            ot_minutes=90,
            status="pending",
        )
        self.client.force_login(mgr_user)
        resp = self.client.post(
            reverse("attendance:process_overtime", kwargs={"pk": ot_req2.pk}),
            {"action": "reject"},
        )
        self.assertEqual(resp.status_code, 200)
        ot_req2.refresh_from_db()
        att_d2.refresh_from_db()
        self.assertEqual(ot_req2.status, "rejected")
        self.assertEqual(att_d2.ot_status, "rejected")
