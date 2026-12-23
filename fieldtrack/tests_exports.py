"""Every file people can take out of the system: text must not turn into a formula in Excel."""
import csv
import io
import re
from datetime import date
from pathlib import Path

from django.conf import settings
from django.test import SimpleTestCase
from django.urls import reverse
from openpyxl import load_workbook

from apps.crm.models import Account, Contact, Lead, Product, Quotation
from apps.crm.tests.test_pages import Records
from apps.employees.models import Department, Designation, Employee, EmployeeProfile
from apps.payroll.tests_run_concurrency import PayrollRunLockAndWorkflowTests
from apps.projects.models import ManpowerDeployment, Project, ProjectMaterial, ProjectTask, ProjectType

FORMULA = '=HYPERLINK("http://evil.example";"x")'
STARTS = ('=', '+', '-', '@', '\t', '\r')
NUMBER = re.compile(r'[+-][\d\s.,:()%-]*$')


def dangerous_cells(response):
    """Cells a spreadsheet would run. The second value: how often the text of the test was found at all."""
    content = b''.join(response.streaming_content) if response.streaming else response.content
    if content[:2] == b'PK':
        cells = [cell for sheet in load_workbook(io.BytesIO(content)).worksheets for row in sheet.iter_rows() for cell in row if cell.value is not None]
        return ([str(cell.value) for cell in cells if cell.data_type == 'f' and not re.match(r'=C\d+\+D\d+-1$', str(cell.value))],
                sum('HYPERLINK' in str(cell.value) for cell in cells))
    cells = [cell for row in csv.reader(io.StringIO(content.decode('utf-8-sig'))) for cell in row]
    return [cell for cell in cells if cell.startswith(STARTS) and not NUMBER.match(cell)], sum('HYPERLINK' in cell for cell in cells)


class ExportMixin:
    def check(self, url):
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200, url)
        bad, found = dangerous_cells(response)
        self.assertEqual(bad, [], url)
        self.assertGreater(found, 0, f'{url}: the text is not in the file, so this proves nothing')


class ExportTests(ExportMixin, Records):
    def setUp(self):
        super().setUp()
        Employee.objects.filter(pk=self.seller.pk).update(first_name=FORMULA)
        EmployeeProfile.objects.filter(master_employee=self.seller).update(full_name=FORMULA)
        for model, field in ((Lead, 'name'), (Account, 'name'), (Contact, 'name'), (Product, 'name'), (Quotation, 'subject')):
            model.objects.update(**{field: FORMULA})
        Department.objects.create(name=FORMULA, code='F')
        Designation.objects.create(name=FORMULA)
        self.project = Project.objects.create(name=FORMULA, client_name='C', location='L', project_type=ProjectType.objects.create(name='T'),
                                              start_date=date(2026, 1, 1))
        task = ProjectTask.objects.create(project=self.project, activity=FORMULA, order=1, planned_start=date(2026, 1, 1),
                                          planned_finish=date(2026, 1, 3), duration_days=3)
        ManpowerDeployment.objects.create(project=self.project, trade=FORMULA, date=date(2026, 1, 1), required_count=1)
        ProjectMaterial.objects.create(project=self.project, material_name=FORMULA, unit='pcs', required_qty=1)
        self.assertTrue(task.pk)
        self.client.force_login(self.boss)

    def test_crm_lists(self):
        for name in ('lead_list', 'account_list', 'contact_list', 'product_list', 'quotation_list', 'contract_list', 'ticket_list'):
            for kind in ('csv', 'xlsx'):
                with self.subTest(page=name, kind=kind):
                    self.check(reverse(f'crm:{name}') + f'?tab=all&export={kind}')

    def test_people(self):
        for name in ('employee', 'department', 'designation'):
            for kind in ('csv', 'xlsx'):
                with self.subTest(page=name, kind=kind):
                    self.check(reverse(f'employees:{name}_export_csv') + f'?format={kind}')

    def test_projects(self):
        for name in ('export_tasks_csv', 'export_manpower_csv', 'export_materials_csv', 'project_gantt_export'):
            with self.subTest(name):
                self.check(reverse(f'projects:{name}', args=[self.project.pk]))

    def test_attendance_and_leave(self):
        from datetime import datetime, timezone as zone
        from apps.attendance.models import Attendance, AttendanceAbsentLog
        from apps.leave.models import LeaveRequest, LeaveType
        day = date(2026, 3, 10)
        Attendance.objects.create(employee=self.seller.user.employee_profile, date=day, type='office', status='present',
                                  check_in_time=datetime(2026, 3, 10, 3, tzinfo=zone.utc), check_out_time=datetime(2026, 3, 10, 12, tzinfo=zone.utc))
        LeaveRequest.objects.create(employee=self.seller.user.employee_profile, start_date=day, end_date=day, status='approved', reason='x',
                                    leave_type=LeaveType.objects.first() or LeaveType.objects.create(name='Casual', category='casual', default_days_per_year=10))
        AttendanceAbsentLog.objects.create(employee=self.seller.user.employee_profile, date=date(2026, 3, 9))
        self.check(reverse('admin_panel:reports_absent_excel') + '?date_from=2026-03-01&date_to=2026-03-31')
        for query in ('', '?date_from=2026-03-01&date_to=2026-03-31', '?date_from=soon'):
            self.assertEqual(self.client.get(reverse('admin_panel:reports_absent_pdf') + query)['Content-Type'], 'application/pdf')
        span = '?date_from=2026-03-10&date_to=2026-03-10&month=3&year=2026'
        for name in ('attendance_export', 'reports_export_csv', 'reports_export_excel', 'reports_export_monthly_xlsx', 'reports_leave_export_csv',
                     'reports_leave_export_xlsx'):
            with self.subTest(name):
                self.check(reverse(f'admin_panel:{name}') + span)


class PayrollExportTests(ExportMixin, PayrollRunLockAndWorkflowTests):
    def test_payroll_files(self):
        Employee.objects.filter(pk=self.emp.pk).update(first_name=FORMULA)
        self.emp.refresh_from_db()
        run, _ = self._create_review_run_and_calc()
        self.client.force_login(self.admin)
        for name in ('payroll_register_export', 'bank_report_export', 'cash_report_export'):
            for kind in ('csv', 'excel'):
                with self.subTest(page=name, kind=kind):
                    response = self.client.get(reverse(f'payroll:{name}', args=[run.pk, kind]))
                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(dangerous_cells(response)[0], [])
        self.check(reverse('payroll:payroll_register_export', args=[run.pk, 'csv']))


for _name in [name for name in dir(PayrollRunLockAndWorkflowTests) if name.startswith('test_')]:
    setattr(PayrollExportTests, _name, None)  # only the fixture is wanted here


class OneSanitiserTests(SimpleTestCase):
    def test_files_are_written_through_the_shared_functions(self):
        """A new export that uses csv.writer or Workbook.save directly fails here."""
        found = []
        for path in Path(settings.BASE_DIR, 'apps').rglob('*.py'):
            name = path.relative_to(settings.BASE_DIR).as_posix()
            if 'test' in name:
                continue
            source = path.read_text(encoding='utf-8')
            if re.search(r'csv\.(writer|DictWriter)\(|\b(?:wb|book|workbook)\.save\(', source):
                found.append(name)
        self.assertEqual(found, [])
