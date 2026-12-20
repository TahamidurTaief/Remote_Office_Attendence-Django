from datetime import datetime, timedelta
from decimal import Decimal
import json
import uuid
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from apps.attendance.models import (
    Attendance,
    AttendanceActivityLog,
    AttendanceLocation,
    AttendancePolicy,
)
from apps.attendance.pdf_export import format_time_with_seconds
from apps.attendance.reporting_service import format_bd_timestamp
from apps.attendance.transaction_service import (
    AttendanceTransactionError,
    AttendanceTransactionService,
)
from apps.branches.models import Branch, OfficeSchedule
from apps.employees.models import EmployeeProfile

User = get_user_model()
UTC = ZoneInfo("UTC")
BD_TZ = ZoneInfo("Asia/Dhaka")


class TimeCorrectnessPatchTests(TestCase):
    def setUp(self):
        self.branch = Branch.objects.create(
            name="Dhaka HQ",
            address="Panthapath, Dhaka",
            latitude=Decimal("23.750500"),
            longitude=Decimal("90.387070"),
            radius_meters=200,
        )
        OfficeSchedule.objects.update_or_create(
            branch=self.branch,
            defaults={
                "office_start_time": "09:00",
                "office_end_time": "18:00",
                "late_after_minutes": 15,
                "working_days": ["sunday", "monday", "tuesday", "wednesday", "thursday"],
            },
        )
        AttendancePolicy.objects.update_or_create(
            branch=self.branch,
            defaults={
                "gps_required": "required",
                "photo_required": False,
                "max_gps_accuracy_meters": 100,
            },
        )
        self.user = User.objects.create_user(
            email="staff_time_test@example.com",
            password="pass1234",
            role="staff",
        )
        self.emp = EmployeeProfile.objects.create(
            user=self.user,
            full_name="Time Test Employee",
            employee_id="EMP-TIME-01",
            branch=self.branch,
            joined_date=datetime(2025, 1, 1).date(),
            is_active=True,
        )

    def test_1_online_punch_small_skew_uses_server_time_and_preserves_evidence(self):
        """Online punch with +90s client skew uses server UTC, preserves raw client_event_time, logs Dhaka 12h AM/PM."""
        server_now = datetime(2026, 12, 9, 4, 21, 0, tzinfo=UTC)  # 10:21 AM Asia/Dhaka
        skewed_client = server_now + timedelta(seconds=90)       # 10:22:30 AM Asia/Dhaka

        with patch("django.utils.timezone.now", return_value=server_now), \
             patch("apps.attendance.transaction_service.notify_admins"):
            res = AttendanceTransactionService.check_in(
                self.user,
                {
                    "latitude": 23.75050,
                    "longitude": 90.38707,
                    "accuracy": 18,
                    "submission_mode": "online",
                    "is_offline_queued": False,
                    "client_event_time": skewed_client.isoformat(),
                    "location_captured_at": skewed_client.isoformat(),
                    "sync_uuid": str(uuid.uuid4()),
                },
                validate_photo=False,
                offline_queued=False,
            )

        self.assertTrue(res["success"])
        att = Attendance.objects.get(pk=res["session_id"])
        self.assertEqual(att.check_in_time, server_now)
        self.assertEqual(att.client_event_time, skewed_client)
        self.assertIsNone(att.synced_at)
        self.assertEqual(att.date, timezone.localdate(server_now, BD_TZ))

        log = AttendanceActivityLog.objects.filter(employee=self.emp, action="check_in").latest("id")
        self.assertIn("10:21 AM", log.description)

    @override_settings(ATTENDANCE_CLIENT_TIME_MAX_FUTURE_SKEW_SECONDS=300)
    def test_2_offline_punch_bounds_small_skew_and_rejects_excessive_future(self):
        """Offline punch bounds +120s skew to server_now (preserving raw evidence) and rejects +301s skew."""
        server_now = datetime(2026, 12, 9, 4, 30, 0, tzinfo=UTC)
        small_skew = server_now + timedelta(seconds=120)
        excessive_future = server_now + timedelta(seconds=301)

        with patch("django.utils.timezone.now", return_value=server_now), \
             patch("apps.attendance.transaction_service.notify_admins"):
            with self.assertRaises(AttendanceTransactionError) as cm:
                AttendanceTransactionService.check_in(
                    self.user,
                    {
                        "latitude": 23.75050,
                        "longitude": 90.38707,
                        "accuracy": 18,
                        "submission_mode": "offline",
                        "is_offline_queued": True,
                        "client_event_time": excessive_future.isoformat(),
                    },
                    validate_photo=False,
                    offline_queued=True,
                )
            self.assertEqual(cm.exception.status_code, 400)
            self.assertEqual(Attendance.objects.filter(employee=self.emp).count(), 0)

            res = AttendanceTransactionService.check_in(
                self.user,
                {
                    "latitude": 23.75050,
                    "longitude": 90.38707,
                    "accuracy": 18,
                    "submission_mode": "offline",
                    "is_offline_queued": True,
                    "client_event_time": small_skew.isoformat(),
                    "location_captured_at": small_skew.isoformat(),
                    "sync_uuid": str(uuid.uuid4()),
                },
                validate_photo=False,
                offline_queued=True,
            )

        self.assertTrue(res["success"])
        att = Attendance.objects.get(pk=res["session_id"])
        self.assertEqual(att.check_in_time, server_now)
        self.assertEqual(att.client_event_time, small_skew)
        self.assertEqual(att.synced_at, server_now)

    def test_3_offline_queued_retains_72h_event_time_and_retry_idempotency(self):
        """Offline queued punch retains historical event time (within 72h) and retries with same sync_uuid idempotently."""
        server_now = datetime(2026, 12, 9, 10, 0, 0, tzinfo=UTC)
        offline_ci = server_now - timedelta(hours=6)
        punch_uuid = str(uuid.uuid4())

        self.client.force_login(self.user)
        payload = {
            "items": [
                {
                    "action": "check_in",
                    "sync_uuid": punch_uuid,
                    "submission_mode": "offline",
                    "is_offline_queued": True,
                    "client_event_time": offline_ci.isoformat(),
                    "location_captured_at": offline_ci.isoformat(),
                    "latitude": 23.75050,
                    "longitude": 90.38707,
                    "accuracy": 15,
                }
            ]
        }

        with patch("django.utils.timezone.now", return_value=server_now), \
             patch("apps.attendance.transaction_service.notify_admins"):
            r1 = self.client.post(
                reverse("attendance:bulk_sync"),
                data=json.dumps(payload),
                content_type="application/json",
            )
            r2 = self.client.post(
                reverse("attendance:bulk_sync"),
                data=json.dumps(payload),
                content_type="application/json",
            )

        self.assertEqual(r1.status_code, 200)
        self.assertEqual(r2.status_code, 200)
        self.assertEqual(Attendance.objects.filter(employee=self.emp).count(), 1)
        att = Attendance.objects.get(sync_uuid=punch_uuid)
        self.assertEqual(att.check_in_time, offline_ci)
        self.assertEqual(att.client_event_time, offline_ci)
        self.assertEqual(att.synced_at, server_now)

    def test_4_overnight_midnight_checkout_preserves_date_and_utc_duration(self):
        """Check-in 10:00 PM BD and midnight-crossing checkout at 02:30 AM BD computes 4.50h and preserves check-in date."""
        ci_bd = datetime(2026, 12, 8, 22, 0, 0, tzinfo=BD_TZ)   # 16:00 UTC
        co_bd = datetime(2026, 12, 9, 2, 30, 0, tzinfo=BD_TZ)   # 20:30 UTC
        ci_uuid = str(uuid.uuid4())
        co_uuid = str(uuid.uuid4())

        with patch("django.utils.timezone.now", return_value=ci_bd.astimezone(UTC)), \
             patch("apps.attendance.transaction_service.notify_admins"):
            r_in = AttendanceTransactionService.check_in(
                self.user,
                {
                    "latitude": 23.75050,
                    "longitude": 90.38707,
                    "accuracy": 15,
                    "submission_mode": "online",
                    "client_event_time": ci_bd.isoformat(),
                    "sync_uuid": ci_uuid,
                },
                validate_photo=False,
                offline_queued=False,
            )

        with patch("django.utils.timezone.now", return_value=co_bd.astimezone(UTC)), \
             patch("apps.attendance.transaction_service.notify_admins"):
            r_out = AttendanceTransactionService.check_out(
                self.user,
                {
                    "session_id": r_in["session_id"],
                    "latitude": 23.75050,
                    "longitude": 90.38707,
                    "accuracy": 15,
                    "submission_mode": "online",
                    "client_event_time": co_bd.isoformat(),
                    "sync_uuid": co_uuid,
                },
                validate_photo=False,
                offline_queued=False,
            )

        att = Attendance.objects.get(pk=r_in["session_id"])
        self.assertEqual(att.date, ci_bd.date())
        self.assertEqual(att.total_hours, Decimal("4.50"))
        self.assertEqual(r_out["total_hours"], 4.5)

        co_log = AttendanceActivityLog.objects.filter(employee=self.emp, action="check_out").latest("id")
        self.assertIn("02:30 AM", co_log.description)

    def test_5_asia_dhaka_12h_formatting_and_query_cost(self):
        """Reports and PDF helpers format UTC datetimes in Asia/Dhaka 12-hour AM/PM and online check-in query cost stays bounded."""
        utc_morning = datetime(2026, 12, 9, 4, 21, 5, tzinfo=UTC)    # 10:21:05 AM BD
        utc_evening = datetime(2026, 12, 9, 12, 35, 9, tzinfo=UTC)   # 06:35:09 PM BD

        self.assertEqual(format_bd_timestamp(utc_morning, with_seconds=True), "10:21:05 AM")
        self.assertEqual(format_bd_timestamp(utc_evening, with_seconds=False), "06:35 PM")
        self.assertEqual(format_time_with_seconds(utc_morning), "10:21:05 AM")
        self.assertEqual(format_time_with_seconds(utc_evening), "06:35:09 PM")

        with patch("django.utils.timezone.now", return_value=utc_morning), \
             patch("apps.attendance.transaction_service.notify_admins"):
            with CaptureQueriesContext(connection) as ctx:
                AttendanceTransactionService.check_in(
                    self.user,
                    {
                        "latitude": 23.75050,
                        "longitude": 90.38707,
                        "accuracy": 15,
                        "submission_mode": "online",
                        "client_event_time": utc_morning.isoformat(),
                        "sync_uuid": str(uuid.uuid4()),
                    },
                    validate_photo=False,
                    offline_queued=False,
                )
            self.assertLessEqual(len(ctx), 27)

    def test_6_direct_online_endpoints_ignore_forged_offline_flags(self):
        """Direct online check_in, check_out, and field_visit_submit use server time despite forged offline flags."""
        server_now = datetime(2026, 12, 9, 10, 0, 0, tzinfo=UTC)
        forged_past = server_now - timedelta(hours=6)

        policy = AttendancePolicy.objects.get(branch=self.branch)
        policy.photo_required = False
        policy.save(update_fields=["photo_required"])

        self.client.force_login(self.user)
        with patch("django.utils.timezone.now", return_value=server_now), \
             patch("apps.attendance.transaction_service.notify_admins"):
            r_in = self.client.post(
                reverse("attendance:check_in"),
                data=json.dumps({
                    "latitude": 23.75050,
                    "longitude": 90.38707,
                    "accuracy": 15,
                    "submission_mode": "offline",
                    "is_offline_queued": True,
                    "client_event_time": forged_past.isoformat(),
                    "sync_uuid": str(uuid.uuid4()),
                }),
                content_type="application/json",
            )
            self.assertEqual(r_in.status_code, 200)
            att = Attendance.objects.get(pk=r_in.json()["session_id"])
            self.assertEqual(att.check_in_time, server_now)
            self.assertEqual(att.client_event_time, forged_past)
            self.assertIsNone(att.synced_at)

            r_out = self.client.post(
                reverse("attendance:check_out"),
                data=json.dumps({
                    "session_id": att.id,
                    "latitude": 23.75050,
                    "longitude": 90.38707,
                    "accuracy": 15,
                    "submission_mode": "offline",
                    "is_offline_queued": True,
                    "client_event_time": (server_now - timedelta(hours=4)).isoformat(),
                    "sync_uuid": str(uuid.uuid4()),
                }),
                content_type="application/json",
            )
            self.assertEqual(r_out.status_code, 200)
            att.refresh_from_db()
            self.assertEqual(att.check_out_time, server_now)

            r_fv = self.client.post(
                reverse("attendance:field_visit_submit"),
                data=json.dumps({
                    "latitude": 23.75050,
                    "longitude": 90.38707,
                    "accuracy": 15,
                    "visit_title": "Forged Offline Visit",
                    "submission_mode": "offline",
                    "is_offline_queued": True,
                    "client_event_time": (server_now - timedelta(hours=3)).isoformat(),
                    "sync_uuid": str(uuid.uuid4()),
                }),
                content_type="application/json",
            )
            self.assertEqual(r_fv.status_code, 200)
            fv = Attendance.objects.get(pk=r_fv.json()["session_id"])
            self.assertEqual(fv.check_in_time, server_now)
            self.assertIsNone(fv.synced_at)
