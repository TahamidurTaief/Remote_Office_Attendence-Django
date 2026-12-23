"""One way to write tables to files, so CSV, XLSX and PDF always hold the same rows."""
import csv
import io
from datetime import date, datetime
from decimal import Decimal

from django.http import HttpResponse
from django.utils import timezone

DANGEROUS = ('=', '+', '-', '@', '\t', '\r')


def safe_text(value):
    """Spreadsheets run text starting with these characters as a formula; a leading apostrophe stops that."""
    return f"'{value}" if value and value[0] in DANGEROUS else value


def plain(value):
    if value is None:
        return ''
    if isinstance(value, bool):
        return 'Yes' if value else 'No'
    if isinstance(value, datetime):
        return timezone.localtime(value).replace(tzinfo=None) if timezone.is_aware(value) else value
    if isinstance(value, (int, float, Decimal, date)):
        return value
    return safe_text(str(value))


def csv_bytes(header, rows):
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(header)
    for row in rows:
        writer.writerow([f'{value:%Y-%m-%d %H:%M}' if isinstance(value, datetime) else value for value in map(plain, row)])
    return ('\ufeff' + out.getvalue()).encode('utf-8')  # the mark lets Excel read Bangla


def xlsx_bytes(header, rows, title='Export'):
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Font
    book = Workbook(write_only=True)
    sheet = book.create_sheet(title[:31])
    sheet.freeze_panes = 'A2'
    head = []
    for text in header:
        cell = WriteOnlyCell(sheet, value=text)
        cell.font = Font(bold=True)
        head.append(cell)
    sheet.append(head)
    for row in rows:
        sheet.append([float(value) if isinstance(value, Decimal) else value for value in map(plain, row)])
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def response(kind, name, header, rows):
    stamp = f'{timezone.localdate():%Y%m%d}'
    if kind == 'xlsx':
        content, content_type = xlsx_bytes(header, rows, name), \
            'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    elif kind == 'pdf':
        from .pdf import table_pdf
        content, content_type = table_pdf(name.replace('_', ' ').capitalize(), header, rows), 'application/pdf'
    else:
        content, content_type = csv_bytes(header, rows), 'text/csv; charset=utf-8'
    result = HttpResponse(content, content_type=content_type)
    result['Content-Disposition'] = f'attachment; filename="{name}-{stamp}.{kind}"'
    result['Cache-Control'] = 'private, no-store'
    return result
