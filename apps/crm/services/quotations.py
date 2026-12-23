"""Quotations from draft to the customer's answer."""
from datetime import timedelta
from decimal import Decimal

from django.core.exceptions import PermissionDenied, ValidationError
from django.core.mail import EmailMessage
from django.db import transaction
from django.utils import timezone

from apps.audit.services import AuditService
from apps.tenants.app_settings import company_profile, get_setting
from apps.tenants.formatting import format_money
from apps.workflow.models import WorkflowDefinition, WorkflowInstance, WorkflowStep
from apps.workflow.services import cancel_workflow, record_action

from ..models import Quotation, QuotationLine, QuotationVersion
from ..phones import display_phone
from .activities import log
from .notify import managers_of, notify
from .numbers import next_number
from .totals import HUNDRED, quote_total

WORKFLOW_CODE = 'crm_quote_discount'
LINE_FIELDS = ('product_id', 'description', 'details', 'quantity', 'unit_label', 'unit_price', 'discount_percent', 'tax_percent')


def _user(actor):
    return actor if getattr(actor, 'is_authenticated', False) else None


def _note(quote, text, actor=None, body=''):
    log(quote.opportunity or quote.account, 'system', f'{quote.label}: {text}', actor=actor, body=body)


@transaction.atomic
def create(tenant, *, unit, account, actor, lines, **fields):
    fields.setdefault('valid_until', timezone.localdate() + timedelta(days=get_setting('crm.quote_valid_days', tenant)))
    fields.setdefault('terms', unit.quote_terms)
    quote = Quotation(tenant=tenant, unit=unit, account=account, created_by=_user(actor),
                      number=next_number(tenant, unit.quote_prefix), **fields)
    quote.save()
    set_lines(quote, lines)
    _note(quote, f'created, {format_money(quote.grand_total)}', actor)
    return quote


@transaction.atomic
def set_lines(quote, lines):
    """Replace the lines of a draft and store the totals."""
    if not quote.is_editable:
        raise ValidationError('Only a draft can be changed. Create a new version instead.')
    if not lines:
        raise ValidationError('Add at least one line.')
    try:
        totals = quote_total(lines, quote.discount_percent)
    except ValueError as error:
        raise ValidationError(str(error))
    quote.lines.all().delete()
    QuotationLine.objects.bulk_create([
        QuotationLine(tenant=quote.tenant, quotation=quote, sort_order=index, net=total.net, tax=total.tax,
                      **{name: line[name] for name in LINE_FIELDS if name in line})
        for index, (line, total) in enumerate(zip(lines, totals.lines))])
    quote.subtotal, quote.discount_total = totals.subtotal, totals.discount
    quote.tax_total, quote.grand_total = totals.tax, totals.grand
    quote.save()
    return quote


def line_dicts(quote):
    return [{name: getattr(line, name) for name in LINE_FIELDS} for line in quote.lines.all()]


def largest_discount(quote):
    """Highest discount on the quotation or on any single line, measured against the list price when that is higher."""
    highest = Decimal('0')
    list_total = net_total = Decimal('0')
    for line in quote.lines.select_related('product').prefetch_related('product__prices'):
        listed = line.product.price_on(quote.issue_date) if line.product else None
        full = line.quantity * max(line.unit_price, listed or 0)
        list_total, net_total = list_total + full, net_total + line.net
        if full:
            highest = max(highest, (full - line.net) * HUNDRED / full)
    if list_total:
        highest = max(highest, (list_total - net_total) * HUNDRED / list_total)
    return highest.quantize(Decimal('0.01'))


def needs_approval(quote):
    return largest_discount(quote) > get_setting('crm.discount_limit', quote.tenant)


def _definition():
    definition, _ = WorkflowDefinition.objects.get_or_create(code=WORKFLOW_CODE, defaults={
        'module': 'crm', 'name': 'Quotation discount approval', 'description': 'Discounts above the limit in Settings > CRM.'})
    WorkflowStep.objects.get_or_create(workflow=definition, step_number=1, defaults={
        'name': 'Manager approval', 'from_status': 'pending', 'to_status': 'approved', 'approver_role': 'manager',
        'approver_resolution_type': 'reporting_manager', 'approver_permission': 'crm_crm_quotations.approve', 'sla_hours': 24})
    return definition


def _locked(quote):
    return Quotation.objects.select_for_update(of=('self',)).select_related('unit', 'account', 'owner', 'workflow').get(pk=quote.pk)


@transaction.atomic
def submit(quote, *, actor):
    """Draft -> approved, or -> waiting for approval when the discount is above the limit."""
    quote = _locked(quote)
    if quote.status != Quotation.DRAFT:
        raise ValidationError('This quotation was already submitted.')
    if not quote.lines.exists():
        raise ValidationError('Add at least one line.')
    if quote.valid_until < timezone.localdate():
        raise ValidationError('The validity date is in the past.')
    if needs_approval(quote):
        instance = WorkflowInstance(definition=_definition(), object_type='crm_quotation', object_id=str(quote.pk), initiated_by=actor)
        instance.start_workflow()
        quote.workflow, quote.status = instance, Quotation.PENDING
        quote.save()
        percent = largest_discount(quote)
        _note(quote, f'waits for approval, {percent}% discount', actor)
        notify('crm_quotes', managers_of(quote.owner, quote.tenant), f'Approve {quote.number}: {percent}% discount',
               f'{quote.account.name}, {format_money(quote.grand_total)}', quote.get_absolute_url(), skip_user=actor)
    else:
        quote.status, quote.approved_at = Quotation.APPROVED, timezone.now()
        quote.save()
        _note(quote, 'ready to send', actor)
    return quote


@transaction.atomic
def decide(quote, *, actor, approve, note=''):
    quote = _locked(quote)
    if quote.status != Quotation.PENDING:
        raise ValidationError('This quotation is not waiting for approval.')
    if quote.created_by_id == actor.pk and not actor.is_superuser:
        raise PermissionDenied('Somebody else has to approve your own discount.')
    if not approve and not note.strip():
        raise ValidationError('Say what has to change.')
    record_action(quote.workflow, actor, 'approve' if approve else 'reject', note=note)
    if approve:
        quote.status, quote.approved_by, quote.approved_at = Quotation.APPROVED, actor, timezone.now()
    else:
        quote.status = Quotation.DRAFT
    quote.save()
    _note(quote, 'discount approved' if approve else 'sent back for changes', actor, note)
    notify('crm_quotes', [quote.owner, quote.created_by], f"{quote.number} {'approved' if approve else 'needs changes'}", note,
           quote.get_absolute_url(), skip_user=actor)
    return quote


@transaction.atomic
def withdraw(quote, *, actor):
    """Back to draft before anything was sent."""
    quote = _locked(quote)
    if quote.status not in (Quotation.PENDING, Quotation.APPROVED):
        raise ValidationError('Only an unsent quotation can go back to draft.')
    if quote.status == Quotation.PENDING:
        cancel_workflow(quote.workflow, actor, 'Withdrawn')
    quote.status, quote.approved_at, quote.approved_by = Quotation.DRAFT, None, None
    quote.save()
    _note(quote, 'back to draft', actor)
    return quote


def snapshot(quote):
    """Everything a reader of an old version needs, independent of later edits."""
    return {
        'subject': quote.subject, 'issue_date': quote.issue_date.isoformat(), 'valid_until': quote.valid_until.isoformat(),
        'account': quote.account.name, 'contact': quote.contact.name if quote.contact else '', 'terms': quote.terms,
        'discount_percent': str(quote.discount_percent), 'subtotal': str(quote.subtotal),
        'discount_total': str(quote.discount_total), 'tax_total': str(quote.tax_total), 'grand_total': str(quote.grand_total),
        'lines': [{'description': line.description, 'details': line.details, 'quantity': str(line.quantity),
                   'unit_label': line.unit_label, 'unit_price': str(line.unit_price),
                   'discount_percent': str(line.discount_percent), 'tax_percent': str(line.tax_percent), 'net': str(line.net)}
                  for line in quote.lines.all()],
    }


@transaction.atomic
def mark_sent(quote, *, actor, channel='hand'):
    quote = _locked(quote)
    if quote.status not in (Quotation.APPROVED, Quotation.SENT):
        raise ValidationError('Submit the quotation before sending it.')
    QuotationVersion.objects.get_or_create(quotation=quote, version=quote.version, defaults={
        'tenant': quote.tenant, 'snapshot': snapshot(quote), 'created_by': _user(actor)})
    quote.status, quote.sent_at = Quotation.SENT, timezone.now()
    quote.save()
    kind = channel if channel in ('email', 'whatsapp') else 'note'
    log(quote.opportunity or quote.account, kind, f'{quote.label} sent' + (f' by {channel}' if kind != 'note' else ''), actor=actor)
    return quote


def send_email(quote, *, actor, to, message):
    """Email the PDF, then mark it as sent. A failing mail server leaves the quotation as it was."""
    from .pdf import quotation_pdf
    if quote.status not in (Quotation.APPROVED, Quotation.SENT):
        raise ValidationError('Submit the quotation before sending it.')
    email = EmailMessage(subject=f"Quotation {quote.label}: {quote.subject}"[:200].replace('\n', ' '), body=message, to=[to],
                         reply_to=[quote.owner.user.email] if quote.owner and quote.owner.user and quote.owner.user.email else None)
    email.attach(f'{quote.label}.pdf', quotation_pdf(quote), 'application/pdf')
    try:
        email.send()
    except Exception as error:
        raise ValidationError(f'The email was not sent ({type(error).__name__}). Check Settings > Email & Notifications.')
    return mark_sent(quote, actor=actor, channel='email')


def cover_message(quote):
    company = company_profile(quote.tenant)
    name = quote.contact.name if quote.contact else quote.account.name
    seller = quote.owner.get_full_name() if quote.owner else company['name']
    phone = display_phone(quote.owner.phone) if quote.owner else ''
    return (f"Dear {name},\n\nThank you for your enquiry. Our quotation {quote.label} for {quote.subject} comes to "
            f"{format_money(quote.grand_total)} and is valid until {quote.valid_until:%d %b %Y}.\n\n"
            f"Regards,\n{seller}{chr(10) + phone if phone else ''}\n{company['name']}")


@transaction.atomic
def answer(quote, *, actor, accepted, note=''):
    quote = _locked(quote)
    if quote.status != Quotation.SENT and not (quote.status == Quotation.EXPIRED and accepted):
        raise ValidationError('Only a sent quotation can be accepted or rejected.')
    quote.status = Quotation.ACCEPTED if accepted else Quotation.REJECTED
    quote.decided_at, quote.decision_note = timezone.now(), note[:300]
    quote.save()
    if accepted and quote.opportunity:
        deal = quote.opportunity
        deal.amount = quote.grand_total
        deal.save()
    _note(quote, 'accepted by the customer' if accepted else 'rejected by the customer', actor, note)
    notify('crm_quotes', [quote.owner], f"{quote.number} {'accepted' if accepted else 'rejected'}", note,
           quote.get_absolute_url(), skip_user=actor)
    return quote


@transaction.atomic
def revise(quote, *, actor):
    """New editable version under the same number. The sent version stays readable."""
    quote = _locked(quote)
    if quote.status not in (Quotation.SENT, Quotation.REJECTED, Quotation.EXPIRED):
        raise ValidationError('Only a sent quotation gets a new version.')
    quote.version += 1
    quote.status, quote.workflow = Quotation.DRAFT, None
    quote.approved_at = quote.approved_by = quote.sent_at = quote.decided_at = None
    quote.decision_note = ''
    quote.issue_date = timezone.localdate()
    quote.valid_until = quote.issue_date + timedelta(days=get_setting('crm.quote_valid_days', quote.tenant))
    quote.save()
    _note(quote, 'new version started', actor)
    return quote


def clone(quote, *, actor, owner=None):
    return create(quote.tenant, unit=quote.unit, account=quote.account, actor=actor, lines=line_dicts(quote),
                  contact=quote.contact, opportunity=quote.opportunity, owner=owner or quote.owner,
                  subject=f'{quote.subject} (copy)'[:200], discount_percent=quote.discount_percent, terms=quote.terms)


def compare(old, new):
    """Differences between two snapshots, for people: ``[(what, before, after)]``."""
    rows = []
    for key, label in (('subject', 'Subject'), ('valid_until', 'Valid until'), ('discount_percent', 'Extra discount %'),
                       ('grand_total', 'Total'), ('terms', 'Terms')):
        if old.get(key) != new.get(key):
            rows.append((label, old.get(key), new.get(key)))

    def text(line):
        return f"{line['quantity']} {line['unit_label']} \u00d7 {line['unit_price']}" + (
            f", {line['discount_percent']}% off" if Decimal(line['discount_percent']) else '')

    def named(lines):
        table = {}
        for line in lines:  # two lines may carry the same text
            name, count = line['description'], 2
            while name in table:
                name, count = f"{line['description']} ({count})", count + 1
            table[name] = text(line)
        return table
    before, after = named(old['lines']), named(new['lines'])
    for name in [*before, *(name for name in after if name not in before)]:
        if before.get(name) != after.get(name):
            rows.append((name, before.get(name, 'not included'), after.get(name, 'removed')))
    return rows


def expire_due(tenant, today=None):
    """Sent quotations past their date. Returns how many."""
    today = today or timezone.localdate()
    count = 0
    for quote in Quotation.objects.filter(tenant=tenant, status=Quotation.SENT, valid_until__lt=today, is_trashed=False) \
            .select_related('owner__user', 'account', 'opportunity'):
        changed = Quotation.objects.filter(pk=quote.pk, status=Quotation.SENT).update(status=Quotation.EXPIRED)
        if changed:
            count += 1
            quote.status = Quotation.EXPIRED
            _note(quote, 'expired')
            AuditService.log_event(action='expired', instance=quote, before={'status': 'sent'}, after={'status': 'expired'})
            notify('crm_quotes', [quote.owner], f'{quote.number} expired', f'{quote.account.name} did not answer in time.',
                   quote.get_absolute_url())
    return count
