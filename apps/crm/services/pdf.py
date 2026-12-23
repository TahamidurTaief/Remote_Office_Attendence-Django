"""Quotation letter and report tables as PDF. Uses the Bangla-capable font of the attendance reports."""
import io
from html import escape

from django.core.files.storage import default_storage
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import Image, KeepTogether, LongTable, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from apps.accounts.templatetags.ui_tags import ft_date, money
from apps.attendance.pdf_export import init_pdf_fonts
from apps.tenants.app_settings import company_profile

from ..phones import display_phone
from .totals import amount_in_words, line_total

INK, MUTED, RULE, SHADE = (colors.HexColor(value) for value in ('#0F172A', '#64748B', '#CBD5E1', '#F1F5F9'))


def _styles():
    regular, bold = init_pdf_fonts()

    def style(name, size=9, **extra):
        extra.setdefault('fontName', regular)
        extra.setdefault('textColor', INK)
        return ParagraphStyle(name, fontSize=size, leading=size * 1.35, shaping=regular not in ('Helvetica',), **extra)
    return {
        'text': style('text'), 'small': style('small', 7.5, textColor=MUTED), 'right': style('right', alignment=2),
        'head': style('head', 8, textColor=MUTED, fontName=bold), 'headright': style('headright', 8, textColor=MUTED, alignment=2),
        'title': style('title', 17, fontName=bold), 'company': style('company', 12, fontName=bold),
        'total': style('total', 11, alignment=2, fontName=bold), 'strong': style('strong', 10, fontName=bold),
    }


def _p(text, style):
    return Paragraph(escape(str(text or '')).replace('\n', '<br/>'), style)


def _number(value):
    return f'{value:f}'.rstrip('0').rstrip('.') if '.' in f'{value:f}' else f'{value:f}'


def _footer(text):
    def draw(canvas, doc):
        canvas.saveState()
        canvas.setFont(init_pdf_fonts()[0], 7.5)
        canvas.setFillColor(MUTED)
        canvas.drawString(doc.leftMargin, 9 * mm, text[:120])
        canvas.drawRightString(doc.pagesize[0] - doc.rightMargin, 9 * mm, f'Page {canvas.getPageNumber()}')
        canvas.restoreState()
    return draw


def _logo(company):
    if company['logo'] and default_storage.exists(company['logo']):
        try:
            with default_storage.open(company['logo']) as handle:
                image = Image(io.BytesIO(handle.read()))
            scale = min(45 * mm / image.imageWidth, 16 * mm / image.imageHeight)
            image.drawWidth, image.drawHeight, image.hAlign = image.imageWidth * scale, image.imageHeight * scale, 'LEFT'
            return image
        except Exception:  # a broken logo file must not stop a quotation
            return None
    return None


def quotation_pdf(quote):
    styles, company = _styles(), company_profile(quote.tenant)
    out = io.BytesIO()
    doc = SimpleDocTemplate(out, pagesize=A4, leftMargin=16 * mm, rightMargin=16 * mm, topMargin=14 * mm, bottomMargin=18 * mm,
                            title=f'Quotation {quote.label}', author=company['name'])
    unit = quote.unit
    contact_line = ' | '.join(filter(None, [unit.phone or company['phone'], unit.email or company['email'],
                                            (unit.website or company['website']).replace('https://', '')]))
    legal = ' | '.join(f'{name} {company[key]}' for name, key in (('TIN', 'tin'), ('BIN', 'bin')) if company[key])
    logo = _logo(company)
    left = [*([logo, Spacer(1, 2 * mm)] if logo else []), _p(company['legal_name'] or company['name'], styles['company']),
            _p(company['address'], styles['small']), _p(contact_line, styles['small']), _p(legal, styles['small'])]
    right = [_p('Quotation', styles['title']), Spacer(1, 2 * mm)]
    for label, value in (('Number', quote.label), ('Date', ft_date(quote.issue_date)), ('Valid until', ft_date(quote.valid_until))):
        right.append(_p(f'{label}: {value}', styles['text']))
    width = doc.width
    top = Table([[left, right]], colWidths=[width * .62, width * .38])
    top.setStyle(TableStyle([('VALIGN', (0, 0), (-1, -1), 'TOP'), ('LEFTPADDING', (0, 0), (-1, -1), 0),
                             ('LINEBELOW', (0, 0), (-1, -1), .8, RULE), ('BOTTOMPADDING', (0, 0), (-1, -1), 8)]))
    account = quote.account
    story = [top, Spacer(1, 5 * mm), _p('For', styles['head']), _p(account.name, styles['strong'])]
    if quote.contact:
        story.append(_p(f'Attention: {quote.contact.name}' + (f', {quote.contact.designation}' if quote.contact.designation else ''), styles['text']))
    story += [_p(', '.join(filter(None, [account.address, account.city])), styles['text']), Spacer(1, 4 * mm),
              _p(quote.subject, styles['strong']), Spacer(1, 3 * mm)]

    lines = list(quote.lines.all())
    # The printed column adds up to the printed subtotal; the extra discount and VAT follow below it.
    amounts = [line_total(line.quantity, line.unit_price, line.discount_percent).net for line in lines]
    subtotal = sum(amounts)
    extra = subtotal - sum(line.net for line in lines)
    with_discount = any(line.discount_percent for line in lines)
    header = ['#', 'Description', 'Quantity', 'Unit price', *(['Discount'] if with_discount else []), 'Amount']
    data = [[_p(text, styles['head' if index < 2 else 'headright']) for index, text in enumerate(header)]]
    for index, line in enumerate(lines, 1):
        text = escape(line.description)
        if line.details:
            text += f'<br/><font size="7.5" color="#64748B">{escape(line.details)}</font>'.replace('\n', '<br/>')
        data.append([_p(index, styles['text']), Paragraph(text, styles['text']),
                     _p(f'{_number(line.quantity)} {line.unit_label}', styles['right']), _p(money(line.unit_price), styles['right']),
                     *([_p(f'{_number(line.discount_percent)}%' if line.discount_percent else '', styles['right'])] if with_discount else []),
                     _p(money(amounts[index - 1]), styles['right'])])
    shares = [.05, .43, .14, .18, .2] if not with_discount else [.05, .38, .13, .16, .1, .18]
    table = LongTable(data, colWidths=[width * share for share in shares], repeatRows=1)
    table.setStyle(TableStyle([('BACKGROUND', (0, 0), (-1, 0), SHADE), ('VALIGN', (0, 0), (-1, -1), 'TOP'),
                               ('LINEBELOW', (0, 0), (-1, -1), .4, RULE), ('TOPPADDING', (0, 0), (-1, -1), 4),
                               ('BOTTOMPADDING', (0, 0), (-1, -1), 5)]))
    story += [table, Spacer(1, 3 * mm)]

    totals = [('Subtotal', subtotal)]
    if extra:
        totals.append((f'Discount {_number(quote.discount_percent)}%', -extra))
    if quote.tax_total:
        totals.append(('VAT', quote.tax_total))
    rows = [[_p(label, styles['right']), _p(money(value), styles['right'])] for label, value in totals]
    rows.append([_p('Total', styles['total']), _p(money(quote.grand_total), styles['total'])])
    summary = Table(rows, colWidths=[width * .3, width * .25], hAlign='RIGHT')
    summary.setStyle(TableStyle([('LINEABOVE', (0, -1), (-1, -1), .8, INK), ('TOPPADDING', (0, 0), (-1, -1), 2)]))
    seller = quote.owner
    closing = [summary, Spacer(1, 2 * mm), _p(f'In words: {amount_in_words(quote.grand_total, company["currency"])}', styles['text'])]
    if quote.terms:
        closing += [Spacer(1, 5 * mm), _p('Terms', styles['head']), _p(quote.terms, styles['text'])]
    closing += [Spacer(1, 14 * mm), _p('_' * 28, styles['small']),
                _p(seller.get_full_name() if seller else company['name'], styles['text']),
                _p(' | '.join(filter(None, [display_phone(seller.phone), seller.user.email if seller.user else ''])) if seller else '', styles['small'])]
    story.append(KeepTogether(closing))
    footer = _footer(f"{company['name']} | {quote.label}")
    doc.build(story, onFirstPage=footer, onLaterPages=footer)
    return out.getvalue()


def table_pdf(title, header, rows):
    from .exports import plain
    styles = _styles()
    out = io.BytesIO()
    doc = SimpleDocTemplate(out, pagesize=landscape(A4), leftMargin=12 * mm, rightMargin=12 * mm, topMargin=12 * mm,
                            bottomMargin=16 * mm, title=title)

    def text(value):
        value = plain(value)
        return f'{value:,.2f}' if type(value).__name__ == 'Decimal' else f'{value:%d %b %Y %H:%M}' if hasattr(value, 'hour') else value
    data = [[_p(name, styles['head']) for name in header], *[[_p(text(value), styles['text']) for value in row] for row in rows]]
    table = LongTable(data, colWidths=[doc.width / len(header)] * len(header), repeatRows=1)
    table.setStyle(TableStyle([('BACKGROUND', (0, 0), (-1, 0), SHADE), ('LINEBELOW', (0, 0), (-1, -1), .4, RULE),
                               ('VALIGN', (0, 0), (-1, -1), 'TOP')]))
    footer = _footer(company_profile()['name'])
    doc.build([_p(title, styles['title']), Spacer(1, 4 * mm), table], onFirstPage=footer, onLaterPages=footer)
    return out.getvalue()
