import decimal
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.admin_panel.forms import AdminAttendanceForm, ManualAttendanceForm
from apps.attendance.lifecycle_service import AttendanceLifecycleService
from apps.attendance.models import (
    Attendance,
    AttendanceAuditLog,
    AttendanceCorrectionRequest,
    ForgotCheckoutRequest,
)
from apps.attendance.reporting_service import get_daily_report_data, get_monthly_report_data
from apps.attendance.services import recalculate_session
from apps.branches.models import Branch, OfficeSchedule
from apps.employees.models import Employee, EmployeeProfile, EmployeeStatus

User = get_user_model()
BD_TZ = ZoneInfo("Asia/Dhaka")


class AdminAttendanceAndRecalcTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.branch = Branch.objects.create(
            name="Admin Recalc HQ",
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
                "early_checkout_before_minutes": 30,
                "overtime_after_minutes": 0,
                "working_days": ["saturday", "sunday", "monday", "tuesday", "wednesday", "thursday"],
            },
        )
        cls.admin = User.objects.create_superuser(
            email="admin_recalc@example.com", password="pass", role="admin"
        )
        cls.staff_user = User.objects.create_user(
            email="staff_recalc@example.com", password="pass", role="staff"
        )
        cls.master = Employee.objects.create(
            user=cls.staff_user,
            employee_number="EMP-REC-01",
            first_name="Recalc",
            last_name="Staff",
            phone="01730000001",
            branch=cls.branch,
            joined_date=date(2026, 10, 1),
            status=EmployeeStatus.ACTIVE,
        )
        cls.emp = EmployeeProfile.objects.create(
            user=cls.staff_user,
            master_employee=cls.master,
            employee_id="EMP-REC-01",
            full_name="Recalc Staff",
            phone="01730000001",
            branch=cls.branch,
            is_active=True,
            overtime_enabled=True,
            joined_date=date(2026, 10, 1),
        )

    def test_1_admin_attendance_form_overnight_and_validation(self):
        """AdminAttendanceForm allows date+1 overnight, picks date+1 for earlier time-only input, rejects <=0 and >24h."""
        # 1. Explicit date+1 overnight checkout (22:00 -> next day 02:00 = 4h)
        f_next = AdminAttendanceForm(data={
            "employee": self.emp.pk,
            "date": "2026-12-19",
            "check_in_time": "2026-12-19T22:00",
            "check_out_time": "2026-12-20T02:00",
            "type": "office",
            "status": "on_time",
            "ot_status": "none",
        })
        self.assertTrue(f_next.is_valid(), f_next.errors)
        self.assertEqual(
            f_next.cleaned_data["check_out_time"],
            datetime(2026, 12, 20, 2, 0, tzinfo=BD_TZ),
        )

        # 2. Time-only earlier than check_in picks date+1
        f_time_only = AdminAttendanceForm(data={
            "employee": self.emp.pk,
            "date": "2026-12-19",
            "check_in_time": "22:00",
            "check_out_time": "02:00",
            "type": "office",
            "status": "on_time",
            "ot_status": "none",
        })
        self.assertTrue(f_time_only.is_valid(), f_time_only.errors)
        self.assertEqual(
            f_time_only.cleaned_data["check_out_time"],
            datetime(2026, 12, 20, 2, 0, tzinfo=BD_TZ),
        )

        # 3. check_out <= check_in rejected
        for bad_out in ("2026-12-19T09:00", "2026-12-19T08:00", "2026-12-18T18:00"):
            f_bad = AdminAttendanceForm(data={
                "employee": self.emp.pk,
                "date": "2026-12-19",
                "check_in_time": "2026-12-19T09:00",
                "check_out_time": bad_out,
                "type": "office",
                "status": "on_time",
                "ot_status": "none",
            })
            self.assertFalse(f_bad.is_valid(), msg=bad_out)

        # 4. Duration > 24h rejected (both date+1 25h and date+2)
        for over_out in ("2026-12-20T10:00", "2026-12-21T02:00"):
            f_over = AdminAttendanceForm(data={
                "employee": self.emp.pk,
                "date": "2026-12-19",
                "check_in_time": "2026-12-19T09:00",
                "check_out_time": over_out,
                "type": "office",
                "status": "on_time",
                "ot_status": "none",
            })
            self.assertFalse(f_over.is_valid(), msg=over_out)

        # 5. AdminAttendanceForm preserves user full datetimes without overriding check_in/check_out date
        f_full = AdminAttendanceForm(data={
            "employee": self.emp.pk,
            "date": "2026-12-19",
            "check_in_time": "2026-12-20T00:30",
            "check_out_time": "2026-12-20T04:30",
            "type": "office",
            "status": "on_time",
            "ot_status": "none",
        })
        self.assertTrue(f_full.is_valid(), f_full.errors)
        self.assertEqual(
            f_full.cleaned_data["check_in_time"],
            datetime(2026, 12, 20, 0, 30, tzinfo=BD_TZ),
        )
        self.assertEqual(
            f_full.cleaned_data["check_out_time"],
            datetime(2026, 12, 20, 4, 30, tzinfo=BD_TZ),
        )

    def test_2_recalculate_session_fields_and_first_session_late_rule(self):
        """recalculate_session sets Decimal total_hours, early/OT, first-session-only late status, and clears on None."""
        d = date(2026, 12, 19)  # Saturday (working day)
        s1 = Attendance.objects.create(
            employee=self.emp,
            date=d,
            attendance_type="check_in",
            type="office",
            check_in_time=datetime(2026, 12, 19, 9, 30, tzinfo=BD_TZ),   # late (> 09:15)
            check_out_time=datetime(2026, 12, 19, 13, 0, tzinfo=BD_TZ),  # early (< 17:30)
            status="on_time",
        )
        recalculate_session(s1)
        s1.save()
        self.assertIsInstance(s1.total_hours, decimal.Decimal)
        self.assertEqual(s1.total_hours, decimal.Decimal("3.50"))
        self.assertTrue(s1.is_early_checkout)
        self.assertEqual(s1.overtime_minutes, 0)
        self.assertEqual(s1.ot_status, "none")
        self.assertEqual(s1.status, "late")

        # Second session on same day: late time, NOT first session -> status is 'on_time'; checkout 19:30 -> 90m OT
        s2 = Attendance.objects.create(
            employee=self.emp,
            date=d,
            attendance_type="check_in",
            type="office",
            check_in_time=datetime(2026, 12, 19, 14, 0, tzinfo=BD_TZ),
            check_out_time=datetime(2026, 12, 19, 19, 30, tzinfo=BD_TZ),
            status="late",
        )
        recalculate_session(s2)
        s2.save()
        self.assertEqual(s2.total_hours, decimal.Decimal("5.50"))
        self.assertFalse(s2.is_early_checkout)
        self.assertEqual(s2.overtime_minutes, 90)
        self.assertEqual(s2.ot_status, "pending")
        self.assertEqual(s2.status, "on_time")

        # Clearing check_out_time clears total_hours & OT fields
        s2.check_out_time = None
        recalculate_session(s2)
        self.assertIsNone(s2.total_hours)
        self.assertFalse(s2.is_early_checkout)
        self.assertEqual(s2.overtime_minutes, 0)
        self.assertEqual(s2.ot_status, "none")

    def test_3_admin_create_update_manual_entry_recalc_audit_and_clear(self):
        """Admin create/update/manual views recalculate hours, clear on checkout removal, and write AttendanceAuditLog."""
        self.client.force_login(self.admin)

        # 1. AdminAttendanceCreateView overnight 22:00 -> 02:00
        create_resp = self.client.post(
            reverse("admin_panel:attendance_create"),
            data={
                "employee": self.emp.pk,
                "date": "2026-12-19",
                "check_in_time": "2026-12-19T22:00",
                "check_out_time": "2026-12-20T02:00",
                "type": "office",
                "status": "on_time",
                "ot_status": "none",
            },
        )
        self.assertEqual(create_resp.status_code, 302)
        att = Attendance.objects.get(employee=self.emp, date=date(2026, 12, 19))
        self.assertEqual(att.total_hours, decimal.Decimal("4.00"))
        self.assertEqual(att.status, "late")

        # 2. AdminAttendanceUpdateView edits check_out -> recalculates + writes AttendanceAuditLog
        edit_resp = self.client.post(
            reverse("admin_panel:attendance_edit", kwargs={"pk": att.pk}),
            data={
                "employee": self.emp.pk,
                "date": "2026-12-19",
                "check_in_time": "2026-12-19T09:05",
                "check_out_time": "2026-12-19T19:00",
                "type": "office",
                "status": "late",
                "ot_status": "none",
            },
        )
        self.assertEqual(edit_resp.status_code, 302)
        att.refresh_from_db()
        self.assertEqual(att.total_hours, decimal.Decimal("9.92"))
        self.assertEqual(att.overtime_minutes, 60)
        self.assertEqual(att.ot_status, "pending")
        self.assertEqual(att.status, "on_time")

        audit = AttendanceAuditLog.objects.filter(attendance=att, action="admin_edit").first()
        self.assertIsNotNone(audit)
        self.assertEqual(audit.changed_by, self.admin)
        self.assertEqual(audit.old_check_out_time, datetime(2026, 12, 20, 2, 0, tzinfo=BD_TZ))
        self.assertEqual(audit.new_check_out_time, datetime(2026, 12, 19, 19, 0, tzinfo=BD_TZ))

        # 3. AdminAttendanceUpdateView removes check_out_time -> clears total_hours
        clear_resp = self.client.post(
            reverse("admin_panel:attendance_edit", kwargs={"pk": att.pk}),
            data={
                "employee": self.emp.pk,
                "date": "2026-12-19",
                "check_in_time": "2026-12-19T09:05",
                "check_out_time": "",
                "type": "office",
                "status": "on_time",
                "ot_status": "none",
            },
        )
        self.assertEqual(clear_resp.status_code, 302)
        att.refresh_from_db()
        self.assertIsNone(att.total_hours)
        self.assertEqual(att.overtime_minutes, 0)

        # 4. ManualEntryView creates record on another day and recalculates
        manual_resp = self.client.post(
            reverse("admin_panel:manual_entry"),
            data={
                "employee": self.emp.pk,
                "date": "2026-12-17",
                "check_in_time": "2026-12-17T09:30",
                "check_out_time": "2026-12-17T18:30",
                "type": "office",
                "status": "on_time",
                "admin_override_reason": "Manual log test",
            },
        )
        self.assertEqual(manual_resp.status_code, 302)
        m_att = Attendance.objects.get(employee=self.emp, date=date(2026, 12, 17))
        self.assertEqual(m_att.total_hours, decimal.Decimal("9.00"))
        self.assertEqual(m_att.status, "late")
        self.assertEqual(m_att.overtime_minutes, 30)

    def test_4_overlap_rejected_on_create_and_edit_and_disjoint_allowed(self):
        """Overlapping sessions are rejected on create & edit; back-to-back sessions succeed."""
        self.client.force_login(self.admin)
        d = date(2026, 12, 16)
        s1 = Attendance.objects.create(
            employee=self.emp,
            date=d,
            attendance_type="check_in",
            type="office",
            check_in_time=datetime(2026, 12, 16, 9, 0, tzinfo=BD_TZ),
            check_out_time=datetime(2026, 12, 16, 13, 0, tzinfo=BD_TZ),
            total_hours=decimal.Decimal("4.00"),
            status="on_time",
        )

        # Overlapping create rejected by AdminAttendanceForm
        f_overlap = AdminAttendanceForm(data={
            "employee": self.emp.pk,
            "date": "2026-12-16",
            "check_in_time": "2026-12-16T12:00",
            "check_out_time": "2026-12-16T16:00",
            "type": "office",
            "status": "on_time",
            "ot_status": "none",
        })
        self.assertFalse(f_overlap.is_valid())

        # Overlapping create rejected by ManualAttendanceForm
        m_overlap = ManualAttendanceForm(data={
            "employee": self.emp.pk,
            "date": "2026-12-16",
            "check_in_time": "2026-12-16T11:00",
            "check_out_time": "2026-12-16T14:00",
            "type": "office",
            "status": "on_time",
            "admin_override_reason": "Overlap test",
        })
        self.assertFalse(m_overlap.is_valid())

        # Back-to-back session (13:00 -> 18:00) allowed
        create_s2 = self.client.post(
            reverse("admin_panel:attendance_create"),
            data={
                "employee": self.emp.pk,
                "date": "2026-12-16",
                "check_in_time": "2026-12-16T13:00",
                "check_out_time": "2026-12-16T18:00",
                "type": "office",
                "status": "on_time",
                "ot_status": "none",
            },
        )
        self.assertEqual(create_s2.status_code, 302)
        s2 = Attendance.objects.filter(employee=self.emp, date=d).exclude(pk=s1.pk).get()

        # Editing s2 to overlap s1 rejected
        f_edit_overlap = AdminAttendanceForm(
            data={
                "employee": self.emp.pk,
                "date": "2026-12-16",
                "check_in_time": "2026-12-16T12:30",
                "check_out_time": "2026-12-16T18:00",
                "type": "office",
                "status": "on_time",
                "ot_status": "none",
            },
            instance=s2,
        )
        self.assertFalse(f_edit_overlap.is_valid())

        # Editing s1 in place (10:00 -> 13:00) without overlapping s2 allowed
        f_edit_ok = AdminAttendanceForm(
            data={
                "employee": self.emp.pk,
                "date": "2026-12-16",
                "check_in_time": "2026-12-16T10:00",
                "check_out_time": "2026-12-16T13:00",
                "type": "office",
                "status": "on_time",
                "ot_status": "none",
            },
            instance=s1,
        )
        self.assertTrue(f_edit_ok.is_valid(), f_edit_ok.errors)

    def test_5_lifecycle_approve_flows_use_recalculate_session(self):
        """Forgot-checkout HR approval and correction approval recalculate Decimal total_hours and OT/status."""
        d = date(2026, 12, 15)
        att = Attendance.objects.create(
            employee=self.emp,
            date=d,
            attendance_type="check_in",
            type="office",
            check_in_time=datetime(2026, 12, 15, 9, 5, tzinfo=BD_TZ),
            status="on_time",
        )
        f_req = ForgotCheckoutRequest.objects.create(
            attendance=att,
            reason="Forgot",
            status="pending_hr",
            check_out_time=datetime(2026, 12, 15, 19, 0, tzinfo=BD_TZ),
        )
        res_f = AttendanceLifecycleService.process_forgot_checkout(self.admin, f_req.pk, "approve")
        self.assertEqual(res_f["status"], "approved")
        att.refresh_from_db()
        self.assertIsInstance(att.total_hours, decimal.Decimal)
        self.assertEqual(att.total_hours, decimal.Decimal("9.92"))
        self.assertEqual(att.overtime_minutes, 60)
        self.assertEqual(att.ot_status, "pending")

        c_req = AttendanceCorrectionRequest.objects.create(
            attendance=att,
            reason="Actually came late, left early",
            check_in_time=datetime(2026, 12, 15, 9, 30, tzinfo=BD_TZ),
            check_out_time=datetime(2026, 12, 15, 16, 0, tzinfo=BD_TZ),
        )
        res_c = AttendanceLifecycleService.process_attendance_correction(self.admin, c_req.pk, "approve")
        self.assertEqual(res_c["status"], "approved")
        att.refresh_from_db()
        self.assertEqual(att.total_hours, decimal.Decimal("6.50"))
        self.assertTrue(att.is_early_checkout)
        self.assertEqual(att.overtime_minutes, 0)
        self.assertEqual(att.ot_status, "none")
        self.assertEqual(att.status, "late")

    def test_6_auto_closed_session_admin_overnight_edit_reflects_in_reports_and_audit(self):
        """Editing an auto-closed session to overnight 22:00->02:00 creates admin_edit audit and updates reports."""
        from unittest.mock import patch

        self.client.force_login(self.admin)
        d = date(2026, 12, 17)
        auto_out = datetime(2026, 12, 17, 23, 59, 59, tzinfo=BD_TZ)
        att = Attendance.objects.create(
            employee=self.emp,
            date=d,
            attendance_type="check_in",
            type="office",
            check_in_time=datetime(2026, 12, 17, 22, 0, tzinfo=BD_TZ),
            check_out_time=auto_out,
            total_hours=decimal.Decimal("2.00"),
            status="late",
            note="[Auto-closed: unclosed session from 17/12/2026]",
        )

        resp = self.client.post(
            reverse("admin_panel:attendance_edit", kwargs={"pk": att.pk}),
            data={
                "employee": self.emp.pk,
                "date": "2026-12-17",
                "check_in_time": "2026-12-17T22:00",
                "check_out_time": "2026-12-18T02:00",
                "type": "office",
                "status": "late",
                "ot_status": "none",
            },
        )
        self.assertEqual(resp.status_code, 302)
        att.refresh_from_db()
        self.assertEqual(att.check_out_time, datetime(2026, 12, 18, 2, 0, tzinfo=BD_TZ))
        self.assertEqual(att.total_hours, decimal.Decimal("4.00"))

        audit = AttendanceAuditLog.objects.filter(attendance=att, action="admin_edit").first()
        self.assertIsNotNone(audit)
        self.assertEqual(audit.old_check_out_time, auto_out)
        self.assertEqual(audit.new_check_out_time, datetime(2026, 12, 18, 2, 0, tzinfo=BD_TZ))

        frozen = datetime(2026, 12, 20, 12, 0, tzinfo=BD_TZ)
        with patch("django.utils.timezone.now", return_value=frozen):
            daily_row = get_daily_report_data(report_date=d, employee_id=self.emp.id)["rows"][0]
            self.assertEqual(daily_row["check_out_time_str"], "02:00:00 AM")
            self.assertEqual(daily_row["total_hours"], 4.0)
            self.assertEqual(daily_row["checkout_provenance"], "corrected")

            monthly_row = get_monthly_report_data(2026, 12, employee_id=self.emp.id)["rows"][0]
            self.assertEqual(monthly_row["day_calcs"][d]["check_out_time_str"], "02:00:00 AM")
            self.assertEqual(monthly_row["day_calcs"][d]["total_hours"], 4.0)
