import os
import json
from datetime import date

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.branches.models import Branch
from apps.employees.models import Department, Designation, Employee, EmployeeProfile

User = get_user_model()


class OfflineResilienceAndSettingsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch = Branch.objects.create(name="Offline HQ", latitude=23.81, longitude=90.41, radius_meters=500)
        cls.dept = Department.objects.create(name="Field")
        cls.desig = Designation.objects.create(name="Tech")
        cls.user = User.objects.create_user(email="offline_staff@example.com", password="pass", role="staff")
        cls.master = Employee.objects.create(
            user=cls.user,
            employee_number="OFF-01",
            first_name="Offline",
            last_name="Staff",
            department=cls.dept,
            designation=cls.desig,
            branch=cls.branch,
            joined_date=date(2026, 1, 1),
        )
        cls.profile = EmployeeProfile.objects.create(
            user=cls.user,
            master_employee=cls.master,
            employee_id="OFF-01",
            full_name="Offline Staff",
            department="Field",
            phone="01711112233",
            branch=cls.branch,
            is_active=True,
            joined_date=date(2026, 1, 1),
        )

    def test_1_data_upload_max_memory_size_is_10mb(self):
        self.assertEqual(settings.DATA_UPLOAD_MAX_MEMORY_SIZE, 10 * 1024 * 1024)

    def test_2_sync_engine_chunking_413_retry_and_auth_banner(self):
        sync_path = os.path.join(settings.BASE_DIR, "static", "js", "offline", "sync_engine.js")
        with open(sync_path, encoding="utf-8") as fh:
            src = fh.read()

        self.assertIn("SYNC_CHUNK_SIZE = 5", src)
        self.assertIn("response.status === 413 || response.status === 400", src)
        self.assertIn("sendBatch([singleItem])", src)
        self.assertIn("response.redirected && response.url && response.url.includes('/login')", src)
        self.assertIn("!contentType.includes('application/json')", src)
        self.assertIn("showSyncAuthBanner", src)

    def test_3_sw_caches_staff_shell_network_first_and_never_attendance(self):
        sw_path = os.path.join(settings.BASE_DIR, "static", "js", "sw.js")
        with open(sw_path, encoding="utf-8") as fh:
            src = fh.read()

        self.assertIn("fieldtrack-static-v8", src)
        self.assertIn("'/staff/home/'", src)
        self.assertIn("'/staff/check-in/'", src)
        self.assertIn("url.pathname.startsWith('/attendance/')", src)
        self.assertLess(src.index("OFFLINE_SHELL_PAGES.includes(url.pathname)"), src.index("url.pathname.startsWith('/attendance/')"))

    def test_4_staff_home_renders_cotton_pending_badge_and_sync_auth_banner(self):
        self.client.force_login(self.user)
        resp = self.client.get(reverse("staff:home"))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertIn('id="pending-sync-badge"', html)
        self.assertIn('id="pending-sync-count"', html)
        self.assertIn('id="sync-auth-banner"', html)
        self.assertIn("Please log in again to sync", html)

    def test_5_checkin_and_attendance_card_abort_15s_and_offline_fallback(self):
        self.client.force_login(self.user)
        ci_html = self.client.get(reverse("staff:check_in")).content.decode("utf-8")
        self.assertIn("new AbortController()", ci_html)
        self.assertIn("15000", ci_html)
        self.assertIn("queueCheckInOffline(", ci_html)
        self.assertIn("queueCheckOutOffline(", ci_html)

        card_path = os.path.join(settings.BASE_DIR, "templates", "staff", "partials", "attendance_card.html")
        with open(card_path, encoding="utf-8") as fh:
            card_src = fh.read()
        self.assertIn("new AbortController()", card_src)
        self.assertIn("15000", card_src)
        self.assertIn("queueCardCheckoutOffline(", card_src)
        self.assertNotIn("alert(", card_src)

    def test_6_bulk_sync_accepts_large_payload_over_2_5mb(self):
        self.client.force_login(self.user)
        # >3MB JSON payload containing empty/no-op invalid items rejected gracefully rather than RequestDataTooBig
        pad = "x" * (3 * 1024 * 1024)
        body = json.dumps({"items": [{"uuid": "00000000-0000-0000-0000-000000000001", "action": "unknown", "payload": {"pad": pad}}]})
        self.assertGreater(len(body), 2_500_000)
        resp = self.client.post(reverse("attendance:bulk_sync"), data=body, content_type="application/json")
        self.assertEqual(resp.status_code, 200)
