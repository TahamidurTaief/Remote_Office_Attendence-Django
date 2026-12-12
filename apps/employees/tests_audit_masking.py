from datetime import date

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from apps.audit.models import AuditEvent
from apps.audit.services import AuditService
from apps.branches.models import Branch
from apps.employees.models import Department, Designation, Employee, EmployeeStatus, EmploymentHistory
from apps.notifications.models import AuditLog
from apps.payroll.models import PaymentType
from apps.payroll.payment_destination_service import PayrollPaymentDestinationService
from apps.tenants.models import Tenant

User = get_user_model()


class EmployeeAuditMaskingTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_superuser(
            email="mask_adm@example.com", password="Password123!", role="admin"
        )
        cls.tenant = Tenant.objects.first() or Tenant.objects.create(name="Mask Tenant", code="mask")
        cls.branch = Branch.objects.create(
            name="Mask Branch", latitude=23.81, longitude=90.41, radius_meters=200
        )
        cls.dept = Department.objects.create(name="Mask Dept", is_global=True)
        cls.desig = Designation.objects.create(name="Mask Officer")

    def test_1_master_edit_masks_bank_account_and_national_id_in_history_and_audit(self):
        emp = Employee.objects.create(
            employee_number="MSK-001",
            first_name="Mask",
            last_name="One",
            phone="01711001100",
            branch=self.branch,
            department=self.dept,
            designation=self.desig,
            joined_date=date(2025, 1, 1),
            status=EmployeeStatus.ACTIVE,
            bank_name="BRAC Bank",
            bank_account="123456789012",
            national_id="111222333444",
            payment_method="bank",
        )
        # Pre-existing historical row must not be deleted
        legacy_hist = EmploymentHistory.objects.create(
            employee=emp,
            field_changed="status",
            old_value="Draft",
            new_value="Active",
            reason="Historical record",
        )

        client = Client()
        client.force_login(self.admin)
        resp = client.post(
            reverse("employees:master_edit", kwargs={"pk": emp.pk}),
            {
                "employee_number": emp.employee_number,
                "first_name": emp.first_name,
                "last_name": emp.last_name,
                "phone": emp.phone,
                "branch": self.branch.pk,
                "department": self.dept.pk,
                "designation": self.desig.pk,
                "employment_type": emp.employment_type,
                "shift": emp.shift,
                "weekly_holiday_policy": emp.weekly_holiday_policy,
                "bank_name": "BRAC Bank",
                "bank_account": "987654321098",
                "national_id": "555666777888",
                "payment_method": "bank",
                "data_scope": emp.data_scope,
            },
        )
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(EmploymentHistory.objects.filter(pk=legacy_hist.pk).exists())

        bank_hist = EmploymentHistory.objects.filter(employee=emp, field_changed="bank_account").order_by("-id").first()
        self.assertIsNotNone(bank_hist)
        self.assertEqual(bank_hist.old_value, "********9012")
        self.assertEqual(bank_hist.new_value, "********1098")
        self.assertNotIn("123456789012", bank_hist.old_value)
        self.assertNotIn("987654321098", bank_hist.new_value)

        nid_hist = EmploymentHistory.objects.filter(employee=emp, field_changed="national_id").order_by("-id").first()
        self.assertIsNotNone(nid_hist)
        self.assertEqual(nid_hist.old_value, "********3444")
        self.assertEqual(nid_hist.new_value, "********7888")

        for log in AuditLog.objects.filter(action__in=["employee_bank_account_changed", "employee_national_id_changed"]):
            self.assertNotIn("123456789012", log.summary)
            self.assertNotIn("987654321098", log.summary)
            self.assertNotIn("111222333444", log.summary)
            self.assertNotIn("555666777888", log.summary)

    def test_2_payment_destination_audit_and_wallet_masking_preserve_payout_data(self):
        emp = Employee.objects.create(
            employee_number="MSK-002",
            first_name="Mask",
            last_name="Two",
            phone="01711002200",
            branch=self.branch,
            department=self.dept,
            designation=self.desig,
            joined_date=date(2025, 1, 1),
            status=EmployeeStatus.ACTIVE,
        )
        dest = PayrollPaymentDestinationService.save_destination(
            employee=emp,
            payment_type=PaymentType.SPLIT,
            data={
                "bank_name": "City Bank",
                "account_holder_name": "Mask Two",
                "account_number": "112233445566",
                "mfs_provider": "bkash",
                "wallet_number": "01712345678",
            },
            actor=self.admin,
            tenant=self.tenant,
        )
        # Encrypted storage preserves exact payout numbers
        self.assertEqual(dest.get_account_number(), "112233445566")
        self.assertEqual(dest.get_wallet_number(), "01712345678")

        # Audit logs and snapshots never expose raw numbers
        for log in AuditLog.objects.filter(action="payroll_payment_destination_updated"):
            self.assertNotIn("112233445566", str(log.summary))
            self.assertNotIn("01712345678", str(log.summary))
            self.assertNotIn("112233445566", str(log.metadata))
            self.assertNotIn("01712345678", str(log.metadata))

        snap = PayrollPaymentDestinationService.snapshot_destination_for_calculation(emp)
        self.assertNotIn("112233445566", str(snap))
        self.assertNotIn("01712345678", str(snap))

        ev = AuditService.log_event(
            actor=self.admin,
            action="wallet_check",
            module="employees",
            after={"wallet_number": "01799887766"},
        )
        ev_db = AuditEvent.objects.get(pk=ev.pk)
        self.assertNotIn("01799887766", str(ev_db.after_data))
