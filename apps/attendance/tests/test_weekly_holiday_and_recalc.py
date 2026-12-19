import decimal
import importlib
import io
from contextlib import redirect_stdout
from datetime import date, datetime, time, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

from django.apps import apps as django_apps
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.http import QueryDict
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.attendance.models import Attendance, AttendancePolicy
from apps.attendance.schedule_utils import (
    is_employee_holiday,
    logger as schedule_logger,
    parse_weekly_holiday_policy,
)
from apps.attendance.transaction_service import AttendanceTransactionService
from apps.branches.models import Branch, OfficeSchedule
from apps.employees.forms import EmployeeMasterForm, WizardStep2Form
from apps.employees.models import Department, Designation, Employee, EmployeeProfile, EmployeeStatus

User = get_user_model()
BD_TZ = ZoneInfo("Asia/Dhaka")


class WeeklyHolidayPolicyAndRecalcTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch = Branch.objects.create(
            name="Sat Working HQ",
            latitude=decimal.Decimal("23.810300"),
            longitude=decimal.Decimal("90.412500"),
            radius_meters=200,
        )
        OfficeSchedule.objects.update_or_create(
            branch=cls.branch,
            defaults={
                "office_start_time": time(9, 0),
                "office_end_time": time(18, 0),
                "late_after_minutes": 15,
                "working_days": ["saturday", "sunday", "monday", "tuesday", "wednesday", "thursday"],
            },
        )
        AttendancePolicy.objects.create(
            branch=cls.branch,
            gps_required="required",
            max_gps_accuracy_meters=100,
            photo_required=False,
        )
        cls.dept = Department.objects.create(name="Eng", is_global=True)
        cls.desig = Designation.objects.create(name="Engineer")
        cls.user = User.objects.create_user(email="sat_staff@example.com", password="pass", role="staff")
        cls.master = Employee.objects.create(
            user=cls.user,
            employee_number="EMP-SAT-01",
            first_name="Sat",
            last_name="Worker",
            phone="01720000001",
            branch=cls.branch,
            department=cls.dept,
            designation=cls.desig,
            joined_date=date(2026, 10, 1),
            status=EmployeeStatus.ACTIVE,
        )
        cls.prof = EmployeeProfile.objects.create(
            user=cls.user,
            master_employee=cls.master,
            employee_id="EMP-SAT-01",
            full_name="Sat Worker",
            phone="01720000001",
            branch=cls.branch,
            is_active=True,
            joined_date=date(2026, 10, 1),
        )

    def test_1_model_default_empty_and_data_migration_clears_legacy_default(self):
        """Employee.weekly_holiday_policy defaults to '' and migration 0037 clears exact 'Friday, Saturday'."""
        self.assertEqual(self.master.weekly_holiday_policy, "")

        # Simulate legacy rows before migration 0037
        u2 = User.objects.create_user(email="mig_emp1@example.com", password="pass", role="staff")
        e_legacy = Employee.objects.create(
            user=u2,
            employee_number="EMP-MIG-L1",
            first_name="Legacy",
            last_name="One",
            phone="01720000002",
            branch=self.branch,
            weekly_holiday_policy="Friday, Saturday",
        )
        u3 = User.objects.create_user(email="mig_emp2@example.com", password="pass", role="staff")
        e_custom = Employee.objects.create(
            user=u3,
            employee_number="EMP-MIG-L2",
            first_name="Custom",
            last_name="Two",
            phone="01720000003",
            branch=self.branch,
            weekly_holiday_policy="Sunday",
        )

        mig = importlib.import_module("apps.employees.migrations.0037_clear_default_weekly_holiday_policy")
        buf = io.StringIO()
        with redirect_stdout(buf):
            mig.clear_default_weekly_holiday_policy(django_apps, None)

        e_legacy.refresh_from_db()
        e_custom.refresh_from_db()
        self.assertEqual(e_legacy.weekly_holiday_policy, "")
        self.assertEqual(e_custom.weekly_holiday_policy, "Sunday")
        self.assertIn("1", buf.getvalue())

    def test_2_tolerant_parsing_and_unknown_word_warning(self):
        """parse_weekly_holiday_policy accepts 'fri', 'Fri', 'friday', full names, and logs warning on unknowns."""
        with self.assertLogs(schedule_logger, level="WARNING") as logs:
            parsed = parse_weekly_holiday_policy("fri, Fri, friday, Saturday, bogusday")
        self.assertEqual(parsed, ["friday", "saturday"])
        self.assertIn("bogusday", logs.output[0])

        self.master.weekly_holiday_policy = "fri, bogus"
        self.master.save(update_fields=["weekly_holiday_policy"])
        # 2026-12-18 is Friday, 2026-12-19 is Saturday
        with self.assertLogs(schedule_logger, level="WARNING"):
            self.assertTrue(is_employee_holiday(self.prof, date(2026, 12, 18)))
            self.assertFalse(is_employee_holiday(self.prof, date(2026, 12, 19)))

    @override_settings(WORKING_DAYS=[0, 1, 2, 3, 5, 6])  # Company: Friday off
    def test_3_empty_policy_in_saturday_working_branch_gets_ontime_or_late_on_saturday(self):
        """Employee with empty policy in Saturday-working branch gets on_time/late on Saturday check-in."""
        sat_ontime = datetime(2026, 12, 19, 9, 5, 0, tzinfo=BD_TZ)   # Saturday 09:05 (within 15m grace)
        sat_late = datetime(2026, 12, 12, 9, 30, 0, tzinfo=BD_TZ)    # Saturday 09:30 (late)

        with patch("django.utils.timezone.now", return_value=sat_ontime), patch(
            "apps.attendance.transaction_service.notify_admins"
        ):
            res_ok = AttendanceTransactionService.check_in(
                self.user,
                {"latitude": 23.8103, "longitude": 90.4125, "accuracy": 20},
                validate_photo=False,
            )
        self.assertEqual(res_ok["status"], "on_time")

        with patch("django.utils.timezone.now", return_value=sat_late), patch(
            "apps.attendance.transaction_service.notify_admins"
        ):
            # Close previous day check-in or test directly on another date
            Attendance.objects.filter(pk=res_ok["session_id"]).update(
                check_out_time=datetime(2026, 12, 19, 18, 0, 0, tzinfo=BD_TZ)
            )
            res_late = AttendanceTransactionService.check_in(
                self.user,
                {"latitude": 23.8103, "longitude": 90.4125, "accuracy": 20},
                validate_photo=False,
            )
        self.assertEqual(res_late["status"], "late")

    def test_4_employee_forms_render_cotton_weekday_checkbox_group_and_save_csv(self):
        """Both EmployeeMasterForm and WizardStep2Form use Cotton weekday checkbox group and save comma-separated list."""
        admin = User.objects.create_superuser(email="form_adm@example.com", password="pass", role="admin")
        self.client.force_login(admin)

        # Master edit page & modal render weekday checkboxes
        edit_page = self.client.get(reverse("employees:master_edit", kwargs={"pk": self.master.pk}))
        self.assertEqual(edit_page.status_code, 200)
        self.assertContains(edit_page, 'name="weekly_holiday_policy"')
        self.assertContains(edit_page, 'value="Friday"')
        self.assertContains(edit_page, 'value="Saturday"')

        # Multi-checkbox QueryDict POST saves comma-separated string on EmployeeMasterForm
        qd = QueryDict(mutable=True)
        qd.update({
            "employee_number": self.master.employee_number,
            "first_name": self.master.first_name,
            "last_name": self.master.last_name,
            "phone": self.master.phone,
            "branch": str(self.branch.pk),
            "department": str(self.dept.pk),
            "designation": str(self.desig.pk),
            "joined_date": "2026-10-01",
            "employment_type": "full_time",
            "shift": "Day Shift",
        })
        qd.setlist("weekly_holiday_policy", ["Friday", "Saturday"])
        master_form = EmployeeMasterForm(data=qd, instance=self.master)
        self.assertTrue(master_form.is_valid(), master_form.errors)
        saved_master = master_form.save()
        self.assertEqual(saved_master.weekly_holiday_policy, "Friday, Saturday")

        # WizardStep2Form renders Cotton widget and saves multi-checkbox & empty selections
        w_qd = QueryDict(mutable=True)
        w_qd.update({
            "branch": str(self.branch.pk),
            "department": str(self.dept.pk),
            "designation": str(self.desig.pk),
            "employment_type": "full_time",
            "joined_date": "2026-10-01",
            "shift": "Day Shift",
        })
        w_qd.setlist("weekly_holiday_policy", ["Thursday", "Friday"])
        w_form = WizardStep2Form(data=w_qd, instance=self.master)
        self.assertTrue(w_form.is_valid(), w_form.errors)
        self.assertEqual(w_form.cleaned_data["weekly_holiday_policy"], "Thursday, Friday")
        rendered = str(w_form["weekly_holiday_policy"])
        self.assertIn('name="weekly_holiday_policy"', rendered)
        self.assertIn('value="Thursday"', rendered)
        self.assertIn("checked", rendered)

        # Unchecked submission saves empty string ''
        w_empty_qd = QueryDict(mutable=True)
        w_empty_qd.update({
            "branch": str(self.branch.pk),
            "department": str(self.dept.pk),
            "designation": str(self.desig.pk),
            "employment_type": "full_time",
            "joined_date": "2026-10-01",
            "shift": "Day Shift",
        })
        w_empty = WizardStep2Form(data=w_empty_qd, instance=self.master)
        self.assertTrue(w_empty.is_valid(), w_empty.errors)
        self.assertEqual(w_empty.cleaned_data["weekly_holiday_policy"], "")

    @override_settings(WORKING_DAYS=[0, 1, 2, 3, 5, 6])  # Friday off
    def test_5_recalc_holiday_status_command_dry_run_and_apply(self):
        """recalc_holiday_status recalculates Saturday holiday_attendance -> late/on_time and Friday -> holiday_attendance."""
        old_sat = date(2026, 12, 5)   # before --from 2026-12-10 -> untouched
        fri = date(2026, 12, 11)      # Friday (holiday) -> should become holiday_attendance
        sat = date(2026, 12, 12)      # Saturday (working day) -> 1st late, 2nd on_time

        att_old = Attendance.objects.create(
            employee=self.prof,
            date=old_sat,
            attendance_type="check_in",
            type="office",
            status="holiday_attendance",
            check_in_time=datetime(2026, 12, 5, 9, 5, 0, tzinfo=BD_TZ),
            check_out_time=datetime(2026, 12, 5, 18, 0, 0, tzinfo=BD_TZ),
        )
        att_fri = Attendance.objects.create(
            employee=self.prof,
            date=fri,
            attendance_type="check_in",
            type="office",
            status="on_time",
            check_in_time=datetime(2026, 12, 11, 9, 5, 0, tzinfo=BD_TZ),
            check_out_time=datetime(2026, 12, 11, 18, 0, 0, tzinfo=BD_TZ),
        )
        att_sat_1 = Attendance.objects.create(
            employee=self.prof,
            date=sat,
            attendance_type="check_in",
            type="office",
            status="holiday_attendance",
            check_in_time=datetime(2026, 12, 12, 9, 30, 0, tzinfo=BD_TZ),
            check_out_time=datetime(2026, 12, 12, 13, 0, 0, tzinfo=BD_TZ),
        )
        att_sat_2 = Attendance.objects.create(
            employee=self.prof,
            date=sat,
            attendance_type="check_in",
            type="office",
            status="holiday_attendance",
            check_in_time=datetime(2026, 12, 12, 14, 0, 0, tzinfo=BD_TZ),
            check_out_time=datetime(2026, 12, 12, 18, 0, 0, tzinfo=BD_TZ),
        )

        with self.assertRaises(CommandError):
            call_command("recalc_holiday_status", "--from", "bad-date")

        # Dry run makes zero DB modifications
        dry_out = io.StringIO()
        call_command("recalc_holiday_status", "--from", "2026-12-10", "--dry-run", stdout=dry_out)
        self.assertIn("DRY RUN", dry_out.getvalue())
        self.assertIn("3 status change(s)", dry_out.getvalue())
        att_fri.refresh_from_db()
        att_sat_1.refresh_from_db()
        att_sat_2.refresh_from_db()
        self.assertEqual(att_fri.status, "on_time")
        self.assertEqual(att_sat_1.status, "holiday_attendance")
        self.assertEqual(att_sat_2.status, "holiday_attendance")

        # Real run applies changes from 2026-12-10 onwards only
        apply_out = io.StringIO()
        call_command("recalc_holiday_status", "--from", "2026-12-10", stdout=apply_out)
        self.assertIn("APPLIED", apply_out.getvalue())
        att_old.refresh_from_db()
        att_fri.refresh_from_db()
        att_sat_1.refresh_from_db()
        att_sat_2.refresh_from_db()
        self.assertEqual(att_old.status, "holiday_attendance")
        self.assertEqual(att_fri.status, "holiday_attendance")
        self.assertEqual(att_sat_1.status, "late")
        self.assertEqual(att_sat_2.status, "on_time")
