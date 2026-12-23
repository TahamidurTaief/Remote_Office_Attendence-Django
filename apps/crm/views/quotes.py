import json

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import redirect
from django.utils import timezone

from apps.accounts.templatetags.ui_tags import money

from ..forms import LineFormSet, NoteForm, QuotationForm, SendForm
from ..models import Opportunity, Quotation
from ..scoping import can
from ..services import quotations
from ..services.pdf import quotation_pdf
from ..services.totals import amount_in_words
from .base import ActionView, Column, CRMView, DeleteView, Filter, FormPage, ListView, Tab, not_found
from .leads import owner_filter, person, text_search, unit_filter

TONE = {'draft': 'neutral', 'pending': 'warning', 'approved': 'info', 'sent': 'primary', 'accepted': 'success', 'rejected': 'danger',
        'expired': 'neutral'}
AREA = 'crm_crm_quotations'


class QuotationList(ListView):
    area, required_permission = AREA, f'{AREA}.view'
    model, page, title, icon = Quotation, 'quotation_list', 'Quotations', 'file-text'
    subtitle, add_url, add_label = 'From draft to signed order.', 'crm:quotation_add', 'New quotation'
    search_hint, empty_text = 'Number, customer or subject', 'Create the first quotation from a deal or with the button above.'
    columns = (
        Column('number', 'Number', lambda quote: quote.label, 'title', 'number'),
        Column('account', 'Customer', lambda quote: quote.account.name, sort='account__name'),
        Column('subject', 'Subject', lambda quote: quote.subject),
        Column('total', 'Total', lambda quote: quote.grand_total, 'money', 'grand_total'),
        Column('status', 'Status', lambda quote: quote.get_status_display(), 'badge', 'status', tone=lambda quote: TONE[quote.status]),
        Column('valid', 'Valid until', lambda quote: quote.valid_until, 'date', 'valid_until'),
        Column('owner', 'Owner', lambda quote: person(quote.owner), 'person', 'owner__first_name'),
        Column('unit', 'Unit', lambda quote: quote.unit.name, sort='unit__sort_order', hidden=True),
        Column('created', 'Created', lambda quote: quote.created_at, 'date', 'created_at', hidden=True),
    )
    tabs = (
        Tab('open', 'Open', lambda rows, view: rows.filter(status__in=('draft', 'pending', 'approved', 'sent'))),
        Tab('pending', 'Waiting for approval', lambda rows, view: rows.filter(status='pending')),
        Tab('sent', 'With the customer', lambda rows, view: rows.filter(status='sent')),
        Tab('closed', 'Answered or expired', lambda rows, view: rows.filter(status__in=('accepted', 'rejected', 'expired'))),
        Tab('all', 'All', lambda rows, view: rows),
    )
    filters = (unit_filter(), Filter('status', 'Status', lambda view: Quotation.STATUSES, lambda rows, value, view: rows.filter(status=value)),
               owner_filter())

    def queryset(self):
        return super().queryset().select_related('unit', 'account', 'owner')

    def search(self, rows, text):
        return text_search(rows, text, ('number', 'account__name', 'subject'))


class QuotationEdit(FormPage):
    area, model, form_class, noun, icon = AREA, Quotation, QuotationForm, 'quotation', 'file-text'
    list_url, template = 'crm:quotation_list', 'crm/quotation_form.html'

    def guard(self, record):
        if record and not record.is_editable:
            raise ValidationError('Only a draft can be changed. Use "New version" for a quotation that was sent.')

    def initial(self):
        data = super().initial()
        data.setdefault('unit', self.units()[0].pk if self.units() else None)
        data['valid_until'] = timezone.localdate() + timezone.timedelta(days=self.valid_days())
        data['owner'] = self.employee.pk if self.employee else None
        deal_id = self.request.GET.get('opportunity', '')
        if deal_id.isdigit():
            deal = self.visible(Opportunity).filter(pk=deal_id).select_related('unit').first()
            if deal:
                data.update(unit=deal.unit_id, account=deal.account_id, contact=deal.contact_id, opportunity=deal.pk,
                            subject=deal.name, owner=deal.owner_id or data['owner'])
        unit = next((item for item in self.units() if str(item.pk) == str(data['unit'])), None)
        data['terms'] = unit.quote_terms if unit else ''
        return data

    def valid_days(self):
        from apps.tenants.app_settings import get_setting
        return get_setting('crm.quote_valid_days', self.tenant)

    def formset(self, record, data=None):
        lines = []
        if record:
            lines = [{**line, 'product': line['product_id']} for line in quotations.line_dicts(record)]
        return LineFormSet(data, initial=lines or [{'quantity': 1, 'unit_label': 'pcs'}], prefix='lines', user=self.request.user, tenant=self.tenant)

    def page(self, form, record, status=200, formset=None, **extra):
        formset = formset if formset is not None else self.formset(record)
        rows = [{name: str(row[name].value() if row[name].value() is not None else '') for name in row.fields} | {
            'errors': ' '.join(text for texts in (row.errors or {}).values() for text in texts) if row.is_bound else ''}
            for row in formset.forms]
        from apps.tenants.app_settings import get_setting
        return super().page(form, record, status, formset=formset, line_data=json.dumps(rows),
                            discount_limit=get_setting('crm.discount_limit', self.tenant), **extra)

    def post(self, request, pk=None):
        record = self.instance(pk)
        form, formset = self.build(record, request.POST), self.formset(record, request.POST)
        try:
            self.guard(record)
            valid = form.is_valid()
            if formset.is_valid() and valid:
                with transaction.atomic():
                    if record:
                        quote = form.save()
                        quotations.set_lines(quote, formset.lines())
                    else:
                        fields = {name: value for name, value in form.cleaned_data.items() if name not in ('unit', 'account')}
                        quote = quotations.create(self.tenant, unit=form.cleaned_data['unit'], account=form.cleaned_data['account'],
                                                  actor=request.user, lines=formset.lines(), **fields)
                    if 'submit' in request.POST:
                        quote = quotations.submit(quote, actor=request.user)
                text = {'pending': f'{quote.number} waits for approval of the discount.', 'approved': f'{quote.number} is ready to send.'}
                messages.success(request, text.get(quote.status, f'{quote.number} saved as a draft.'))
                return redirect(quote)
            for error in formset.non_form_errors():
                form.add_error(None, error)
        except ValidationError as error:
            form.add_error(None, error)
        return self.page(form, record, status=422, formset=formset)


class QuotationDetail(CRMView):
    area, required_permission = AREA, f'{AREA}.view'

    def get(self, request, pk):
        quote = self.record(Quotation, pk, queryset=lambda rows: rows.select_related(
            'unit', 'account', 'contact', 'opportunity', 'owner__user', 'approved_by', 'created_by').prefetch_related('contact__phones'))
        options = {'tenant': self.tenant, 'user': request.user}
        message = quotations.cover_message(quote)
        email = (quote.contact.email if quote.contact else '') or quote.account.email
        phone = (quote.contact.phone if quote.contact else '') or quote.account.phone
        return self.render('crm/quotation_detail.html', {
            'record': quote, 'quote': quote, 'tone': TONE[quote.status], 'lines': quote.lines.select_related('product'),
            'versions': quote.versions.select_related('created_by'), 'words': amount_in_words(quote.grand_total),
            'top_discount': quotations.largest_discount(quote) if quote.status in ('draft', 'pending') else None,
            'needs_approval': quote.status == 'draft' and quotations.needs_approval(quote),
            'may_decide': quote.status == 'pending' and self.may()['approve'] and (quote.created_by_id != request.user.pk or request.user.is_superuser),
            'send_form': SendForm(initial={'to': email, 'message': message}, **options), 'note_form': NoteForm(**options),
            'message': message, 'whatsapp': phone.lstrip('+') if phone else '',
            'revisable': ('sent', 'rejected', 'expired'), 'unsent': ('pending', 'approved'), 'sees_customer': can(request.user, 'crm.view'),
            'steps': quote.workflow.actions.select_related('actor') if quote.workflow else [],
        })


class QuotationPDF(CRMView):
    area, required_permission = AREA, f'{AREA}.view'

    def get(self, request, pk):
        quote = self.record(Quotation, pk, queryset=lambda rows: rows.select_related('unit', 'account', 'contact', 'owner__user', 'tenant'))
        response = HttpResponse(quotation_pdf(quote), content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="{quote.label.replace(" ", "-")}.pdf"'
        response['Cache-Control'] = 'private, no-store'
        return response


class QuotationVersionView(CRMView):
    """One sent version, compared with the version before it."""
    area, required_permission = AREA, f'{AREA}.view'

    def get(self, request, pk, number):
        quote = self.record(Quotation, pk)
        versions = {item.version: item for item in quote.versions.all()}
        if number not in versions:
            not_found()
        before = versions.get(number - 1)
        return self.render('crm/quotation_version.html', {
            'quote': quote, 'version': versions[number], 'snapshot': versions[number].snapshot,
            'changes': quotations.compare(before.snapshot, versions[number].snapshot) if before else None})


class QuotationAction(ActionView):
    area, model, required_permission = AREA, Quotation, f'{AREA}.edit'


class QuotationSubmit(QuotationAction):
    def perform(self, quote, data):
        quote = quotations.submit(quote, actor=self.request.user)
        return f'{quote.number} waits for approval of the discount.' if quote.status == 'pending' else f'{quote.number} is ready to send.'


class QuotationDecide(QuotationAction):
    required_permission, form_class = f'{AREA}.approve', NoteForm

    def perform(self, quote, data):
        approve = self.request.POST.get('decision') == 'approve'
        quotations.decide(quote, actor=self.request.user, approve=approve, note=data['note'])
        return f'{quote.number} approved.' if approve else f'{quote.number} went back for changes.'


class QuotationWithdraw(QuotationAction):
    def perform(self, quote, data):
        quotations.withdraw(quote, actor=self.request.user)
        return f'{quote.number} is a draft again.'


class QuotationSend(QuotationAction):
    form_class = SendForm

    def perform(self, quote, data):
        quotations.send_email(quote, actor=self.request.user, **data)
        return f"{quote.label} sent to {data['to']}."


class QuotationMarkSent(QuotationAction):
    def perform(self, quote, data):
        quotations.mark_sent(quote, actor=self.request.user, channel='whatsapp' if self.request.POST.get('channel') == 'whatsapp' else 'hand')
        return f'{quote.label} is marked as sent.'


class QuotationAnswer(QuotationAction):
    form_class = NoteForm

    def perform(self, quote, data):
        accepted = self.request.POST.get('answer') == 'accepted'
        quotations.answer(quote, actor=self.request.user, accepted=accepted, note=data['note'])
        return f"{quote.number} accepted. {money(quote.grand_total)} is now the amount of the deal." if accepted and quote.opportunity_id \
            else f"{quote.number} {'accepted' if accepted else 'rejected'}."


class QuotationRevise(QuotationAction):
    def perform(self, quote, data):
        quote = quotations.revise(quote, actor=self.request.user)
        return f'Version {quote.version} started. The sent version stays readable.', f'/crm/quotations/{quote.pk}/edit/'


class QuotationClone(QuotationAction):
    required_permission, lookup_permission = f'{AREA}.add', f'{AREA}.view'

    def perform(self, quote, data):
        copy = quotations.clone(quote, actor=self.request.user, owner=self.employee)
        return f'{copy.number} is a copy of {quote.number}.', f'/crm/quotations/{copy.pk}/edit/'


class QuotationDelete(DeleteView):
    area, model, required_permission, list_url = AREA, Quotation, f'{AREA}.delete', 'crm:quotation_list'
