import importlib
from datetime import date
from django.apps import apps as django_apps
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from apps.accounts.models import CustomUser as User
from apps.branches.models import Branch
from apps.employees.forms import EmployeeMasterForm, WizardStep3Form
from apps.employees.models import (
    Department,
    Designation,
    Employee,
    EmployeeStatus,
    EmploymentHistory,
)
from apps.notifications.models import AuditLog
from apps.payroll.models import PaymentType, PayrollPaymentDestination


class BankAccountEncryptionAndMigrationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch = Branch.objects.create(name="HQ-BankEnc", latitude=23.8103, longitude=90.4125)
        cls.dept = Department.objects.create(name="Finance", is_global=True)
        cls.desig = Designation.objects.create(name="Accountant", is_active=True)
        cls.admin = User.objects.create_superuser(email="admin_bankenc@example.com", password="pass")

    def test_edit_view_masks_history_and_detail_page_and_never_stores_plaintext(self):
        emp = Employee.objects.create(
            employee_number="ENC-001",
            first_name="Nadia",
            last_name="Rahman",
            phone="01710000001",
            branch=self.branch,
            department=self.dept,
            designation=self.desig,
            joined_date=date(2026, 11, 1),
            status=EmployeeStatus.ACTIVE,
            payment_method="bank",
            bank_name="DBBL",
        )
        self.client.force_login(self.admin)

        url_edit = reverse("employees:employee_edit", kwargs={"pk": emp.pk})
        base_payload = {
            "employee_number": emp.employee_number,
            "first_name": emp.first_name,
            "last_name": emp.last_name,
            "phone": emp.phone,
            "branch": self.branch.pk,
            "department": self.dept.pk,
            "designation": self.desig.pk,
            "joined_date": "2026-11-01",
            "status": EmployeeStatus.ACTIVE,
            "employment_type": emp.employment_type,
            "data_scope": emp.data_scope,
            "payment_method": "bank",
            "bank_name": "DBBL",
            "bank_account": "1234567890",
        }
        resp1 = self.client.post(url_edit, data=base_payload)
        self.assertIn(resp1.status_code, (200, 302))

        emp.refresh_from_db()
        self.assertEqual(emp.bank_account, "")
        dest = PayrollPaymentDestination.objects.get(employee=emp)
        self.assertEqual(dest.get_account_number(), "1234567890")
        self.assertEqual(dest.account_number_last4, "7890")

        # Change 1234567890 -> 9876543210
        base_payload["bank_account"] = "9876543210"
        resp2 = self.client.post(url_edit, data=base_payload)
        self.assertIn(resp2.status_code, (200, 302))

        emp.refresh_from_db()
        self.assertEqual(emp.bank_account, "")
        dest.refresh_from_db()
        self.assertEqual(dest.get_account_number(), "9876543210")

        hist = EmploymentHistory.objects.filter(employee=emp, field_changed="bank_account").latest("id")
        self.assertEqual(hist.old_value, "••••7890")
        self.assertEqual(hist.new_value, "••••3210")
        self.assertNotIn("1234567890", hist.old_value)
        self.assertNotIn("9876543210", hist.new_value)

        audit = AuditLog.objects.filter(action="employee_bank_account_changed").latest("id")
        self.assertIn("••••7890 → ••••3210", audit.summary)
        self.assertNotIn("9876543210", audit.summary)

        # Profile detail page shows masked number only
        resp_detail = self.client.get(reverse("employees:employee_detail", kwargs={"pk": emp.pk}))
        self.assertEqual(resp_detail.status_code, 200)
        self.assertContains(resp_detail, "••••3210")
        self.assertNotContains(resp_detail, "9876543210")
        print(f"\n[BANK MASKED HISTORY EXAMPLE] {hist.old_value} -> {hist.new_value} | audit={audit.summary}")

    def test_save_destination_failure_surfaced_not_swallowed(self):
        emp = Employee.objects.create(
            employee_number="ENC-ERR",
            first_name="Error",
            last_name="Case",
            phone="01710000002",
            branch=self.branch,
            department=self.dept,
            designation=self.desig,
            joined_date=date(2026, 11, 1),
            status=EmployeeStatus.ACTIVE,
        )
        form = EmployeeMasterForm(
            data={
                "employee_number": emp.employee_number,
                "first_name": emp.first_name,
                "last_name": emp.last_name,
                "phone": emp.phone,
                "branch": self.branch.pk,
                "department": self.dept.pk,
                "designation": self.desig.pk,
                "joined_date": "2026-11-01",
                "status": EmployeeStatus.ACTIVE,
                "employment_type": emp.employment_type,
                "data_scope": emp.data_scope,
                "payment_method": "bank",
                "bank_name": "",
                "bank_account": "1234567890",  # missing bank_name -> save_destination raises ValidationError
            },
            instance=emp,
        )
        self.assertTrue(form.is_valid(), form.errors)
        with self.assertRaises(ValidationError):
            form.save()

        # Also verify EmployeeMasterEditView shows the error on the form (not 500)
        self.client.force_login(self.admin)
        resp = self.client.post(
            reverse("employees:employee_edit", kwargs={"pk": emp.pk}),
            data={
                "employee_number": emp.employee_number,
                "first_name": emp.first_name,
                "last_name": emp.last_name,
                "phone": emp.phone,
                "branch": self.branch.pk,
                "department": self.dept.pk,
                "designation": self.desig.pk,
                "joined_date": "2026-11-01",
                "status": EmployeeStatus.ACTIVE,
                "employment_type": emp.employment_type,
                "data_scope": emp.data_scope,
                "payment_method": "bank",
                "bank_name": "",
                "bank_account": "1234567890",
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.context["form"].errors)

        # WizardStep3Form also does not swallow save_destination errors
        wiz_form = WizardStep3Form(
            data={
                "joined_date": "2026-11-01",
                "employment_type": emp.employment_type,
                "payment_method": "bank",
                "bank_name": "DBBL",
                "bank_account": "1234567890",
            },
            instance=emp,
        )
        if wiz_form.is_valid():
            wiz_form.cleaned_data["bank_name"] = ""
            wiz_form.cleaned_data["bank"] = None
            with self.assertRaises(ValidationError):
                wiz_form.save()

    def test_data_migration_encrypts_bank_mfs_and_flags_garbage_idempotent(self):
        mig = importlib.import_module("apps.employees.migrations.0041_migrate_bank_account_to_destination")

        emp_bank = Employee.objects.create(
            employee_number="MIG-B1",
            first_name="Old",
            last_name="Bank",
            bank_name="City Bank",
            bank_account="1122334455",
            payment_method="bank",
            branch=self.branch,
        )
        emp_mfs = Employee.objects.create(
            employee_number="MIG-M1",
            first_name="Old",
            last_name="Wallet",
            bank_account="01711223344",
            payment_method="mfs",
            branch=self.branch,
        )
        emp_garbage = Employee.objects.create(
            employee_number="MIG-G1",
            first_name="Old",
            last_name="Garbage",
            bank_account="not a number",
            payment_method="bank",
            branch=self.branch,
        )

        # Run migration twice (must be idempotent)
        mig.migrate_bank_accounts_to_destinations(django_apps, None)
        mig.migrate_bank_accounts_to_destinations(django_apps, None)

        emp_bank.refresh_from_db()
        emp_mfs.refresh_from_db()
        emp_garbage.refresh_from_db()
        self.assertEqual(emp_bank.bank_account, "")
        self.assertEqual(emp_mfs.bank_account, "")
        self.assertEqual(emp_garbage.bank_account, "")

        dest_bank = PayrollPaymentDestination.objects.get(employee=emp_bank)
        self.assertEqual(dest_bank.payment_type, PaymentType.BANK)
        self.assertEqual(dest_bank.get_account_number(), "1122334455")

        dest_mfs = PayrollPaymentDestination.objects.get(employee=emp_mfs)
        self.assertEqual(dest_mfs.payment_type, PaymentType.MFS)
        self.assertEqual(dest_mfs.get_wallet_number(), "01711223344")
        self.assertEqual(dest_mfs.account_number_encrypted, "")

        dest_garbage = PayrollPaymentDestination.objects.get(employee=emp_garbage)
        self.assertIn("needs review", dest_garbage.notes)
        self.assertEqual(PayrollPaymentDestination.objects.filter(employee=emp_garbage).count(), 1)
