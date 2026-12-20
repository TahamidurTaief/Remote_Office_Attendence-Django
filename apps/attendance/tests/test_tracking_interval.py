from datetime import date
import decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.attendance.schedule_utils import get_effective_tracking_interval
from apps.branches.models import Branch, OfficeSchedule
from apps.employees.models import Employee, EmployeeProfile

User = get_user_model()


class EffectiveTrackingIntervalTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch_with_schedule = Branch.objects.create(
            name="Track Branch 10",
            latitude=decimal.Decimal("23.810300"),
            longitude=decimal.Decimal("90.412500"),
            radius_meters=200,
        )
        OfficeSchedule.objects.update_or_create(
            branch=cls.branch_with_schedule,
            defaults={"tracking_interval_minutes": 10},
        )

        cls.branch_zero = Branch.objects.create(
            name="Track Branch 0",
            latitude=decimal.Decimal("23.810300"),
            longitude=decimal.Decimal("90.412500"),
            radius_meters=200,
        )
        OfficeSchedule.objects.update_or_create(
            branch=cls.branch_zero,
            defaults={"tracking_interval_minutes": 0},
        )

        cls.branch_no_schedule = Branch.objects.create(
            name="Track Branch No Schedule",
            latitude=decimal.Decimal("23.810300"),
            longitude=decimal.Decimal("90.412500"),
            radius_meters=200,
        )
        OfficeSchedule.objects.filter(branch=cls.branch_no_schedule).delete()

        cls.user_emp0_branch10 = User.objects.create_user(
            email="trk_0_10@example.com",
            password="password123",
            role="staff",
        )
        cls.emp0_branch10 = EmployeeProfile.objects.create(
            user=cls.user_emp0_branch10,
            employee_id="EMP-TRK-01",
            full_name="Emp Zero Branch Ten",
            phone="01722222201",
            branch=cls.branch_with_schedule,
            tracking_interval=0,
            is_active=True,
            joined_date=date(2025, 1, 1),
        )

        cls.user_emp5_branch10 = User.objects.create_user(
            email="trk_5_10@example.com",
            password="password123",
            role="staff",
        )
        cls.emp5_branch10 = EmployeeProfile.objects.create(
            user=cls.user_emp5_branch10,
            employee_id="EMP-TRK-02",
            full_name="Emp Five Branch Ten",
            phone="01722222202",
            branch=cls.branch_with_schedule,
            tracking_interval=5,
            is_active=True,
            joined_date=date(2025, 1, 1),
        )

        cls.user_emp0_nosched = User.objects.create_user(
            email="trk_0_nosched@example.com",
            password="password123",
            role="staff",
        )
        cls.emp0_nosched = EmployeeProfile.objects.create(
            user=cls.user_emp0_nosched,
            employee_id="EMP-TRK-03",
            full_name="Emp Zero No Sched",
            phone="01722222203",
            branch=cls.branch_no_schedule,
            tracking_interval=0,
            is_active=True,
            joined_date=date(2025, 1, 1),
        )

    def test_employee_zero_uses_branch_schedule_interval(self):
        """Employee 0 + branch 10 resolves to 10."""
        self.assertEqual(get_effective_tracking_interval(self.emp0_branch10), 10)

    def test_employee_override_takes_precedence_over_branch(self):
        """Employee 5 + branch 10 resolves to 5."""
        self.assertEqual(get_effective_tracking_interval(self.emp5_branch10), 5)

    def test_employee_zero_without_schedule_returns_zero(self):
        """Employee 0 + no schedule resolves to 0."""
        self.assertEqual(get_effective_tracking_interval(self.emp0_nosched), 0)

    def test_employee_zero_with_branch_zero_returns_zero(self):
        """Branch value 0 remains disabled when employee uses branch default."""
        user = User.objects.create_user(
            email="trk_0_0@example.com",
            password="password123",
            role="staff",
        )
        emp = EmployeeProfile.objects.create(
            user=user,
            employee_id="EMP-TRK-04",
            full_name="Emp Zero Branch Zero",
            phone="01722222204",
            branch=self.branch_zero,
            tracking_interval=0,
            is_active=True,
            joined_date=date(2025, 1, 1),
        )
        self.assertEqual(get_effective_tracking_interval(emp), 0)

    def test_choice_zero_label_is_use_branch_default(self):
        """EmployeeProfile choice 0 label is 'Use branch default'."""
        self.assertEqual(dict(EmployeeProfile.TRACKING_INTERVAL_CHOICES)[0], "Use branch default")

    def test_views_use_effective_tracking_interval(self):
        """staff:attendance_card, attendance:status, and attendance:tracking_config all use branch fallback."""
        self.client.force_login(self.user_emp0_branch10)

        card_resp = self.client.get(reverse("staff:attendance_card"))
        self.assertEqual(card_resp.status_code, 200)
        self.assertIn('id="tracking-interval" value="10"', card_resp.content.decode("utf-8"))

        status_json = self.client.get(reverse("attendance:status") + "?format=json").json()
        self.assertEqual(status_json["tracking_interval"], 10)

        cfg_json = self.client.get(reverse("attendance:tracking_config")).json()
        self.assertEqual(cfg_json["interval_minutes"], 10)
        self.assertTrue(cfg_json["is_enabled"])

        # Verify employee 0 + no schedule disables tracking_config too
        self.client.force_login(self.user_emp0_nosched)
        cfg_disabled = self.client.get(reverse("attendance:tracking_config")).json()
        self.assertEqual(cfg_disabled["interval_minutes"], 0)
        self.assertFalse(cfg_disabled["is_enabled"])
