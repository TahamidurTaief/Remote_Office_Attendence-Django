import decimal
import importlib
import io
from contextlib import redirect_stdout
from datetime import date, time

from django.apps import apps as django_apps
from django.core.management import call_command
from django.test import TestCase

from apps.attendance.schedule_utils import is_employee_holiday
from apps.branches.models import Branch, OfficeSchedule
from apps.employees.models import Employee


class WeeklyHolidayCleanupCommandAndMigrationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.sat_branch = Branch.objects.create(
            name="Sat-Thu Branch",
            address="Dhaka",
            latitude=decimal.Decimal("23.810300"),
            longitude=decimal.Decimal("90.412500"),
        )
        OfficeSchedule.objects.update_or_create(
            branch=cls.sat_branch,
            defaults={
                "office_start_time": time(9, 0),
                "office_end_time": time(18, 0),
                "working_days": [
                    "Saturday",
                    "sunday",
                    "monday",
                    "tuesday",
                    "wednesday",
                    "thursday",
                ],
            },
        )

        cls.sun_branch = Branch.objects.create(
            name="Sun-Thu Branch",
            address="Dhaka",
            latitude=decimal.Decimal("23.820300"),
            longitude=decimal.Decimal("90.422500"),
        )
        OfficeSchedule.objects.update_or_create(
            branch=cls.sun_branch,
            defaults={
                "office_start_time": time(9, 0),
                "office_end_time": time(18, 0),
                "working_days": ["sunday", "monday", "tuesday", "wednesday", "thursday"],
            },
        )

        cls.no_sched_branch = Branch.objects.create(
            name="No Schedule Branch",
            address="Dhaka",
            latitude=decimal.Decimal("23.830300"),
            longitude=decimal.Decimal("90.432500"),
        )
        OfficeSchedule.objects.filter(branch=cls.no_sched_branch).delete()

    def _create_employee(self, number, branch, policy=None):
        kwargs = {
            "employee_number": number,
            "first_name": "Emp",
            "last_name": number,
            "branch": branch,
        }
        if policy is not None:
            kwargs["weekly_holiday_policy"] = policy
        return Employee.objects.create(**kwargs)

    def test_model_default_is_blank(self):
        emp = self._create_employee("EMP-DEF-01", self.sat_branch)
        self.assertEqual(emp.weekly_holiday_policy, "")

    def test_preview_command_is_read_only_and_filters_accurately(self):
        target = self._create_employee("EMP-TGT-01", self.sat_branch, "Friday, Saturday")
        custom_sat = self._create_employee("EMP-CUST-01", self.sat_branch, "Friday")
        sun_branch_emp = self._create_employee("EMP-SUN-01", self.sun_branch, "Friday, Saturday")
        no_sched_emp = self._create_employee("EMP-NOSCH-01", self.no_sched_branch, "Friday, Saturday")
        no_branch_emp = self._create_employee("EMP-NOBR-01", None, "Friday, Saturday")

        out = io.StringIO()
        call_command("preview_weekly_holiday_cleanup", stdout=out)
        output = out.getvalue()

        self.assertIn("[DRY RUN - READ ONLY]", output)
        self.assertIn("EMP-TGT-01", output)
        self.assertNotIn("EMP-CUST-01", output)
        self.assertNotIn("EMP-SUN-01", output)
        self.assertNotIn("EMP-NOSCH-01", output)
        self.assertNotIn("EMP-NOBR-01", output)
        self.assertIn("1 employee(s) would be updated; 3 employee(s)", output)

        # Read-only guarantee: no row was modified
        target.refresh_from_db()
        custom_sat.refresh_from_db()
        sun_branch_emp.refresh_from_db()
        no_sched_emp.refresh_from_db()
        no_branch_emp.refresh_from_db()
        self.assertEqual(target.weekly_holiday_policy, "Friday, Saturday")
        self.assertEqual(custom_sat.weekly_holiday_policy, "Friday")
        self.assertEqual(sun_branch_emp.weekly_holiday_policy, "Friday, Saturday")
        self.assertEqual(no_sched_emp.weekly_holiday_policy, "Friday, Saturday")
        self.assertEqual(no_branch_emp.weekly_holiday_policy, "Friday, Saturday")

    def test_data_migration_0038_clears_only_matching_employees(self):
        target = self._create_employee("EMP-MIG-01", self.sat_branch, "Friday, Saturday")
        custom_fri = self._create_employee("EMP-MIG-02", self.sat_branch, "Friday")
        sun_branch_emp = self._create_employee("EMP-MIG-03", self.sun_branch, "Friday, Saturday")
        no_sched_emp = self._create_employee("EMP-MIG-04", self.no_sched_branch, "Friday, Saturday")
        no_branch_emp = self._create_employee("EMP-MIG-05", None, "Friday, Saturday")

        mig = importlib.import_module(
            "apps.employees.migrations.0038_clear_friday_saturday_on_sat_branches"
        )
        buf = io.StringIO()
        with redirect_stdout(buf):
            mig.clear_friday_saturday_on_saturday_working_branches(django_apps, None)

        for obj in (target, custom_fri, sun_branch_emp, no_sched_emp, no_branch_emp):
            obj.refresh_from_db()

        self.assertEqual(target.weekly_holiday_policy, "")
        self.assertEqual(custom_fri.weekly_holiday_policy, "Friday")
        self.assertEqual(sun_branch_emp.weekly_holiday_policy, "Friday, Saturday")
        self.assertEqual(no_sched_emp.weekly_holiday_policy, "Friday, Saturday")
        self.assertEqual(no_branch_emp.weekly_holiday_policy, "Friday, Saturday")
        self.assertIn("1 Saturday-working branch employee(s)", buf.getvalue())

        # Check using lightweight wrapper matching resolve_employee_holiday contract
        class _EmpStub:
            def __init__(self, master, branch):
                self.master_employee = master
                self.branch = branch

        stub_cleared = _EmpStub(target, self.sat_branch)
        self.assertTrue(is_employee_holiday(stub_cleared, date(2026, 12, 18)))   # Friday off
        self.assertFalse(is_employee_holiday(stub_cleared, date(2026, 12, 19)))  # Saturday working

        stub_fri = _EmpStub(custom_fri, self.sat_branch)
        self.assertTrue(is_employee_holiday(stub_fri, date(2026, 12, 18)))       # Friday off
        self.assertFalse(is_employee_holiday(stub_fri, date(2026, 12, 19)))      # Saturday working
