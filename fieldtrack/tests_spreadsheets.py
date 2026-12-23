import csv
import io

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.urls import reverse
from openpyxl import Workbook, load_workbook

from apps.employees.models import Department
from fieldtrack.spreadsheets import csv_writer, save_workbook


class SpreadsheetTests(SimpleTestCase):
    def test_csv_text_is_not_a_formula_and_numbers_stay(self):
        out = io.StringIO()
        csv_writer(out).writerows([['=HYPERLINK("x")', '@SUM(1)', '-2+3+cmd|x', '+8801711000001', '-12.50', '-', 'Rahim', None, 5]])
        self.assertEqual(next(csv.reader(io.StringIO(out.getvalue()))),
                         ['\'=HYPERLINK("x")', "'@SUM(1)", "'-2+3+cmd|x", '+8801711000001', '-12.50', '-', 'Rahim', '', '5'])

    def test_excel_text_is_not_a_formula_but_the_gantt_dates_are(self):
        book, out = Workbook(), io.BytesIO()
        book.active.append(['=HYPERLINK("x")', '=C5+D5-1', 7])
        save_workbook(book, out)
        cells = load_workbook(io.BytesIO(out.getvalue())).active[1]
        self.assertEqual([(cell.value, cell.data_type) for cell in cells], [('=HYPERLINK("x")', 's'), ('=C5+D5-1', 'f'), (7, 'n')])


class ListExportTests(TestCase):
    def test_every_export_button_gives_a_file(self):
        owner = get_user_model().objects.create_superuser(email='owner@example.test', password='x')
        Department.objects.create(name='=Sales', code='SAL')
        self.client.force_login(owner)
        for name in ('employee', 'department', 'designation'):
            url = reverse(f'employees:{name}_export_csv')
            self.assertEqual(self.client.get(url)['Content-Type'], 'text/csv')
            book = load_workbook(io.BytesIO(self.client.get(url + '?format=xlsx').content))
            self.assertGreaterEqual(book.active.max_row, 1)
        self.assertIn("'=Sales", self.client.get(reverse('employees:department_export_csv')).content.decode())
