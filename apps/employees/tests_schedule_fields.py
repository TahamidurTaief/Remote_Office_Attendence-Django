import decimal
from datetime import date, time

from django.contrib.auth import get_user_model
from django.http import QueryDict
from django.test import TestCase
from django.urls import reverse

from apps.branches.models import Branch, OfficeSchedule
from apps.employees.forms import (
    CUSTOM_SHIFT_SENTINEL,
    EmployeeMasterForm,
    WEEKDAY_CHOICES,
    WizardStep2Form,
)
from apps.employees.models import Department, Designation, Employee, EmployeeStatus

User = get_user_model()


class ScheduleFormFieldsAndComponentsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch = Branch.objects.create(
            name="Main Branch",
            address="Dhaka",
            latitude=decimal.Decimal("23.810300"),
            longitude=decimal.Decimal("90.412500"),
        )
        OfficeSchedule.objects.update_or_create(
            branch=cls.branch,
            defaults={
                "office_start_time": time(9, 0),
                "office_end_time": time(18, 0),
                "working_days": ["saturday", "sunday", "monday", "tuesday", "wednesday", "thursday"],
            },
        )
        cls.dept = Department.objects.create(name="Engineering", is_global=True)
        cls.desig = Designation.objects.create(name="Developer")
        cls.admin = User.objects.create_superuser(
            email="sched_admin@example.com", password="pass", role="admin"
        )
        cls.emp = Employee.objects.create(
            employee_number="EMP-SCH-001",
            first_name="Test",
            last_name="Schedule",
            phone="01740000001",
            branch=cls.branch,
            department=cls.dept,
            designation=cls.desig,
            joined_date=date(2026, 1, 1),
            status=EmployeeStatus.ACTIVE,
            shift="",
            weekly_holiday_policy="",
        )

    def _base_step2_qd(self, **overrides):
        qd = QueryDict(mutable=True)
        data = {
            "branch": str(self.branch.pk),
            "department": str(self.dept.pk),
            "designation": str(self.desig.pk),
            "employment_type": "full_time",
            "joined_date": "2026-01-01",
            "shift": "",
        }
        data.update(overrides)
        qd.update(data)
        return qd

    def _base_master_qd(self, **overrides):
        qd = QueryDict(mutable=True)
        data = {
            "employee_number": self.emp.employee_number,
            "first_name": self.emp.first_name,
            "last_name": self.emp.last_name,
            "phone": self.emp.phone,
            "branch": str(self.branch.pk),
            "department": str(self.dept.pk),
            "designation": str(self.desig.pk),
            "joined_date": "2026-01-01",
            "employment_type": "full_time",
            "shift": "",
        }
        data.update(overrides)
        qd.update(data)
        return qd

    def test_weekly_holiday_policy_choices_normalization_blank_and_rejection(self):
        self.assertEqual(len(WEEKDAY_CHOICES), 7)

        for form_cls, builder in (
            (WizardStep2Form, self._base_step2_qd),
            (EmployeeMasterForm, self._base_master_qd),
        ):
            # Blank allowed
            f_blank = form_cls(data=builder(), instance=self.emp)
            self.assertTrue(f_blank.is_valid(), f_blank.errors)
            self.assertEqual(f_blank.cleaned_data["weekly_holiday_policy"], "")

            # Normalized aliases + dedupe
            qd_norm = builder()
            qd_norm.setlist("weekly_holiday_policy", ["fri", "Saturday", "friday"])
            f_norm = form_cls(data=qd_norm, instance=self.emp)
            self.assertTrue(f_norm.is_valid(), f_norm.errors)
            self.assertEqual(f_norm.cleaned_data["weekly_holiday_policy"], "Friday, Saturday")

            # Invalid weekday rejected
            qd_bad = builder()
            qd_bad.setlist("weekly_holiday_policy", ["Friday", "Firday"])
            f_bad = form_cls(data=qd_bad, instance=self.emp)
            self.assertFalse(f_bad.is_valid())
            self.assertIn("weekly_holiday_policy", f_bad.errors)

    def test_shift_choices_blank_preset_custom_and_invalid_rejection(self):
        for form_cls, builder in (
            (WizardStep2Form, self._base_step2_qd),
            (EmployeeMasterForm, self._base_master_qd),
        ):
            form = form_cls(instance=self.emp)
            choices = list(form.fields["shift"].choices)
            self.assertEqual(choices[0], ("", "Branch schedule follow"))
            self.assertIn((CUSTOM_SHIFT_SENTINEL, "Custom Shift..."), choices)

            # Blank (Branch schedule follow)
            f_blank = form_cls(data=builder(shift=""), instance=self.emp)
            self.assertTrue(f_blank.is_valid(), f_blank.errors)
            self.assertEqual(f_blank.cleaned_data["shift"], "")

            # Preset shift
            f_preset = form_cls(
                data=builder(shift="Night Shift (10:00 PM - 06:00 AM)"),
                instance=self.emp,
            )
            self.assertTrue(f_preset.is_valid(), f_preset.errors)
            self.assertEqual(f_preset.cleaned_data["shift"], "Night Shift (10:00 PM - 06:00 AM)")

            # Custom valid shift
            f_custom = form_cls(
                data=builder(shift="Custom Shift (10:00 AM - 07:00 PM)"),
                instance=self.emp,
            )
            self.assertTrue(f_custom.is_valid(), f_custom.errors)
            self.assertEqual(f_custom.cleaned_data["shift"], "Custom Shift (10:00 AM - 07:00 PM)")

            # Invalid shift values rejected
            for bad_shift in (CUSTOM_SHIFT_SENTINEL, "Random Shift", "9 AM", "25:00 - 26:00"):
                f_bad = form_cls(data=builder(shift=bad_shift), instance=self.emp)
                self.assertFalse(f_bad.is_valid(), f"Expected rejection for shift={bad_shift!r}")
                self.assertIn("shift", f_bad.errors)

    def test_wizard_step2_and_employee_edit_forms_render_shared_cotton_components(self):
        self.client.force_login(self.admin)

        urls = [
            reverse("employees:employee_wizard_step", kwargs={"uuid": self.emp.uuid, "step": 2}),
            reverse("employees:master_edit", kwargs={"pk": self.emp.pk}),
            reverse("employees:master_create"),
        ]
        for url in urls:
            res = self.client.get(url)
            self.assertEqual(res.status_code, 200, url)
            self.assertContains(res, "Branch schedule follow")
            self.assertContains(res, "Day Shift (09:00 AM - 06:00 PM)")
            self.assertContains(res, f'value="{CUSTOM_SHIFT_SENTINEL}"')
            self.assertContains(res, 'name="shift"')
            self.assertContains(res, 'name="weekly_holiday_policy"')
            self.assertContains(res, 'value="Friday"')
            self.assertContains(res, 'value="Saturday"')

    def test_lowercase_stored_weekly_holiday_renders_checked_boxes(self):
        self.emp.weekly_holiday_policy = "friday,saturday"
        self.emp.save(update_fields=["weekly_holiday_policy"])
        self.client.force_login(self.admin)
        res = self.client.get(reverse("employees:master_edit", kwargs={"pk": self.emp.pk}))
        self.assertEqual(res.status_code, 200)
        self.assertContains(res, 'id="id_weekly_holiday_policy_friday"')
        self.assertContains(res, "checked")
