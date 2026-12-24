"""Writing CSV and Excel files that hold text typed by people.

A cell that starts with = + - or @ is run as a formula when the file is opened. ``csv_writer`` and
``save_workbook`` take the place of ``csv.writer`` and ``Workbook.save`` and turn such text back into text.
"""
import csv
import re

DANGEROUS = ('=', '+', '-', '@', '\t', '\r')
HARMLESS = re.compile(r'[+-][\d\s.,:()%-]*$')  # -12.50, +8801711000001 or a lone dash
OWN_FORMULA = re.compile(r'=C\d+\+D\d+-1$')  # the end date in the Gantt sheet


def safe_text(value):
    if isinstance(value, str) and value.startswith(DANGEROUS) and not HARMLESS.match(value):
        return "'" + value
    return value


class _SafeWriter:
    def __init__(self, writer):
        self._writer = writer

    def writerow(self, row):
        return self._writer.writerow([safe_text(value) for value in row])

    def writerows(self, rows):
        for row in rows:
            self.writerow(row)


def csv_writer(target, **options):
    return _SafeWriter(csv.writer(target, **options))


def save_workbook(book, target):
    if book.write_only:  # its rows are already gone to disk: they have to pass through safe_text before they are added
        return book.save(target)
    for sheet in book.worksheets:
        for row in sheet.iter_rows():
            for cell in row:
                if cell.data_type == 'f' and not OWN_FORMULA.match(str(cell.value)):
                    cell.data_type = 's'
    book.save(target)
