from datetime import date, datetime, time, timedelta
from decimal import Decimal
from io import BytesIO
from zoneinfo import ZoneInfo

import openpyxl
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from pypdf import PdfReader

from apps.attendance.lifecycle_service import AttendanceLifecycleService
from apps.attendance.models import (
    Attendance,
    AttendanceCorrectionRequest,
    AttendanceCoverageRecord,
    AttendancePolicy,
)
from apps.branches.models import Branch, Holiday, OfficeSchedule
from apps.employees.models import Department, Designation, Employee, EmployeeProfile, EmployeeStatus
from apps.leave.models import LeaveRequest, LeaveType
from apps.payroll.configuration_service import PayrollConfigurationService
from apps.payroll.models import (
    AbsenceDivisorMode,
    EmployeePayrollCalculation,
    EmployeeSalaryAssignment,
    PaymentMode,
    PayrollAdjustment,
    PayrollConfiguration,
    PayrollRun,
    PayrollRunStatus,
    SalaryComponent,
    SalaryComponentType,
    SalaryComponentValueType,
    SalaryStructure,
    SalaryStructureComponent,
)
from apps.payroll.reports import (
    export_payroll_register_csv,
    export_payroll_register_excel,
    export_payroll_register_pdf,
    generate_payslip_pdf,
)
from apps.payroll.services import PayrollService
from apps.tenants.models import Tenant, TenantMembership

User = get_user_model()
BD_TZ = ZoneInfo("Asia/Dhaka")


class LateArrivalDeductionTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.tenant = Tenant.objects.create(name="Late Test Tenant", slug="late-test-tenant")
        cls.admin = User.objects.create_superuser(
            email="late_adm@example.com", password="Password123!", role="admin"
        )
        cls.reviewer = User.objects.create_superuser(
            email="late_rev@example.com", password="Password123!", role="admin"
        )
        TenantMembership.objects.create(tenant=cls.tenant, user=cls.admin, is_active=True)

        cls.branch = Branch.objects.create(
            name="Late HQ", latitude=23.81, longitude=90.41, radius_meters=500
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
        AttendancePolicy.objects.update_or_create(
            branch=cls.branch,
            defaults={"late_grace_minutes": 15},
        )

        cls.dept = Department.objects.create(name="Engineering", is_global=True)
        cls.desig = Designation.objects.create(name="Developer", department=cls.dept)

        cls.basic = SalaryComponent.objects.create(
            name="Basic",
            code="BASIC",
            type=SalaryComponentType.EARNING,
            value_type=SalaryComponentValueType.PERCENTAGE,
            value=Decimal("100.00"),
            is_active=True,
        )
        cls.bonus = SalaryComponent.objects.create(
            name="Bonus",
            code="BONUS",
            type=SalaryComponentType.EARNING,
            value_type=SalaryComponentValueType.FIXED,
            value=Decimal("0.00"),
            is_active=True,
        )
        cls.structure = SalaryStructure.objects.create(name="Flat 100%", is_active=True)
        SalaryStructureComponent.objects.create(
            salary_structure=cls.structure,
            salary_component=cls.basic,
            value_type=SalaryComponentValueType.PERCENTAGE,
            value=Decimal("100.00"),
        )
        cls.leave_type = LeaveType.objects.create(
            name="Casual Leave", default_days_per_year=10, deduction_percent=Decimal("0.00")
        )

    def _make_emp(self, code, email):
        user = User.objects.create_user(email=email, password="Password123!", role="staff")
        emp = Employee.objects.create(
            user=user,
            employee_number=code,
            first_name="Rahim",
            last_name=code,
            phone=f"017{code[-8:].zfill(8)}",
            branch=self.branch,
            department=self.dept,
            designation=self.desig,
            joined_date=date(2025, 1, 1),
            status=EmployeeStatus.ACTIVE,
        )
        prof = EmployeeProfile.objects.create(
            user=user,
            master_employee=emp,
            employee_id=code,
            full_name=f"Rahim {code}",
            department="Engineering",
            phone=emp.phone,
            branch=self.branch,
            joined_date=date(2025, 1, 1),
            is_active=True,
        )
        EmployeeSalaryAssignment.objects.create(
            employee=emp,
            salary_structure=self.structure,
            gross_salary=Decimal("30000.00"),
            effective_from=date(2025, 1, 1),
            payment_mode=PaymentMode.BANK,
        )
        return emp, prof

    def _seed_month_attendance(self, prof, year, month, late_days_list):
        """Mark all working days in month as complete; mark `late_days_list` late and others on_time."""
        import calendar
        _, last_day = calendar.monthrange(year, month)
        late_set = set(late_days_list)
        created_atts = {}
        for day_num in range(1, last_day + 1):
            d = date(year, month, day_num)
            if d.strftime("%A").lower() == "friday":
                continue
            is_late = d in late_set
            ci_t = datetime.combine(d, time(9, 45) if is_late else time(8, 55), tzinfo=BD_TZ)
            co_t = datetime.combine(d, time(18, 0), tzinfo=BD_TZ)
            att = Attendance.objects.create(
                employee=prof,
                date=d,
                shift_date=d,
                attendance_type="check_in",
                check_in_time=ci_t,
                check_out_time=co_t,
                status="late" if is_late else "on_time",
                total_hours=Decimal("8.25") if is_late else Decimal("9.08"),
            )
            AttendanceCoverageRecord.objects.create(
                employee=prof, date=d, coverage_state="complete"
            )
            created_atts[d] = att
        return created_atts

    def test_1_default_off_keeps_payslips_identical(self):
        cfg = PayrollConfigurationService.get_active_config(self.tenant, create_if_missing=True)
        self.assertFalse(cfg.late_deduction_enabled)
        self.assertEqual(cfg.late_days_per_deduction, 3)
        self.assertEqual(cfg.late_deduction_days, Decimal("1.00"))

        emp, prof = self._make_emp("LATE-OFF1", "late_off1@example.com")
        # 7 late working days in Nov 2026 (Nov 1 is Sunday)
        late_dates = [date(2026, 11, d) for d in (1, 2, 3, 4, 5, 7, 8)]
        self._seed_month_attendance(prof, 2026, 11, late_dates)

        run = PayrollRun.objects.create(
            name="Nov 2026 Off",
            period_start=date(2026, 11, 1),
            period_end=date(2026, 11, 30),
            status=PayrollRunStatus.DRAFT,
        )
        PayrollConfigurationService.attach_to_payroll_run(run, config=cfg)
        PayrollService.sync_payroll_inputs(run, user=self.admin)

        calc = EmployeePayrollCalculation.objects.get(payroll_run=run, employee=emp)
        self.assertEqual(calc.source_total_late_days, 7)
        self.assertEqual(calc.late_deduction_days, Decimal("0.00"))
        self.assertEqual(calc.late_deduction, Decimal("0.00"))
        self.assertEqual(calc.total_deductions, Decimal("0.00"))
        self.assertEqual(calc.net_payable, Decimal("30000.00"))

        self.client.force_login(self.admin)
        resp = self.client.get(reverse("payroll:payslip_detail", kwargs={"pk": calc.pk}))
        self.assertEqual(resp.status_code, 200)
        html = resp.content.decode("utf-8")
        self.assertNotIn("Late arrival", html)
        self.assertNotIn("Late Days", html)

        pdf_bytes = generate_payslip_pdf(calc)
        pdf_text = "\n".join(p.extract_text() or "" for p in PdfReader(BytesIO(pdf_bytes)).pages)
        self.assertNotIn("Late arrival", pdf_text)

    def test_2_late_7_days_rule_3_deducts_2_days_and_exports(self):
        cfg = PayrollConfigurationService.get_active_config(self.tenant, create_if_missing=True)
        cfg.late_deduction_enabled = True
        cfg.late_days_per_deduction = 3
        cfg.late_deduction_days = Decimal("1.00")
        cfg.working_day_basis = AbsenceDivisorMode.FIXED_30
        cfg.save()

        emp, prof = self._make_emp("LATE-ON01", "late_on1@example.com")
        late_dates = [date(2026, 10, d) for d in (1, 3, 4, 5, 6, 7, 8)]  # 7 working days
        self._seed_month_attendance(prof, 2026, 10, late_dates)

        run = PayrollRun.objects.create(
            name="Oct 2026 Late",
            period_start=date(2026, 10, 1),
            period_end=date(2026, 10, 31),
            status=PayrollRunStatus.DRAFT,
        )
        PayrollConfigurationService.attach_to_payroll_run(run, config=cfg)
        PayrollService.sync_payroll_inputs(run, user=self.admin)

        calc = EmployeePayrollCalculation.objects.get(payroll_run=run, employee=emp)
        self.assertEqual(calc.source_total_late_days, 7)
        self.assertEqual(calc.late_deduction_days, Decimal("2.00"))
        self.assertEqual(calc.late_deduction, Decimal("2000.00"))
        self.assertEqual(calc.total_deductions, Decimal("2000.00"))
        self.assertEqual(calc.net_payable, Decimal("28000.00"))

        # HTML payslip
        self.client.force_login(self.admin)
        resp = self.client.get(reverse("payroll:payslip_detail", kwargs={"pk": calc.pk}))
        self.assertContains(resp, "Late Days")
        self.assertContains(resp, "Late arrival (2 days)")
        self.assertContains(resp, "2000.00")

        # PDF payslip
        pdf_bytes = generate_payslip_pdf(calc)
        pdf_text = "\n".join(p.extract_text() or "" for p in PdfReader(BytesIO(pdf_bytes)).pages)
        self.assertIn("Late Days:", pdf_text)
        self.assertIn("Late arrival (2 days)", pdf_text)
        self.assertIn("2,000.00", pdf_text)

        # Register HTML + CSV + Excel + PDF
        reg_resp = self.client.get(reverse("payroll:payroll_register", kwargs={"pk": run.pk}))
        self.assertContains(reg_resp, "Late Ded")
        self.assertContains(reg_resp, "2000.00")

        calcs = [calc]
        csv_text = export_payroll_register_csv(run, calcs).decode("utf-8")
        self.assertIn("Late Days", csv_text)
        self.assertIn("Late Deduction", csv_text)
        self.assertIn("2000.00", csv_text)

        xlsx_bytes = export_payroll_register_excel(run, calcs)
        wb = openpyxl.load_workbook(BytesIO(xlsx_bytes))
        ws = wb.active
        headers = [ws.cell(row=4, column=c).value for c in range(1, 24)]
        self.assertIn("Late Days", headers)
        self.assertIn("Late Deduction", headers)
        self.assertEqual(ws.cell(row=5, column=headers.index("Late Days") + 1).value, 7)
        self.assertEqual(ws.cell(row=5, column=headers.index("Late Deduction") + 1).value, 2000.0)

        reg_pdf_text = " ".join(
            (p.extract_text() or "") for p in PdfReader(BytesIO(export_payroll_register_pdf(run, calcs))).pages
        )
        reg_pdf_norm = " ".join(reg_pdf_text.split())
        self.assertIn("Late Ded.", reg_pdf_norm)
        self.assertIn("2,000", reg_pdf_norm)

        print(
            f"\n[PAYSLIP DEDUCTION LINES EXAMPLE] "
            f"Late Days={calc.source_total_late_days} | "
            f"Line='{calc.late_deduction_line_label}': - BDT {calc.late_deduction:.2f} | "
            f"Total Deductions=BDT {calc.total_deductions:.2f} | Net=BDT {calc.net_payable:.2f}"
        )

    def test_3_excludes_leave_holiday_and_approved_correction_days(self):
        cfg = PayrollConfigurationService.get_active_config(self.tenant, create_if_missing=True)
        cfg.late_deduction_enabled = True
        cfg.late_days_per_deduction = 3
        cfg.late_deduction_days = Decimal("1.00")
        cfg.save()

        emp, prof = self._make_emp("LATE-EX01", "late_ex1@example.com")
        # 5 candidate late days in Sep 2026:
        # - Sep 1: approved leave (must NOT count)
        # - Sep 2: public holiday (must NOT count)
        # - Sep 3: approved late-arrival correction to 08:50 (must NOT count)
        # - Sep 5, Sep 6: genuinely late -> 2 late days -> < 3 -> 0 deduction
        d_leave = date(2026, 9, 1)
        d_hol = date(2026, 9, 2)
        d_corr = date(2026, 9, 3)
        d_late1 = date(2026, 9, 5)
        d_late2 = date(2026, 9, 6)

        Holiday.objects.create(name="Test Holiday", date=d_hol, branch=self.branch)
        LeaveRequest.objects.create(
            employee=prof,
            leave_type=self.leave_type,
            start_date=d_leave,
            end_date=d_leave,
            number_of_days=Decimal("1.0"),
            reason="Personal",
            status="approved",
        )
        atts = self._seed_month_attendance(prof, 2026, 9, [d_leave, d_hol, d_corr, d_late1, d_late2])

        # Submit & approve attendance correction on d_corr moving check-in to 08:50
        corr_req = AttendanceCorrectionRequest.objects.create(
            attendance=atts[d_corr],
            reason="Biometric delay",
            check_in_time=datetime.combine(d_corr, time(8, 50), tzinfo=BD_TZ),
            status="pending",
        )
        AttendanceLifecycleService.process_attendance_correction(self.reviewer, corr_req.pk, "approve")

        run = PayrollRun.objects.create(
            name="Sep 2026 Excl",
            period_start=date(2026, 9, 1),
            period_end=date(2026, 9, 30),
            status=PayrollRunStatus.DRAFT,
        )
        PayrollConfigurationService.attach_to_payroll_run(run, config=cfg)
        PayrollService.sync_payroll_inputs(run, user=self.admin)

        calc = EmployeePayrollCalculation.objects.get(payroll_run=run, employee=emp)
        self.assertEqual(calc.source_total_late_days, 2)
        self.assertEqual(calc.late_deduction_days, Decimal("0.00"))
        self.assertEqual(calc.late_deduction, Decimal("0.00"))

    def test_4_run_uses_own_snapshot_when_config_changes_and_ui_saves(self):
        self.client.force_login(self.admin)
        # Update config via PayrollConfigurationView POST (Cotton UI form)
        post_resp = self.client.post(
            reverse("payroll:payroll_configuration"),
            {
                "currency": "BDT",
                "pay_frequency": "monthly",
                "payroll_period_type": "calendar_month",
                "cutoff_day": 25,
                "payment_day": 30,
                "working_day_basis": "fixed_30",
                "attendance_source": "attendance.AttendanceRecord",
                "leave_source": "leave.LeaveRequest",
                "overtime_source": "attendance.AttendanceRecord",
                "overtime_multiplier": "1.50",
                "late_deduction_enabled": "on",
                "late_days_per_deduction": 3,
                "late_deduction_days": "1.00",
                "proration_method": "calendar_days",
                "rounding_rule": "nearest_integer",
                "negative_net_pay_policy": "zero_out",
                "approval_workflow_steps": 2,
                "payslip_prefix": "PSL-",
            },
        )
        self.assertEqual(post_resp.status_code, 302)
        cfg_v1 = PayrollConfigurationService.get_active_config(self.tenant, create_if_missing=False)
        self.assertTrue(cfg_v1.late_deduction_enabled)
        self.assertEqual(cfg_v1.to_snapshot()["late_days_per_deduction"], 3)

        emp, prof = self._make_emp("LATE-SNAP", "late_snap@example.com")
        late_dates = [date(2026, 8, d) for d in (1, 2, 3, 4, 5, 6)]  # 6 late working days
        self._seed_month_attendance(prof, 2026, 8, late_dates)

        run = PayrollRun.objects.create(
            name="Aug 2026 Snap",
            period_start=date(2026, 8, 1),
            period_end=date(2026, 8, 31),
            status=PayrollRunStatus.DRAFT,
        )
        PayrollConfigurationService.attach_to_payroll_run(run, config=cfg_v1)
        PayrollService.sync_payroll_inputs(run, user=self.admin)

        calc = EmployeePayrollCalculation.objects.get(payroll_run=run, employee=emp)
        self.assertEqual(calc.late_deduction_days, Decimal("2.00"))
        self.assertEqual(calc.late_deduction, Decimal("2000.00"))

        # Change live config to rule=2 and disabled -> spawns v2
        cfg_v2, is_new = PayrollConfigurationService.save_or_update_config(
            tenant=self.tenant,
            user=self.admin,
            data={
                "late_deduction_enabled": False,
                "late_days_per_deduction": 2,
                "late_deduction_days": Decimal("1.00"),
            },
        )
        self.assertTrue(is_new)
        self.assertFalse(cfg_v2.late_deduction_enabled)

        # Re-sync and adjustment recalculation on existing run must still use run's own v1 snapshot
        PayrollService.sync_payroll_inputs(run, user=self.admin)
        calc.refresh_from_db()
        self.assertEqual(calc.late_deduction_days, Decimal("2.00"))
        self.assertEqual(calc.late_deduction, Decimal("2000.00"))

        PayrollAdjustment.objects.create(
            employee=emp,
            payroll_run=run,
            component=self.bonus,
            amount=Decimal("500.00"),
            type=SalaryComponentType.EARNING,
            reason="Spot bonus",
            created_by=self.admin,
        )
        calc_adj = PayrollService.recalculate_employee_for_adjustment(run, emp, calc)
        self.assertEqual(calc_adj.late_deduction, Decimal("2000.00"))
        self.assertEqual(calc_adj.net_payable, Decimal("28500.00"))
