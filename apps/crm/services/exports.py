"""One way to write tables to files, so CSV, XLSX and PDF always hold the same rows."""
import io
from datetime import date, datetime
from decimal import Decimal

from django.http import HttpResponse, StreamingHttpResponse
from django.utils import timezone

from fieldtrack.spreadsheets import csv_writer, safe_text, save_workbook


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
    writer = csv_writer(out)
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
    save_workbook(book, out)
    return out.getvalue()


def stream_csv(name, header, rows):
    """A CSV file written while it is sent, so a long table needs no more memory than a short one."""
    def lines():
        out = io.StringIO('\ufeff')  # the mark lets Excel read Bangla
        out.seek(0, io.SEEK_END)
        writer = csv_writer(out)
        writer.writerow(header)
        for number, row in enumerate(rows, 1):
            writer.writerow([f'{value:%Y-%m-%d %H:%M}' if isinstance(value, datetime) else value for value in map(plain, row)])
            if number % 500 == 0:
                yield out.getvalue()
                out.seek(0), out.truncate()
        yield out.getvalue()
    result = StreamingHttpResponse((text.encode('utf-8') for text in lines()), content_type='text/csv; charset=utf-8')
    result['Content-Disposition'] = f'attachment; filename="{name}-{timezone.localdate():%Y%m%d}.csv"'
    result['Cache-Control'] = 'private, no-store'
    return result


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
