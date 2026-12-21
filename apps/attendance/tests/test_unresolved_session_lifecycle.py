import decimal
import importlib
import io
import json
import uuid
from contextlib import redirect_stdout
from datetime import date, datetime, time, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.apps import apps as django_apps
from django.contrib.auth import get_user_model
from django.db import IntegrityError, connection, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse

from apps.attendance.models import Attendance, AttendancePolicy, ForgotCheckoutRequest
from apps.attendance.schedule_utils import (
    get_current_active_session_info,
    is_session_open_for_event,
)
from apps.attendance.transaction_service import (
    AttendanceTransactionError,
    AttendanceTransactionService,
)
from apps.branches.models import Branch, OfficeSchedule
from apps.employees.models import Employee, EmployeeProfile

User = get_user_model()
BD_TZ = ZoneInfo("Asia/Dhaka")


class UnresolvedSessionAndNightShiftTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch = Branch.objects.create(
            name="Dhaka HQ",
            latitude=decimal.Decimal("23.810300"),
            longitude=decimal.Decimal("90.412500"),
            radius_meters=200,
        )
        cls.schedule, _ = OfficeSchedule.objects.update_or_create(
            branch=cls.branch,
            defaults={
                "office_start_time": time(9, 0),
                "office_end_time": time(18, 0),
                "late_after_minutes": 15,
            },
        )
        cls.policy = AttendancePolicy.objects.create(
            branch=cls.branch,
            gps_required="required",
            max_gps_accuracy_meters=100,
            photo_required=False,
            shift_lifecycle_enforced=False,
        )

        cls.user = User.objects.create_user(
            email="day_staff@example.com",
            password="password123",
            role="staff",
        )
        cls.master = Employee.objects.create(
            user=cls.user,
            employee_number="EMP-DAY-01",
            first_name="Day",
            last_name="Staff",
            joined_date=date(2026, 10, 1),
        )
        cls.emp = EmployeeProfile.objects.create(
            user=cls.user,
            master_employee=cls.master,
            employee_id="EMP-DAY-01",
            full_name="Day Staff",
            phone="01710000001",
            branch=cls.branch,
            is_active=True,
            joined_date=date(2026, 10, 1),
        )

        cls.night_user = User.objects.create_user(
            email="night_staff@example.com",
            password="password123",
            role="staff",
        )
        cls.night_master = Employee.objects.create(
            user=cls.night_user,
            employee_number="EMP-NGT-01",
            first_name="Night",
            last_name="Staff",
            shift="Night Shift (22:00 - 06:00)",
            joined_date=date(2026, 10, 1),
        )
        cls.night_emp = EmployeeProfile.objects.create(
            user=cls.night_user,
            master_employee=cls.night_master,
            employee_id="EMP-NGT-01",
            full_name="Night Staff",
            phone="01710000002",
            branch=cls.branch,
            is_active=True,
            joined_date=date(2026, 10, 1),
        )

        cls.noshift_branch = Branch.objects.create(
            name="No Schedule Branch",
            latitude=decimal.Decimal("23.810300"),
            longitude=decimal.Decimal("90.412500"),
            radius_meters=200,
        )
        AttendancePolicy.objects.create(
            branch=cls.noshift_branch,
            gps_required="required",
            max_gps_accuracy_meters=100,
            photo_required=False,
            shift_lifecycle_enforced=False,
        )
        cls.noshift_user = User.objects.create_user(
            email="noshift@example.com",
            password="password123",
            role="staff",
        )
        cls.noshift_emp = EmployeeProfile.objects.create(
            user=cls.noshift_user,
            employee_id="EMP-NOSHF-01",
            full_name="No Shift",
            phone="01710000003",
            branch=cls.noshift_branch,
            is_active=True,
            joined_date=date(2026, 10, 1),
        )

    def test_forgot_checkout_yesterday_then_check_in_today_and_ui_surfaces(self):
        """Yesterday's open session blocks today's check-in (409) & checkout (400) and renders alert + forgot sheet."""
        yesterday_in = datetime(2026, 12, 18, 9, 5, 0, tzinfo=BD_TZ)
        today_now = datetime(2026, 12, 19, 9, 15, 0, tzinfo=BD_TZ)

        with patch("django.utils.timezone.now", return_value=yesterday_in), patch(
            "apps.attendance.transaction_service.notify_admins"
        ):
            ci_res = AttendanceTransactionService.check_in(
                self.user,
                {"latitude": 23.8103, "longitude": 90.4125, "accuracy": 20},
                validate_photo=False,
            )
            self.assertTrue(ci_res["success"])
            y_id = ci_res["session_id"]

        self.client.force_login(self.user)
        with patch("django.utils.timezone.now", return_value=today_now):
            # 1. check_in today returns 409 UNRESOLVED_PREVIOUS_SESSION
            resp_ci = self.client.post(
                reverse("attendance:check_in"),
                data={"latitude": "23.8103", "longitude": "90.4125", "accuracy": "20"},
            )
            self.assertEqual(resp_ci.status_code, 409)
            ci_payload = resp_ci.json()
            self.assertEqual(ci_payload["code"], "UNRESOLVED_PREVIOUS_SESSION")
            self.assertEqual(ci_payload["unresolved_session_id"], y_id)

            # 2. check_out today returns 400 UNRESOLVED_PREVIOUS_SESSION and does not close yesterday's session
            resp_co = self.client.post(
                reverse("attendance:check_out"),
                data={"latitude": "23.8103", "longitude": "90.4125", "accuracy": "20"},
            )
            self.assertEqual(resp_co.status_code, 400)
            co_payload = resp_co.json()
            self.assertEqual(co_payload["code"], "UNRESOLVED_PREVIOUS_SESSION")
            self.assertEqual(co_payload["unresolved_session_id"], y_id)
            self.assertIn("forgot-checkout", co_payload["error"].lower())
            self.assertIsNone(Attendance.objects.get(pk=y_id).check_out_time)

            # 3. UI surfaces show Cotton alert card + "Submit forgot checkout" button + sheet
            for url_name in ("staff:check_in", "staff:home", "staff:attendance_card"):
                page = self.client.get(reverse(url_name))
                self.assertEqual(page.status_code, 200, msg=url_name)
                self.assertContains(page, "You didn't check out on 18 Dec 2026")
                self.assertContains(page, "Submit forgot checkout")
                self.assertContains(page, f"openForgotCheckoutModal('{y_id}')")
                self.assertContains(page, 'id="forgot-checkout-bottomsheet"')

            # 4. Submitting forgot-checkout saves ForgotCheckoutRequest
            forgot_resp = self.client.post(
                reverse("attendance:submit_forgot_checkout"),
                data={
                    "attendance_id": str(y_id),
                    "check_out_time": "2026-12-18T18:00",
                    "reason": "Forgot to punch out",
                },
            )
            self.assertEqual(forgot_resp.status_code, 200)
            self.assertTrue(forgot_resp.json()["success"])
            self.assertEqual(ForgotCheckoutRequest.objects.filter(attendance_id=y_id).count(), 1)

            # 5. While pending_manager, get_current_active_session_info clears blocking unresolved & UI shows pending message without button
            info_pending = get_current_active_session_info(self.emp, now=today_now, policy=self.policy)
            self.assertIsNone(info_pending["unresolved_session"])
            self.assertEqual(info_pending["unresolved_past_count"], 0)
            self.assertEqual(info_pending["pending_forgot_checkout_session"].id, y_id)

            status_pending = self.client.get(reverse("attendance:status") + "?format=json")
            self.assertEqual(status_pending.status_code, 200)
            self.assertEqual(status_pending.json()["unresolved_past_sessions_count"], 0)

            for url_name in ("staff:check_in", "staff:home", "staff:attendance_card"):
                page = self.client.get(reverse(url_name))
                self.assertEqual(page.status_code, 200, msg=url_name)
                self.assertContains(page, "Forgot-checkout request pending approval")
                self.assertNotContains(page, "Submit forgot checkout")

            # 6. With pending_manager request, today's check-in succeeds and subsequent checkout closes today's session
            with patch("apps.attendance.transaction_service.notify_admins"):
                resp_ci_ok = self.client.post(
                    reverse("attendance:check_in"),
                    data={"latitude": "23.8103", "longitude": "90.4125", "accuracy": "20"},
                )
                self.assertEqual(resp_ci_ok.status_code, 200)
                t_id = resp_ci_ok.json()["session_id"]
                self.assertNotEqual(t_id, y_id)

                resp_co_ok = self.client.post(
                    reverse("attendance:check_out"),
                    data={"latitude": "23.8103", "longitude": "90.4125", "accuracy": "20"},
                )
                self.assertEqual(resp_co_ok.status_code, 200)
                self.assertEqual(resp_co_ok.json()["session_id"], t_id)
                self.assertIsNone(Attendance.objects.get(pk=y_id).check_out_time)

    def test_pending_hr_allows_checkin_while_rejected_or_other_unrequested_blocks(self):
        """pending_hr allows check-in & renders pending alert; rejected or second unrequested session still blocks 409."""
        d1 = datetime(2026, 12, 17, 9, 0, 0, tzinfo=BD_TZ)
        d2 = datetime(2026, 12, 18, 9, 0, 0, tzinfo=BD_TZ)
        d3 = datetime(2026, 12, 19, 9, 15, 0, tzinfo=BD_TZ)

        s1 = Attendance.objects.create(
            employee=self.emp,
            date=d1.date(),
            check_in_time=d1,
            attendance_type="check_in",
            type="office",
            status="on_time",
        )
        req = ForgotCheckoutRequest.objects.create(
            attendance=s1,
            reason="Forgot",
            check_out_time=datetime(2026, 12, 17, 18, 0, 0, tzinfo=BD_TZ),
            status="pending_hr",
        )

        # pending_hr allows check-in on d3 (and UI shows pending approval)
        self.client.force_login(self.user)
        with patch("django.utils.timezone.now", return_value=d3), patch(
            "apps.attendance.transaction_service.notify_admins"
        ):
            info = get_current_active_session_info(self.emp, now=d3, policy=self.policy)
            self.assertIsNone(info["unresolved_session"])
            self.assertEqual(info["unresolved_past_count"], 0)
            self.assertEqual(info["pending_forgot_checkout_session"].id, s1.id)

            page = self.client.get(reverse("staff:check_in"))
            self.assertContains(page, "Forgot-checkout request pending approval")
            self.assertNotContains(page, "Submit forgot checkout")

            # Add second unresolved session s2 with no request -> s2 blocks check-in (409)
            s2 = Attendance.objects.create(
                employee=self.emp,
                date=d2.date(),
                check_in_time=d2,
                attendance_type="check_in",
                type="office",
                status="on_time",
            )
            info_two = get_current_active_session_info(self.emp, now=d3, policy=self.policy)
            self.assertEqual(info_two["unresolved_session"].id, s2.id)
            self.assertEqual(info_two["unresolved_past_count"], 1)

            with self.assertRaises(AttendanceTransactionError) as cm_s2:
                AttendanceTransactionService.check_in(
                    self.user,
                    {"latitude": 23.8103, "longitude": 90.4125, "accuracy": 20},
                    validate_photo=False,
                )
            self.assertEqual(cm_s2.exception.status_code, 409)
            self.assertEqual(cm_s2.exception.payload.get("unresolved_session_id"), s2.id)

            # Remove s2 and reject s1's request -> s1 blocks again with 409
            s2.delete()
            req.status = "rejected"
            req.save(update_fields=["status"])

            info_rej = get_current_active_session_info(self.emp, now=d3, policy=self.policy)
            self.assertEqual(info_rej["unresolved_session"].id, s1.id)
            self.assertEqual(info_rej["unresolved_past_count"], 1)
            self.assertIsNone(info_rej["pending_forgot_checkout_session"])

            with self.assertRaises(AttendanceTransactionError) as cm_rej:
                AttendanceTransactionService.check_in(
                    self.user,
                    {"latitude": 23.8103, "longitude": 90.4125, "accuracy": 20},
                    validate_photo=False,
                )
            self.assertEqual(cm_rej.exception.status_code, 409)
            self.assertEqual(cm_rej.exception.payload.get("unresolved_session_id"), s1.id)

    def test_bulk_sync_unresolved_previous_session_is_non_permanent_then_syncs_when_pending(self):
        """bulk_sync returns 409 UNRESOLVED_PREVIOUS_SESSION as permanent=false, and succeeds once pending request exists."""
        yesterday_in = datetime(2026, 12, 18, 9, 5, 0, tzinfo=BD_TZ)
        today_ci = datetime(2026, 12, 19, 9, 10, 0, tzinfo=BD_TZ)
        today_co = datetime(2026, 12, 19, 17, 30, 0, tzinfo=BD_TZ)

        prev = Attendance.objects.create(
            employee=self.emp,
            date=yesterday_in.date(),
            check_in_time=yesterday_in,
            attendance_type="check_in",
            type="office",
            status="on_time",
        )

        ci_uuid = str(uuid.uuid4())
        co_uuid = str(uuid.uuid4())
        batch = {
            "items": [
                {
                    "uuid": ci_uuid,
                    "action": "check_in",
                    "payload": {
                        "latitude": 23.8103,
                        "longitude": 90.4125,
                        "accuracy": 20,
                        "client_event_time": today_ci.isoformat(),
                    },
                },
                {
                    "uuid": co_uuid,
                    "action": "check_out",
                    "depends_on_sync_uuid": ci_uuid,
                    "payload": {
                        "latitude": 23.8103,
                        "longitude": 90.4125,
                        "accuracy": 20,
                        "client_event_time": today_co.isoformat(),
                        "depends_on_sync_uuid": ci_uuid,
                    },
                },
            ]
        }

        self.client.force_login(self.user)
        with patch("django.utils.timezone.now", return_value=today_co), patch(
            "apps.attendance.transaction_service.notify_admins"
        ):
            r_blocked = self.client.post(
                reverse("attendance:bulk_sync"),
                data=json.dumps(batch),
                content_type="application/json",
            )
            self.assertEqual(r_blocked.status_code, 200)
            res_map = {r["uuid"]: r for r in r_blocked.json()["results"]}
            self.assertEqual(res_map[ci_uuid]["status"], "failed")
            self.assertFalse(res_map[ci_uuid]["permanent"])
            self.assertEqual(res_map[ci_uuid]["code"], "UNRESOLVED_PREVIOUS_SESSION")
            self.assertEqual(res_map[ci_uuid]["unresolved_session_id"], prev.id)
            self.assertEqual(res_map[co_uuid]["status"], "failed")
            self.assertTrue(res_map[co_uuid]["blocked"])
            self.assertFalse(res_map[co_uuid]["permanent"])

            # Submit forgot-checkout request -> queued batch now syncs cleanly
            ForgotCheckoutRequest.objects.create(
                attendance=prev,
                reason="Missed punch",
                check_out_time=datetime(2026, 12, 18, 18, 0, 0, tzinfo=BD_TZ),
                status="pending_manager",
            )
            r_ok = self.client.post(
                reverse("attendance:bulk_sync"),
                data=json.dumps(batch),
                content_type="application/json",
            )
            self.assertEqual(r_ok.status_code, 200)
            self.assertEqual(r_ok.json()["synced"], 2)

    def test_night_shift_2200_to_0600_checkout_at_0200_without_lifecycle_flag(self):
        """Night shift 22:00-06:00 keeps active session after midnight and allows checkout at 02:00 on all branches."""
        ci_time = datetime(2026, 12, 18, 22, 5, 0, tzinfo=BD_TZ)
        at_0200 = datetime(2026, 12, 19, 2, 0, 0, tzinfo=BD_TZ)

        with patch("django.utils.timezone.now", return_value=ci_time), patch(
            "apps.attendance.transaction_service.notify_admins"
        ):
            ci = AttendanceTransactionService.check_in(
                self.night_user,
                {"latitude": 23.8103, "longitude": 90.4125, "accuracy": 20},
                validate_photo=False,
            )
            self.assertTrue(ci["success"])

        self.client.force_login(self.night_user)
        with patch("django.utils.timezone.now", return_value=at_0200), patch(
            "apps.attendance.transaction_service.notify_admins"
        ):
            info = get_current_active_session_info(self.night_emp, now=at_0200, policy=self.policy)
            self.assertIsNotNone(info["active_session"])
            self.assertEqual(info["active_session"].id, ci["session_id"])
            self.assertIsNone(info["unresolved_session"])

            # Home & check_in surfaces show Check Out
            home_resp = self.client.get(reverse("staff:home"))
            self.assertContains(home_resp, "Check Out")
            self.assertNotContains(home_resp, "You didn&#x27;t check out on")

            # Duplicate check_in at 02:00 returns 400 "You are already checked in"
            dup_resp = self.client.post(
                reverse("attendance:check_in"),
                data={"latitude": "23.8103", "longitude": "90.4125", "accuracy": "20"},
            )
            self.assertEqual(dup_resp.status_code, 400)
            self.assertIn("already checked in", dup_resp.json()["error"].lower())

            # Checkout at 02:00 succeeds
            co_resp = self.client.post(
                reverse("attendance:check_out"),
                data={"latitude": "23.8103", "longitude": "90.4125", "accuracy": "20"},
            )
            self.assertEqual(co_resp.status_code, 200)
            self.assertTrue(co_resp.json()["success"])
            att = Attendance.objects.get(pk=ci["session_id"])
            self.assertEqual(att.check_out_time, at_0200)

    def test_missed_checkout_day_shift_then_early_0830_arrival_next_day(self):
        """Non-overnight 09:00-18:00 closes at shift_end+6h (00:00); 08:30 next-day arrival sees 409 unresolved, while overnight keeps next-shift-start."""
        day1_in = datetime(2026, 12, 18, 9, 5, 0, tzinfo=BD_TZ)
        before_cutoff = datetime(2026, 12, 18, 23, 59, 59, tzinfo=BD_TZ)
        at_cutoff = datetime(2026, 12, 19, 0, 0, 0, tzinfo=BD_TZ)
        next_0830 = datetime(2026, 12, 19, 8, 30, 0, tzinfo=BD_TZ)

        with patch("django.utils.timezone.now", return_value=day1_in), patch(
            "apps.attendance.transaction_service.notify_admins"
        ):
            ci = AttendanceTransactionService.check_in(
                self.user,
                {"latitude": 23.8103, "longitude": 90.4125, "accuracy": 20},
                validate_photo=False,
            )
            att = Attendance.objects.get(pk=ci["session_id"])

        # Within shift_end + 6h -> open; at/after 00:00 -> closed (including 08:30 AM early arrival)
        self.assertTrue(is_session_open_for_event(att, before_cutoff, employee=self.emp))
        self.assertFalse(is_session_open_for_event(att, at_cutoff, employee=self.emp))
        self.assertFalse(is_session_open_for_event(att, next_0830, employee=self.emp))

        # Custom setting override shrinks window to shift_end + 2h (20:00)
        with override_settings(ATTENDANCE_MAX_CHECKOUT_AFTER_SHIFT_HOURS=2):
            self.assertTrue(
                is_session_open_for_event(att, datetime(2026, 12, 18, 19, 59, 59, tzinfo=BD_TZ), employee=self.emp)
            )
            self.assertFalse(
                is_session_open_for_event(att, datetime(2026, 12, 18, 20, 0, 0, tzinfo=BD_TZ), employee=self.emp)
            )

        with patch("django.utils.timezone.now", return_value=next_0830):
            info = get_current_active_session_info(self.emp, now=next_0830, policy=self.policy)
            self.assertIsNone(info["active_session"])
            self.assertEqual(info["unresolved_session"].id, att.id)
            self.assertEqual(info["unresolved_past_count"], 1)

            with self.assertRaises(AttendanceTransactionError) as cm:
                AttendanceTransactionService.check_in(
                    self.user,
                    {"latitude": 23.8103, "longitude": 90.4125, "accuracy": 20},
                    validate_photo=False,
                )
            self.assertEqual(cm.exception.status_code, 409)
            self.assertEqual(cm.exception.payload.get("code"), "UNRESOLVED_PREVIOUS_SESSION")
            self.assertEqual(cm.exception.payload.get("unresolved_session_id"), att.id)

        # Also verify snapshot-backed session (shift_lifecycle_enforced=True) still cuts off at 00:00 before 08:30
        snap_att = Attendance.objects.create(
            employee=self.emp,
            date=day1_in.date(),
            check_in_time=day1_in,
            attendance_type="check_in",
            type="office",
            status="on_time",
            shift_date=day1_in.date(),
            shift_start_time=time(9, 0),
            shift_end_time=time(18, 0),
            checkout_deadline_at=datetime(2026, 12, 19, 9, 0, 0, tzinfo=BD_TZ),
        )
        self.assertTrue(is_session_open_for_event(snap_att, before_cutoff, employee=self.emp))
        self.assertFalse(is_session_open_for_event(snap_att, next_0830, employee=self.emp))

        # Overnight 22:00-06:00 keeps current logic (still open at 15:00, >6h after 06:00)
        night_att = Attendance.objects.create(
            employee=self.night_emp,
            date=day1_in.date(),
            check_in_time=datetime(2026, 12, 18, 22, 5, 0, tzinfo=BD_TZ),
            attendance_type="check_in",
            type="office",
            status="on_time",
        )
        self.assertTrue(
            is_session_open_for_event(
                night_att,
                datetime(2026, 12, 19, 15, 0, 0, tzinfo=BD_TZ),
                employee=self.night_emp,
            )
        )

    def test_normal_day_checkin_duplicate_and_checkout(self):
        """Normal day shift 09:00-18:00 blocks same-day duplicate check-in (400) and allows checkout at 17:30."""
        ci_time = datetime(2026, 12, 19, 9, 5, 0, tzinfo=BD_TZ)
        co_time = datetime(2026, 12, 19, 17, 30, 0, tzinfo=BD_TZ)

        with patch("django.utils.timezone.now", return_value=ci_time), patch(
            "apps.attendance.transaction_service.notify_admins"
        ):
            ci = AttendanceTransactionService.check_in(
                self.user,
                {"latitude": 23.8103, "longitude": 90.4125, "accuracy": 20},
                validate_photo=False,
            )
            self.assertTrue(ci["success"])

            with self.assertRaises(AttendanceTransactionError) as cm:
                AttendanceTransactionService.check_in(
                    self.user,
                    {"latitude": 23.8103, "longitude": 90.4125, "accuracy": 20},
                    validate_photo=False,
                )
            self.assertEqual(cm.exception.status_code, 400)
            self.assertIn("already checked in", str(cm.exception).lower())

        with patch("django.utils.timezone.now", return_value=co_time), patch(
            "apps.attendance.transaction_service.notify_admins"
        ):
            co = AttendanceTransactionService.check_out(
                self.user,
                {"latitude": 23.8103, "longitude": 90.4125, "accuracy": 20},
                validate_photo=False,
            )
            self.assertTrue(co["success"])

    def test_no_shift_employee_same_date_vs_next_date(self):
        """No-shift employee is checked in on same date (400) and unresolved on next date (409)."""
        d1 = datetime(2026, 12, 18, 10, 0, 0, tzinfo=BD_TZ)
        d1_later = datetime(2026, 12, 18, 16, 0, 0, tzinfo=BD_TZ)
        d2 = datetime(2026, 12, 19, 10, 0, 0, tzinfo=BD_TZ)

        with patch("django.utils.timezone.now", return_value=d1), patch(
            "apps.attendance.transaction_service.notify_admins"
        ):
            ci = AttendanceTransactionService.check_in(
                self.noshift_user,
                {"latitude": 23.8103, "longitude": 90.4125, "accuracy": 20},
                validate_photo=False,
            )

        with patch("django.utils.timezone.now", return_value=d1_later):
            with self.assertRaises(AttendanceTransactionError) as cm_400:
                AttendanceTransactionService.check_in(
                    self.noshift_user,
                    {"latitude": 23.8103, "longitude": 90.4125, "accuracy": 20},
                    validate_photo=False,
                )
            self.assertEqual(cm_400.exception.status_code, 400)

        with patch("django.utils.timezone.now", return_value=d2):
            with self.assertRaises(AttendanceTransactionError) as cm_409:
                AttendanceTransactionService.check_in(
                    self.noshift_user,
                    {"latitude": 23.8103, "longitude": 90.4125, "accuracy": 20},
                    validate_photo=False,
                )
            self.assertEqual(cm_409.exception.status_code, 409)
            self.assertEqual(cm_409.exception.payload.get("unresolved_session_id"), ci["session_id"])

    def test_multiple_open_checkins_allowed_when_pending_forgot_checkout_exists(self):
        """New open check-in row can be created while previous open session awaits forgot-checkout approval."""
        d1 = datetime(2026, 12, 18, 9, 0, 0, tzinfo=BD_TZ)
        a1 = Attendance.objects.create(
            employee=self.emp,
            date=d1.date(),
            check_in_time=d1,
            attendance_type="check_in",
            type="office",
            status="on_time",
        )
        ForgotCheckoutRequest.objects.create(
            attendance=a1,
            reason="Forgot",
            check_out_time=datetime(2026, 12, 18, 18, 0, 0, tzinfo=BD_TZ),
            status="pending_manager",
        )
        d2 = datetime(2026, 12, 19, 9, 5, 0, tzinfo=BD_TZ)
        with patch("django.utils.timezone.now", return_value=d2), patch(
            "apps.attendance.transaction_service.notify_admins"
        ):
            res = AttendanceTransactionService.check_in(
                self.user,
                {"latitude": 23.8103, "longitude": 90.4125, "accuracy": 20},
                validate_photo=False,
            )
            self.assertTrue(res["success"])
            self.assertNotEqual(res["session_id"], a1.id)
        Attendance.objects.filter(pk__in=[a1.id, res["session_id"]]).delete()

    def test_staff_home_unresolved_session_renders_direct_onclick_not_attrs(self):
        """Staff home page renders onclick=\"openForgotCheckoutModal('...\" directly on the button, not inside attrs=\"onclick."""
        yesterday_in = datetime(2026, 12, 18, 9, 5, 0, tzinfo=BD_TZ)
        today_now = datetime(2026, 12, 19, 9, 15, 0, tzinfo=BD_TZ)
        session = Attendance.objects.create(
            employee=self.emp,
            date=yesterday_in.date(),
            check_in_time=yesterday_in,
            attendance_type="check_in",
            type="office",
            status="on_time",
        )
        self.client.force_login(self.user)
        with patch("django.utils.timezone.now", return_value=today_now):
            resp = self.client.get(reverse("staff:home"))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertIn("onclick=\"openForgotCheckoutModal('", html)
        self.assertIn(f"onclick=\"openForgotCheckoutModal('{session.id}')\"", html)
        self.assertNotIn('attrs="onclick', html)

    def test_submit_forgot_checkout_post_returns_success_json(self):
        """POSTing to attendance:submit_forgot_checkout creates ForgotCheckoutRequest and returns success JSON."""
        yesterday_in = datetime(2026, 12, 18, 9, 5, 0, tzinfo=BD_TZ)
        today_now = datetime(2026, 12, 19, 9, 15, 0, tzinfo=BD_TZ)
        session = Attendance.objects.create(
            employee=self.emp,
            date=yesterday_in.date(),
            check_in_time=yesterday_in,
            attendance_type="check_in",
            type="office",
            status="on_time",
        )
        self.client.force_login(self.user)
        with patch("django.utils.timezone.now", return_value=today_now):
            resp = self.client.post(
                reverse("attendance:submit_forgot_checkout"),
                data={
                    "attendance_id": str(session.id),
                    "check_out_time": "2026-12-18T18:00",
                    "reason": "Left office without checking out",
                },
            )
        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertTrue(payload.get("success"))
        self.assertTrue(
            ForgotCheckoutRequest.objects.filter(attendance=session).exists()
        )


class MigrationDuplicateGuardTests(TransactionTestCase):
    def test_migration_logs_duplicates_prints_warning_and_skips_constraint(self):
        """Migration helper logs duplicate IDs, prints warning, preserves rows, and skips constraint."""
        branch = Branch.objects.create(
            name="Mig HQ",
            latitude=decimal.Decimal("23.810300"),
            longitude=decimal.Decimal("90.412500"),
            radius_meters=200,
        )
        user = User.objects.create_user(email="mig_staff@example.com", password="password123", role="staff")
        emp = EmployeeProfile.objects.create(
            user=user,
            employee_id="EMP-MIG-01",
            full_name="Mig Staff",
            phone="01710000099",
            branch=branch,
            is_active=True,
            joined_date=date(2026, 10, 1),
        )
        d1 = datetime(2026, 12, 18, 9, 0, 0, tzinfo=BD_TZ)
        a1 = Attendance.objects.create(
            employee=emp,
            date=d1.date(),
            check_in_time=d1,
            attendance_type="check_in",
            type="office",
            status="on_time",
        )
        mig = importlib.import_module("apps.attendance.migrations.0024_unique_open_checkin_per_employee")
        with connection.schema_editor() as editor:
            mig.remove_constraint_if_exists(django_apps, editor)
        try:
            a2 = Attendance.objects.create(
                employee=emp,
                date=d1.date() + timedelta(days=1),
                check_in_time=d1 + timedelta(days=1),
                attendance_type="check_in",
                type="office",
                status="on_time",
            )
            buf = io.StringIO()
            with self.assertLogs(mig.logger, level="WARNING") as logs, redirect_stdout(buf):
                with connection.schema_editor() as editor:
                    mig.apply_constraint_if_no_duplicates(django_apps, editor)
            self.assertIn(str(a1.id), logs.output[0])
            self.assertIn(str(a2.id), logs.output[0])
            self.assertIn("WARNING:", buf.getvalue())
            self.assertTrue(Attendance.objects.filter(pk=a1.id).exists())
            self.assertTrue(Attendance.objects.filter(pk=a2.id).exists())
            a2.delete()
            with connection.schema_editor() as editor:
                mig.apply_constraint_if_no_duplicates(django_apps, editor)
        finally:
            with connection.schema_editor() as editor:
                mig.remove_constraint_if_exists(django_apps, editor)
            a1.delete()


class CottonButtonAndAlertTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch = Branch.objects.create(
            name="Cotton Test HQ",
            latitude=decimal.Decimal("23.810300"),
            longitude=decimal.Decimal("90.412500"),
            radius_meters=200,
        )
        cls.user = User.objects.create_user(
            email="cotton_staff@example.com",
            password="password123",
            role="staff",
        )
        cls.emp = EmployeeProfile.objects.create(
            user=cls.user,
            employee_id="EMP-COTTON-01",
            full_name="Cotton Staff",
            phone="01710000088",
            branch=cls.branch,
            is_active=True,
            joined_date=date(2026, 10, 1),
        )

    def test_unresolved_session_alert_component_renders_direct_onclick_without_attrs(self):
        """Rendering unresolved-session-alert with a session emits direct onclick and no attrs=."""
        from django.template import engines
        from django_cotton.compiler_regex import CottonCompiler

        yesterday_in = datetime(2026, 12, 18, 9, 5, 0, tzinfo=BD_TZ)
        session = Attendance.objects.create(
            employee=self.emp,
            date=yesterday_in.date(),
            check_in_time=yesterday_in,
            attendance_type="check_in",
            type="office",
            status="on_time",
        )
        compiled = CottonCompiler().process(
            '<c-unresolved-session-alert :session="session" />'
        )
        html = engines["django"].from_string("{% load cotton %}" + compiled).render(
            {"session": session}
        )
        self.assertIn(f"onclick=\"openForgotCheckoutModal('{session.id}')\"", html)
        self.assertNotIn("attrs=", html)

    def test_staff_home_and_checkin_render_forgot_checkout_button_and_sheet(self):
        """Both staff home and check-in pages render the direct onclick button and forgot-checkout sheet."""
        yesterday_in = datetime(2026, 12, 18, 9, 5, 0, tzinfo=BD_TZ)
        today_now = datetime(2026, 12, 19, 9, 15, 0, tzinfo=BD_TZ)
        session = Attendance.objects.create(
            employee=self.emp,
            date=yesterday_in.date(),
            check_in_time=yesterday_in,
            attendance_type="check_in",
            type="office",
            status="on_time",
        )
        self.client.force_login(self.user)
        for url_name in ("staff:home", "staff:check_in"):
            with self.subTest(url_name=url_name):
                with patch("django.utils.timezone.now", return_value=today_now):
                    resp = self.client.get(reverse(url_name))
                self.assertEqual(resp.status_code, 200)
                html = resp.content.decode("utf-8")
                self.assertIn(f"onclick=\"openForgotCheckoutModal('{session.id}')\"", html)
                self.assertNotIn("attrs=", html)
                self.assertIn('id="forgot-checkout-att-id"', html)
                self.assertIn("open-forgot-modal", html)
                self.assertIn("window.openForgotCheckoutModal", html)

    def test_no_c_button_uses_attrs_in_any_template(self):
        """Fail if any <c-button ...> tag in templates/ still passes attrs=."""
        import re
        from django.conf import settings

        templates_dir = settings.BASE_DIR / "templates"
        c_button_re = re.compile(r"<c-button\b(?:[^\"'>]|\"[^\"]*\"|'[^']*')*>", re.DOTALL)
        offenders = []
        for path in sorted(templates_dir.rglob("*.html")):
            content = path.read_text(encoding="utf-8")
            for match in c_button_re.finditer(content):
                if re.search(r"\battrs\s*=", match.group(0)):
                    rel = path.relative_to(settings.BASE_DIR)
                    offenders.append(f"{rel}: {match.group(0)}")
        self.assertEqual(
            offenders,
            [],
            "Found c-button using reserved attrs= attribute:\n" + "\n".join(offenders),
        )
