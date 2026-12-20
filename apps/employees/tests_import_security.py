import re
from datetime import date
from unittest.mock import patch

from django.contrib.auth import authenticate, get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import Client, TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from apps.branches.models import Branch
from apps.employees.models import Department, Designation, Employee
from apps.notifications.models import AuditLog

User = get_user_model()


class EmployeeCSVImportSecurityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.superuser = User.objects.create_superuser(
            email="import_admin@example.com", password="AdminPassword123!"
        )
        cls.branch = Branch.objects.create(
            name="Import Branch", latitude=23.81, longitude=90.41, radius_meters=200
        )
        cls.dept = Department.objects.create(name="Engineering", is_global=True)
        cls.desig = Designation.objects.create(name="Engineer")

    def _csv_file(self, content):
        return SimpleUploadedFile(
            "employees.csv",
            content.encode("utf-8"),
            content_type="text/csv",
        )

    @patch("apps.accounts.account_setup.send_mail")
    def test_1_import_creates_unusable_password_and_completes_setup(self, mock_send_mail):
        client = Client()
        client.force_login(self.superuser)

        csv_body = (
            "First Name,Last Name,Email,Phone,Employee Number,Branch,Department,Designation,Status,Joined Date\n"
            "Jane,Doe,jane.import@example.com,01711112222,IMP-001,Import Branch,Engineering,Engineer,active,2026-01-15\n"
        )
        resp = client.post(
            reverse("employees:employee_import_csv"),
            {"file": self._csv_file(csv_body)},
        )
        self.assertEqual(resp.status_code, 302)

        emp = Employee.objects.get(employee_number="IMP-001")
        self.assertEqual(emp.joined_date, date(2026, 1, 15))
        user = emp.user
        self.assertIsNotNone(user)
        self.assertFalse(user.has_usable_password())
        self.assertIsNone(authenticate(email="jane.import@example.com", password="TempPassword123!"))

        mock_send_mail.assert_called_once()
        mail_body = mock_send_mail.call_args[0][1]
        match = re.search(r"(/accounts?/account/setup/[^\s]+|/account/setup/[^\s]+)", mail_body)
        self.assertIsNotNone(match)
        setup_path = match.group(1)

        # Complete account setup via single-use link
        anon_client = Client()
        self.assertEqual(anon_client.get(setup_path).status_code, 200)
        setup_resp = anon_client.post(
            setup_path,
            {
                "new_password": "StrongNewPassword!2026",
                "confirm_password": "StrongNewPassword!2026",
            },
        )
        self.assertEqual(setup_resp.status_code, 302)

        user.refresh_from_db()
        self.assertTrue(user.has_usable_password())
        self.assertEqual(
            authenticate(email="jane.import@example.com", password="StrongNewPassword!2026"),
            user,
        )

        # Single-use token is invalidated after completion
        self.assertEqual(anon_client.get(setup_path).status_code, 400)

        audit = AuditLog.objects.filter(action="employees_imported").order_by("-id").first()
        self.assertIsNotNone(audit)
        self.assertNotIn("TempPassword123!", audit.summary)
        self.assertNotIn("jane.import@example.com", audit.summary)

    @patch("apps.accounts.account_setup.send_mail")
    def test_2_reimport_preserves_existing_user_credentials(self, mock_send_mail):
        existing_user = User.objects.create_user(
            email="existing.emp@example.com",
            password="ExistingUserPass!2026",
            role="staff",
            is_active=True,
        )
        original_hash = existing_user.password
        Employee.objects.create(
            employee_number="IMP-002",
            first_name="OldName",
            last_name="Smith",
            user=existing_user,
            branch=self.branch,
            department=self.dept,
            designation=self.desig,
            joined_date=date(2025, 5, 1),
        )

        client = Client()
        client.force_login(self.superuser)

        csv_body = (
            "First Name,Last Name,Email,Phone,Employee Number,Branch,Department,Designation,Status,Joined Date\n"
            "NewName,Smith,existing.emp@example.com,01722223333,IMP-002,Import Branch,Engineering,Engineer,active,2026-02-20\n"
        )
        resp = client.post(
            reverse("employees:employee_import_csv"),
            {"file": self._csv_file(csv_body)},
        )
        self.assertEqual(resp.status_code, 302)

        existing_user.refresh_from_db()
        self.assertEqual(existing_user.password, original_hash)
        mock_send_mail.assert_not_called()

        emp = Employee.objects.get(employee_number="IMP-002")
        self.assertEqual(emp.first_name, "NewName")
        self.assertEqual(emp.joined_date, date(2026, 2, 20))

    @patch("apps.accounts.account_setup.send_mail")
    def test_3_invalid_joining_date_rolls_back_atomically_without_invitations(self, mock_send_mail):
        client = Client()
        client.force_login(self.superuser)

        csv_body = (
            "First Name,Last Name,Email,Phone,Employee Number,Branch,Department,Designation,Status,Joined Date\n"
            "Valid,Row,valid.rollback@example.com,01733334444,IMP-003,Import Branch,Engineering,Engineer,active,2026-01-10\n"
            "Bad,Date,bad.rollback@example.com,01733335555,IMP-004,Import Branch,Engineering,Engineer,active,2026-02-30\n"
        )
        resp = client.post(
            reverse("employees:employee_import_csv"),
            {"file": self._csv_file(csv_body)},
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        # Valid row is created, invalid joined_date row is skipped
        self.assertTrue(Employee.objects.filter(employee_number="IMP-003").exists())
        self.assertFalse(Employee.objects.filter(employee_number="IMP-004").exists())
        self.assertTrue(User.objects.filter(email="valid.rollback@example.com").exists())
        self.assertFalse(User.objects.filter(email="bad.rollback@example.com").exists())
        self.assertContains(resp, "invalid joined_date")
        mock_send_mail.assert_called_once()

    @patch("apps.accounts.account_setup.send_mail")
    def test_4_unreferenced_legacy_accounts_untouched_and_queries_bounded(self, mock_send_mail):
        legacy_user = User.objects.create_user(
            email="legacy.untouched@example.com",
            password="LegacyPassword!123",
            role="staff",
            is_active=True,
        )
        legacy_hash = legacy_user.password

        client = Client()
        client.force_login(self.superuser)

        rows = "\n".join(
            f"Emp{i},Test,emp{i}.bulk@example.com,017444400{i:02d},IMP-BLK-{i},Import Branch,Engineering,Engineer,active,2026-03-01"
            for i in range(1, 6)
        )
        csv_body = (
            "First Name,Last Name,Email,Phone,Employee Number,Branch,Department,Designation,Status,Joined Date\n"
            + rows
            + "\n"
        )

        with CaptureQueriesContext(connection) as ctx:
            resp = client.post(
                reverse("employees:employee_import_csv"),
                {"file": self._csv_file(csv_body)},
            )
        self.assertEqual(resp.status_code, 302)
        self.assertEqual(mock_send_mail.call_count, 5)
        self.assertLessEqual(len(ctx.captured_queries), 175)

        legacy_user.refresh_from_db()
        self.assertEqual(legacy_user.password, legacy_hash)


class EmployeeCSVImportSafetyTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.superuser = User.objects.create_superuser(
            email="safe_import_admin@example.com", password="AdminPassword123!"
        )
        cls.branch = Branch.objects.create(
            name="Dhaka", latitude=23.81, longitude=90.41, radius_meters=200
        )
        cls.dept = Department.objects.create(name="Sales", is_global=True)
        cls.desig = Designation.objects.create(name="Officer")

    def _csv_file(self, content, encoding="utf-8"):
        return SimpleUploadedFile(
            "employees.csv",
            content.encode(encoding),
            content_type="text/csv",
        )

    @patch("apps.accounts.account_setup.send_mail")
    def test_1_valid_row_creates_profile_and_history_and_skips_invalid_status_and_duplicate(self, mock_send_mail):
        from apps.employees.models import EmployeeProfile, EmployeeStatus, EmploymentHistory

        client = Client()
        client.force_login(self.superuser)

        csv_body = (
            "First Name,Last Name,Email,Phone,Employee Number,Branch,Department,Designation,Status,Joined Date\n"
            "Rahim,Uddin,rahim@x.com,01700000101,EMP-101,Dhaka,Sales,Officer,active,2026-01-05\n"
            "Dup,Rahim,rahim.dup@x.com,01700000102,EMP-101,Dhaka,Sales,Officer,active,2026-01-05\n"
            "Bad,Status,bad.status@x.com,01700000103,EMP-102,Dhaka,Sales,Officer,boss,2026-01-05\n"
            "Default,Draft,draft.emp@x.com,01700000104,EMP-103,Dhaka,Sales,Officer,,2026-01-06\n"
        )
        resp = client.post(
            reverse("employees:employee_import_csv"),
            {"file": self._csv_file(csv_body)},
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)

        emp = Employee.objects.get(employee_number="EMP-101")
        self.assertEqual(emp.joined_date, date(2026, 1, 5))
        self.assertFalse(emp.user.has_usable_password())
        self.assertTrue(EmployeeProfile.objects.filter(master_employee=emp).exists())
        self.assertTrue(EmploymentHistory.objects.filter(employee=emp, new_value="active").exists())

        draft_emp = Employee.objects.get(employee_number="EMP-103")
        self.assertEqual(draft_emp.status, EmployeeStatus.DRAFT)

        self.assertFalse(Employee.objects.filter(employee_number="EMP-102").exists())
        self.assertContains(resp, "CSV Import Result: 2 created, 0 updated, 2 skipped")
        self.assertContains(resp, "duplicate employee number")
        self.assertContains(resp, "invalid status")
        print("\n[CSV IMPORT RESULT EXAMPLE] CSV Import Result: 2 created, 0 updated, 2 skipped (duplicate employee number, invalid status)")

    @patch("apps.accounts.account_setup.send_mail")
    def test_2_never_link_existing_user_by_email_and_block_reactivating_terminated(self, mock_send_mail):
        from apps.employees.models import EmployeeStatus

        other_user = User.objects.create_user(email="taken@x.com", password="Password!234", role="staff")
        term_emp = Employee.objects.create(
            employee_number="EMP-TERM",
            first_name="Term",
            last_name="One",
            branch=self.branch,
            department=self.dept,
            designation=self.desig,
            status=EmployeeStatus.TERMINATED,
        )

        client = Client()
        client.force_login(self.superuser)

        csv_body = (
            "First Name,Last Name,Email,Phone,Employee Number,Branch,Department,Designation,Status,Joined Date\n"
            "New,Person,taken@x.com,01700000201,EMP-201,Dhaka,Sales,Officer,active,2026-01-10\n"
            "Term,One,,01700000202,EMP-TERM,Dhaka,Sales,Officer,active,2026-01-10\n"
        )
        resp = client.post(
            reverse("employees:employee_import_csv"),
            {"file": self._csv_file(csv_body)},
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(Employee.objects.filter(employee_number="EMP-201").exists())
        self.assertIsNone(getattr(other_user, "employee_master", None))
        term_emp.refresh_from_db()
        self.assertEqual(term_emp.status, EmployeeStatus.TERMINATED)
        self.assertContains(resp, "email already used")
        self.assertContains(resp, "cannot reactivate terminated/resigned employee")

    @patch("apps.accounts.account_setup.send_mail")
    def test_3_blank_update_preserves_branch_dept_and_windows1252_returns_clear_error(self, mock_send_mail):
        from apps.employees.models import EmployeeStatus

        emp = Employee.objects.create(
            employee_number="EMP-UPD-1",
            first_name="Orig",
            last_name="User",
            branch=self.branch,
            department=self.dept,
            designation=self.desig,
            status=EmployeeStatus.DRAFT,
        )

        client = Client()
        client.force_login(self.superuser)

        csv_body = (
            "First Name,Last Name,Email,Phone,Employee Number,Branch,Department,Designation,Status,Joined Date\n"
            "Updated,User,,01700000301,EMP-UPD-1,,,,active,2026-01-12\n"
        )
        resp = client.post(
            reverse("employees:employee_import_csv"),
            {"file": self._csv_file(csv_body)},
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        emp.refresh_from_db()
        self.assertEqual(emp.first_name, "Updated")
        self.assertEqual(emp.branch, self.branch)
        self.assertEqual(emp.department, self.dept)
        self.assertEqual(emp.designation, self.desig)

        # Windows-1252 file with non-UTF-8 byte (0x93 smart quote) -> clear error, no 500
        win1252_bytes = (
            "First Name,Last Name,Email,Phone,Employee Number\n"
            "\u201cBad\u201d,Quote,w1252@x.com,01700000302,EMP-W1252\n"
        ).encode("cp1252")
        bad_file = SimpleUploadedFile("win1252.csv", win1252_bytes, content_type="text/csv")
        resp_enc = client.post(
            reverse("employees:employee_import_csv"),
            {"file": bad_file},
            follow=True,
        )
        self.assertEqual(resp_enc.status_code, 200)
        from django.contrib.messages import get_messages
        msgs = [m.message for m in get_messages(resp_enc.wsgi_request)]
        self.assertTrue(any("UTF-8" in m for m in msgs))
