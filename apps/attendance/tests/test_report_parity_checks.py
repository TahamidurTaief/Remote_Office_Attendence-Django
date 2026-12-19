import csv
import datetime
import decimal
import io
import sys
import types
from datetime import date, timedelta
from unittest.mock import patch

import openpyxl
from django.contrib.auth import get_user_model
from django.db import connection
from django.test import RequestFactory, TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from pypdf import PdfReader

from apps.admin_panel.views import (
    DailyReportView,
    EmployeeDayDetailView,
    EmployeeReportView,
    ExportReportCSVView,
    ExportReportExcelView,
    ExportReportPDFView,
    export_individual_pdf,
    export_individual_xlsx,
    export_monthly_csv,
    export_monthly_xlsx,
)
from apps.attendance.models import (
    Attendance,
    AttendanceCorrectionRequest,
    AttendanceLocation,
)
from apps.attendance.reporting_service import (
    BD_TZ,
    get_daily_report_data,
    get_monthly_report_data,
)
from apps.branches.models import Branch, Holiday, OfficeSchedule
from apps.employees.models import Employee, EmployeeProfile
from apps.leave.models import LeaveRequest, LeaveType

User = get_user_model()


def _build_googleapiclient_stubs():
    """Returns isolated module stubs for local test environments lacking google-api-python-client."""
    if 'googleapiclient' in sys.modules:
        return {}
    ga = types.ModuleType('googleapiclient')
    ga_disc = types.ModuleType('googleapiclient.discovery')
    ga_disc.build = lambda *a, **kw: None
    ga_http = types.ModuleType('googleapiclient.http')
    ga_http.MediaFileUpload = object
    g_oauth = types.ModuleType('google.oauth2')
    g_sa = types.ModuleType('google.oauth2.service_account')
    g_sa.Credentials = object
    stubs = {
        'googleapiclient': ga,
        'googleapiclient.discovery': ga_disc,
        'googleapiclient.http': ga_http,
        'google.oauth2': g_oauth,
        'google.oauth2.service_account': g_sa,
    }
    if 'google' not in sys.modules:
        stubs['google'] = types.ModuleType('google')
    return stubs


class ReportParityChecksTest(TestCase):
    """Five focused parity checks across HTML, Detail, PDF, XLSX, and CSV."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        stubs = _build_googleapiclient_stubs()
        if stubs:
            patcher = patch.dict(sys.modules, stubs)
            patcher.start()
            cls.addClassCleanup(patcher.stop)

    @classmethod
    def setUpTestData(cls):
        cls.branch = Branch.objects.create(name='Dhaka HQ', latitude=23.8103, longitude=90.4125)
        OfficeSchedule.objects.update_or_create(
            branch=cls.branch,
            defaults={
                'office_start_time': datetime.time(9, 0),
                'office_end_time': datetime.time(18, 0),
            },
        )
        cls.admin = User.objects.create_superuser(
            email='parity_admin@example.com',
            password='password123',
        )

    def setUp(self):
        self.factory = RequestFactory()
        self.frozen_now = timezone.make_aware(datetime.datetime(2026, 10, 20, 12, 0, 0), BD_TZ)

    def _make_emp(self, code, name):
        user = User.objects.create_user(
            email=f'{code.lower()}@example.com',
            password='password123',
            role='staff',
        )
        master = Employee.objects.create(
            user=user,
            employee_number=code,
            first_name=name,
            last_name='User',
            joined_date=date(2025, 1, 1),
        )
        profile = EmployeeProfile.objects.create(
            user=user,
            master_employee=master,
            employee_id=code,
            full_name=f'{name} User',
            phone=f'+88017{abs(hash(code)) % 100000000:08d}',
            branch=self.branch,
            is_active=True,
            joined_date=date(2025, 1, 1),
        )
        return profile

    def _bd(self, d, hh, mm, ss=0):
        return timezone.make_aware(datetime.datetime(d.year, d.month, d.day, hh, mm, ss), BD_TZ)

    def test_1_genuine_punches_parity(self):
        """1. Genuine office check-in & check-out match across all report surfaces in 12h Asia/Dhaka."""
        d = date(2026, 10, 12)  # Monday
        emp = self._make_emp('PAR-001', 'Genuine')
        att = Attendance.objects.create(
            employee=emp,
            date=d,
            attendance_type='check_in',
            type='office',
            status='on_time',
            check_in_time=self._bd(d, 9, 15, 10),
            check_out_time=self._bd(d, 18, 5, 20),
            total_hours=decimal.Decimal('8.84'),
        )
        AttendanceLocation.objects.create(
            attendance=att, event='check_out', latitude=23.81, longitude=90.41, accuracy=10.0,
            timestamp=self._bd(d, 18, 5, 20),
        )

        with patch('django.utils.timezone.now', return_value=self.frozen_now):
            daily = get_daily_report_data(report_date=d, employee_id=emp.id)
            row = daily['rows'][0]
            self.assertEqual(row['check_in_time_str'], '09:15:10 AM')
            self.assertEqual(row['check_out_time_str'], '06:05:20 PM')
            self.assertEqual(row['checkout_provenance'], 'genuine')
            self.assertEqual(row['total_hours'], 8.84)

            # Daily HTML, Employee HTML, Day Detail HTML
            req_d = self.factory.get(f'/admin-panel/reports/daily/?date={d}&employee={emp.id}')
            req_d.user = self.admin
            daily_html = DailyReportView.as_view()(req_d).content.decode('utf-8')
            self.assertIn('09:15:10 AM', daily_html)
            self.assertIn('06:05:20 PM', daily_html)

            req_e = self.factory.get(f'/admin-panel/reports/employee/{emp.id}/?year=2026&month=10')
            req_e.user = self.admin
            emp_html = EmployeeReportView.as_view()(req_e, pk=emp.id).content.decode('utf-8')
            self.assertIn('09:15:10 AM', emp_html)
            self.assertIn('06:05:20 PM', emp_html)

            req_det = self.factory.get(f'/admin-panel/reports/employee/{emp.id}/day/{d}/')
            req_det.user = self.admin
            det_html = EmployeeDayDetailView.as_view()(req_det, pk=emp.id, date_str=d.isoformat()).content.decode('utf-8')
            self.assertIn('09:15:10 AM', det_html)
            self.assertIn('06:05:20 PM', det_html)

            # Daily CSV & XLSX & PDF
            req_csv = self.factory.get(f'/admin-panel/reports/export/csv/?date={d}&employee={emp.id}')
            req_csv.user = self.admin
            csv_rows = list(csv.reader(io.StringIO(ExportReportCSVView.as_view()(req_csv).content.decode('utf-8-sig'))))
            self.assertEqual(csv_rows[1][4], '09:15:10 AM')
            self.assertEqual(csv_rows[1][5], '06:05:20 PM')
            self.assertEqual(csv_rows[1][6], '8.84')

            req_xl = self.factory.get(f'/admin-panel/reports/export/excel/?date={d}&employee={emp.id}')
            req_xl.user = self.admin
            ws = openpyxl.load_workbook(io.BytesIO(ExportReportExcelView.as_view()(req_xl).content)).active
            self.assertEqual(ws.cell(row=5, column=5).value, '09:15:10 AM')
            self.assertEqual(ws.cell(row=5, column=6).value, '06:05:20 PM')
            self.assertEqual(ws.cell(row=5, column=7).value, '8.84h')

            req_pdf = self.factory.get(f'/admin-panel/reports/export/pdf/?date={d}&employee={emp.id}')
            req_pdf.user = self.admin
            pdf_text = ' '.join((p.extract_text() or '') for p in PdfReader(io.BytesIO(ExportReportPDFView.as_view()(req_pdf).content)).pages)
            self.assertIn('09:15:10 AM', pdf_text)
            self.assertIn('06:05:20 PM', pdf_text)
            self.assertIn('8.84h', pdf_text)

            # Individual PDF & XLSX
            req_ipdf = self.factory.get(f'/admin-panel/reports/export/?employee={emp.id}&year=2026&month=10&format=pdf')
            req_ipdf.user = self.admin
            ipdf_text = ' '.join((p.extract_text() or '') for p in PdfReader(io.BytesIO(export_individual_pdf(req_ipdf, emp.id, 2026, 10).content)).pages)
            self.assertIn('09:15:10 AM', ipdf_text)
            self.assertIn('06:05:20 PM', ipdf_text)

            req_ixl = self.factory.get(f'/admin-panel/reports/export/?employee={emp.id}&year=2026&month=10&format=xlsx')
            req_ixl.user = self.admin
            iws = openpyxl.load_workbook(io.BytesIO(export_individual_xlsx(req_ixl, emp.id, 2026, 10).content)).active
            d_row = next(r for r in range(5, iws.max_row + 1) if iws.cell(row=r, column=1).value == d.isoformat())
            self.assertEqual(iws.cell(row=d_row, column=3).value, '09:15:10 AM')
            self.assertEqual(iws.cell(row=d_row, column=4).value, '06:05:20 PM')
            self.assertEqual(iws.cell(row=d_row, column=5).value, '8.84h')

    def test_2_auto_close_system_closure_parity(self):
        """2. Unverified system auto-close never leaks fabricated checkout/hours and marks System Closed."""
        d = date(2026, 10, 13)
        emp = self._make_emp('PAR-002', 'AutoClose')
        Attendance.objects.create(
            employee=emp,
            date=d,
            attendance_type='check_in',
            type='office',
            status='on_time',
            check_in_time=self._bd(d, 9, 5, 0),
            check_out_time=self._bd(d, 18, 0, 0),
            total_hours=decimal.Decimal('8.92'),
            note='[Auto-closed: unclosed session from 13/10/2026]',
        )

        with patch('django.utils.timezone.now', return_value=self.frozen_now):
            daily = get_daily_report_data(report_date=d, employee_id=emp.id)
            row = daily['rows'][0]
            self.assertEqual(row['check_in_time_str'], '09:05:00 AM')
            self.assertIsNone(row['check_out_time'])
            self.assertEqual(row['total_hours'], 0.0)
            self.assertTrue(row['is_incomplete_total'])
            self.assertEqual(row['checkout_provenance'], 'system_closed')
            self.assertIn('System Closed', row['status_display'])

            req_csv = self.factory.get(f'/admin-panel/reports/export/csv/?date={d}&employee={emp.id}')
            req_csv.user = self.admin
            csv_rows = list(csv.reader(io.StringIO(ExportReportCSVView.as_view()(req_csv).content.decode('utf-8-sig'))))
            self.assertEqual(csv_rows[1][4], '09:05:00 AM')
            self.assertEqual(csv_rows[1][5], '—')
            self.assertEqual(csv_rows[1][6], '0.00 (Incomplete)')
            self.assertIn('System Closed', csv_rows[1][8])

            req_xl = self.factory.get(f'/admin-panel/reports/export/excel/?date={d}&employee={emp.id}')
            req_xl.user = self.admin
            ws = openpyxl.load_workbook(io.BytesIO(ExportReportExcelView.as_view()(req_xl).content)).active
            self.assertEqual(ws.cell(row=5, column=6).value, '—')
            self.assertEqual(ws.cell(row=5, column=7).value, '0.00h (Incomplete)')
            self.assertIn('System Closed', ws.cell(row=5, column=9).value)

            req_pdf = self.factory.get(f'/admin-panel/reports/export/pdf/?date={d}&employee={emp.id}')
            req_pdf.user = self.admin
            pdf_text = ' '.join((p.extract_text() or '') for p in PdfReader(io.BytesIO(ExportReportPDFView.as_view()(req_pdf).content)).pages)
            self.assertNotIn('06:00:00 PM', pdf_text)
            self.assertIn('0.00h (Incomplete)', pdf_text)

            req_det = self.factory.get(f'/admin-panel/reports/employee/{emp.id}/day/{d}/')
            req_det.user = self.admin
            det_html = EmployeeDayDetailView.as_view()(req_det, pk=emp.id, date_str=d.isoformat()).content.decode('utf-8')
            self.assertNotIn('06:00:00 PM', det_html)
            self.assertIn('System Closed', det_html)

    def test_3_approved_correction_parity(self):
        """3. Approved checkout correction overrides auto-close marker across all surfaces."""
        d = date(2026, 10, 14)
        emp = self._make_emp('PAR-003', 'Corrected')
        corrected_co = self._bd(d, 19, 30, 0)
        att = Attendance.objects.create(
            employee=emp,
            date=d,
            attendance_type='check_in',
            type='office',
            status='on_time',
            check_in_time=self._bd(d, 9, 0, 0),
            check_out_time=corrected_co,
            total_hours=decimal.Decimal('10.50'),
            note='[Auto-closed: unclosed session from 14/10/2026] | Approved correction',
        )
        corr = AttendanceCorrectionRequest.objects.create(
            attendance=att,
            check_out_time=corrected_co,
            reason='Forgot to punch out',
            status='approved',
            reviewed_by=self.admin,
            reviewed_at=self._bd(d + timedelta(days=1), 10, 0, 0),
        )

        with patch('django.utils.timezone.now', return_value=self.frozen_now):
            daily = get_daily_report_data(report_date=d, employee_id=emp.id)
            row = daily['rows'][0]
            self.assertEqual(row['check_in_time_str'], '09:00:00 AM')
            self.assertEqual(row['check_out_time_str'], '07:30:00 PM')
            self.assertEqual(row['total_hours'], 10.5)
            self.assertFalse(row['is_incomplete_total'])
            self.assertEqual(row['checkout_provenance'], 'corrected')
            self.assertEqual(row['checkout_approval_ref'], f'Correction#{corr.id}')
            self.assertIn(f'Approved Correction: Correction#{corr.id}', row['status_display'])

            req_det = self.factory.get(f'/admin-panel/reports/employee/{emp.id}/day/{d}/')
            req_det.user = self.admin
            det_html = EmployeeDayDetailView.as_view()(req_det, pk=emp.id, date_str=d.isoformat()).content.decode('utf-8')
            self.assertIn('07:30:00 PM', det_html)
            self.assertIn(f'Approved Correction: Correction#{corr.id}', det_html)

            req_xl = self.factory.get(f'/admin-panel/reports/export/excel/?date={d}&employee={emp.id}')
            req_xl.user = self.admin
            ws = openpyxl.load_workbook(io.BytesIO(ExportReportExcelView.as_view()(req_xl).content)).active
            self.assertEqual(ws.cell(row=5, column=6).value, '07:30:00 PM')
            self.assertEqual(ws.cell(row=5, column=7).value, '10.50h')
            self.assertIn(f'Correction#{corr.id}', ws.cell(row=5, column=9).value)

    def test_4_holiday_attendance_and_status_separation_parity(self):
        """4. Holiday attendance shows verified In/Out; unworked Holiday/Leave/Absent keep '—' in In/Out."""
        d = date(2026, 10, 15)
        Holiday.objects.create(name='Special Holiday', date=d, branch=self.branch)

        emp_worked = self._make_emp('PAR-004W', 'HolidayWorker')
        emp_off = self._make_emp('PAR-004H', 'HolidayOff')
        emp_leave = self._make_emp('PAR-004L', 'OnLeave')

        att = Attendance.objects.create(
            employee=emp_worked,
            date=d,
            attendance_type='check_in',
            type='office',
            status='on_time',
            check_in_time=self._bd(d, 10, 5, 0),
            check_out_time=self._bd(d, 14, 35, 0),
            total_hours=decimal.Decimal('4.50'),
        )
        AttendanceLocation.objects.create(
            attendance=att, event='check_out', latitude=23.81, longitude=90.41, accuracy=10.0,
            timestamp=self._bd(d, 14, 35, 0),
        )
        d_work = date(2026, 10, 14)  # Wednesday (working day)
        lt = LeaveType.objects.create(name='Casual', default_days_per_year=10)
        LeaveRequest.objects.create(
            employee=emp_leave, leave_type=lt, start_date=d_work, end_date=d, reason='Personal', status='approved'
        )

        with patch('django.utils.timezone.now', return_value=self.frozen_now):
            daily = get_daily_report_data(report_date=d)
            by_id = {r['employee'].employee_id: r for r in daily['rows']}

            # Holiday worker: verified timestamps preserved; holiday skips late recomputation -> 'Worked on Holiday'
            self.assertTrue(by_id['PAR-004W']['is_present'])
            self.assertEqual(by_id['PAR-004W']['check_in_time_str'], '10:05:00 AM')
            self.assertEqual(by_id['PAR-004W']['check_out_time_str'], '02:35:00 PM')
            self.assertEqual(by_id['PAR-004W']['total_hours'], 4.5)
            self.assertEqual(by_id['PAR-004W']['status_display'], 'Worked on Holiday')
            self.assertFalse(by_id['PAR-004W']['is_late'])

            # Holiday off & leave spanning holiday: on holiday date d, both show Holiday (leave counted only on d_work)
            self.assertEqual(by_id['PAR-004H']['check_in_time_str'], '—')
            self.assertEqual(by_id['PAR-004H']['check_out_time_str'], '—')
            self.assertEqual(by_id['PAR-004H']['status_display'], 'Holiday')

            self.assertEqual(by_id['PAR-004L']['check_in_time_str'], '—')
            self.assertEqual(by_id['PAR-004L']['check_out_time_str'], '—')
            self.assertEqual(by_id['PAR-004L']['status_display'], 'Holiday')

            daily_work = get_daily_report_data(report_date=d_work, employee_id=emp_leave.id)
            self.assertEqual(daily_work['rows'][0]['status_display'], 'On Leave')

            # XLSX & Monthly XLSX (In/Out '—' only, no merged status, linked Daily Status sheet) & Monthly CSV parity
            req_xl = self.factory.get(f'/admin-panel/reports/export/excel/?date={d}')
            req_xl.user = self.admin
            ws = openpyxl.load_workbook(io.BytesIO(ExportReportExcelView.as_view()(req_xl).content)).active
            xl_by_id = {ws.cell(row=r, column=3).value: r for r in range(5, ws.max_row + 1)}
            self.assertEqual(ws.cell(row=xl_by_id['PAR-004H'], column=5).value, '—')
            self.assertEqual(ws.cell(row=xl_by_id['PAR-004H'], column=6).value, '—')
            self.assertEqual(ws.cell(row=xl_by_id['PAR-004H'], column=9).value, 'Holiday')
            self.assertEqual(ws.cell(row=xl_by_id['PAR-004L'], column=5).value, '—')
            self.assertEqual(ws.cell(row=xl_by_id['PAR-004L'], column=9).value, 'Holiday')
            self.assertIn('Worked on Holiday', ws.cell(row=xl_by_id['PAR-004W'], column=9).value)

            req_mxl = self.factory.get('/admin-panel/reports/export/?year=2026&month=10&format=xlsx')
            req_mxl.user = self.admin
            mwb = openpyxl.load_workbook(io.BytesIO(export_monthly_xlsx(req_mxl).content))
            mws = mwb.active
            self.assertIn('Daily Status', mwb.sheetnames)
            msws = mwb['Daily Status']
            day15_col_in = 3 + (14 * 2)
            m_row_h = next(r for r in range(4, mws.max_row) if 'HolidayOff' in str(mws.cell(row=r, column=2).value or ''))
            self.assertEqual(mws.cell(row=m_row_h, column=day15_col_in).value, '—')
            self.assertEqual(mws.cell(row=m_row_h, column=day15_col_in + 1).value, '—')
            # No merged cells on data rows (>= 4) in main In/Out matrix
            self.assertFalse(any(rng.min_row >= 4 for rng in mws.merged_cells.ranges))
            ms_row_h = next(r for r in range(3, msws.max_row + 1) if msws.cell(row=r, column=3).value == 'PAR-004H')
            ms_row_w = next(r for r in range(3, msws.max_row + 1) if msws.cell(row=r, column=3).value == 'PAR-004W')
            self.assertEqual(msws.cell(row=ms_row_h, column=4 + 14).value, 'Holiday')
            self.assertIn('Worked on Holiday', msws.cell(row=ms_row_w, column=4 + 14).value)

            req_mcsv = self.factory.get('/admin-panel/reports/export/?year=2026&month=10&format=csv')
            req_mcsv.user = self.admin
            mcsv_rows = list(csv.reader(io.StringIO(export_monthly_csv(req_mcsv).content.decode('utf-8-sig'))))
            # Day 15 has In, Out, Status columns
            day15_in_idx = mcsv_rows[0].index('Day 15 In')
            h_row = next(r for r in mcsv_rows[1:] if 'HolidayOff' in r[1])
            self.assertEqual(h_row[day15_in_idx], '—')
            self.assertEqual(h_row[day15_in_idx + 1], '—')
            self.assertEqual(h_row[day15_in_idx + 2], 'Holiday')

    def test_5_mixed_and_incomplete_sessions_parity(self):
        """5. Mixed completed+open office sessions + earlier field visit: separate timestamps, preserve 4.00h (Incomplete), bounded queries."""
        d = date(2026, 10, 18)  # Sunday (working day)
        emp = self._make_emp('PAR-005', 'Mixed')

        # Earlier field visit at 08:30:00 AM (must NOT overwrite office In)
        Attendance.objects.create(
            employee=emp,
            date=d,
            attendance_type='field_visit',
            type='field_visit',
            status='on_time',
            visit_title='Morning Client',
            check_in_time=self._bd(d, 8, 30, 0),
        )
        # Completed office session 09:00:00 AM - 01:00:00 PM (4.00h)
        s1 = Attendance.objects.create(
            employee=emp,
            date=d,
            attendance_type='check_in',
            type='office',
            status='on_time',
            check_in_time=self._bd(d, 9, 0, 0),
            check_out_time=self._bd(d, 13, 0, 0),
            total_hours=decimal.Decimal('4.00'),
        )
        AttendanceLocation.objects.create(
            attendance=s1, event='check_out', latitude=23.81, longitude=90.41, accuracy=10.0,
            timestamp=self._bd(d, 13, 0, 0),
        )
        # Open office session 02:00:00 PM - None
        Attendance.objects.create(
            employee=emp,
            date=d,
            attendance_type='check_in',
            type='office',
            status='on_time',
            check_in_time=self._bd(d, 14, 0, 0),
            check_out_time=None,
        )

        with patch('django.utils.timezone.now', return_value=self.frozen_now):
            daily = get_daily_report_data(report_date=d, employee_id=emp.id)
            row = daily['rows'][0]
            self.assertEqual(row['check_in_time_str'], '09:00:00 AM')
            self.assertIsNone(row['check_out_time'])
            self.assertEqual(row['field_visit_time_str'], '08:30:00 AM')
            self.assertEqual(row['total_hours'], 4.0)
            self.assertTrue(row['is_incomplete_total'])
            self.assertIn('Missing Checkout', row['status_display'])

            # XLSX, CSV, PDF all show 09:00:00 AM In, '—' Out, 4.00h (Incomplete), Field Visit: 08:30:00 AM
            req_xl = self.factory.get(f'/admin-panel/reports/export/excel/?date={d}&employee={emp.id}')
            req_xl.user = self.admin
            ws = openpyxl.load_workbook(io.BytesIO(ExportReportExcelView.as_view()(req_xl).content)).active
            self.assertEqual(ws.cell(row=5, column=5).value, '09:00:00 AM')
            self.assertEqual(ws.cell(row=5, column=6).value, '—')
            self.assertEqual(ws.cell(row=5, column=7).value, '4.00h (Incomplete)')
            self.assertIn('Field Visit: 08:30:00 AM', ws.cell(row=5, column=10).value)

            req_pdf = self.factory.get(f'/admin-panel/reports/export/pdf/?date={d}&employee={emp.id}')
            req_pdf.user = self.admin
            pdf_text = ' '.join((p.extract_text() or '') for p in PdfReader(io.BytesIO(ExportReportPDFView.as_view()(req_pdf).content)).pages)
            self.assertIn('09:00:00 AM', pdf_text)
            self.assertIn('4.00h (Incomplete)', pdf_text)
            self.assertIn('08:30:00 AM', pdf_text)

            # Bounded query count check: 1 employee vs 15 employees
            with CaptureQueriesContext(connection) as ctx_small:
                get_daily_report_data(report_date=d)
            for i in range(14):
                self._make_emp(f'PAR-B{i:02d}', f'Bulk{i}')
            with CaptureQueriesContext(connection) as ctx_large:
                get_daily_report_data(report_date=d)
            self.assertEqual(len(ctx_small), len(ctx_large))
