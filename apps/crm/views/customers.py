from django.db.models import Count, Q, Sum

from ..forms import AccountForm, ContactForm
from ..models import AMCContract, Account, Contact, Lead, Opportunity, Quotation, ServiceTicket
from ..scoping import can
from .base import Column, CRMView, DeleteView, Filter, FormPage, ListView
from .leads import owner_filter, person, record_context, text_search

CREDIT_TONE = {'ok': 'success', 'watch': 'warning', 'hold': 'danger'}


class AccountList(ListView):
    model, page, title, icon = Account, 'account_list', 'Accounts', 'building-2'
    subtitle = 'Companies and private customers.'
    add_url, add_label, default_order, import_kind = 'crm:account_add', 'New account', 'name', 'accounts'
    search_hint, empty_text = 'Name, phone, email or city', 'Accounts are created when a lead becomes a deal, or here.'
    columns = (
        Column('name', 'Name', lambda account: account.name, 'title', 'name'),
        Column('type', 'Type', lambda account: account.get_account_type_display(), sort='account_type'),
        Column('phone', 'Phone', lambda account: account.phone, 'phone'),
        Column('city', 'City', lambda account: account.city, sort='city'),
        Column('owner', 'Owner', lambda account: person(account.owner), 'person', 'owner__first_name'),
        Column('deals', 'Open deals', lambda account: account.open_deals, 'number'),
        Column('credit', 'Credit', lambda account: account.get_credit_status_display(), 'badge', 'credit_status',
               tone=lambda account: CREDIT_TONE[account.credit_status]),
        Column('email', 'Email', lambda account: account.email, 'email', hidden=True),
        Column('sector', 'Sector', lambda account: account.sector, sort='sector', hidden=True),
        Column('created', 'Created', lambda account: account.created_at, 'date', 'created_at', hidden=True),
    )
    filters = (
        Filter('type', 'Type', lambda view: Account.TYPES, lambda rows, value, view: rows.filter(account_type=value)),
        Filter('credit', 'Credit', lambda view: Account.CREDIT, lambda rows, value, view: rows.filter(credit_status=value)),
        owner_filter(),
    )

    def queryset(self):
        return super().queryset().select_related('owner').annotate(open_deals=Count('opportunities', filter=Q(
            opportunities__is_trashed=False, opportunities__closed_at=None)))

    def search(self, rows, text):
        return text_search(rows, text, ('name', 'email', 'city', 'sector'), ('phone',))


class AccountEdit(FormPage):
    model, form_class, noun, icon, list_url = Account, AccountForm, 'account', 'building-2', 'crm:account_list'

    def post(self, request, pk=None):
        record = self.instance(pk)
        form = self.build(record, request.POST)
        if form.is_valid() and not record and not request.POST.get('confirmed'):
            same = form.possible_duplicates()
            if same:  # ask once, then trust the person
                return self.page(form, record, status=200, duplicates=same)
        return super().post(request, pk)

    def initial(self):
        return {'owner': self.employee.pk if self.employee else None, **super().initial()}


class AccountDetail(CRMView):
    def get(self, request, pk):
        account = self.record(Account, pk, queryset=lambda rows: rows.select_related('owner', 'parent'))
        user = request.user
        deals = self.visible(Opportunity).filter(account=account)
        quotes = self.visible(Quotation).filter(account=account) if can(user, 'crm_crm_quotations.view') else Quotation.objects.none()
        service = can(user, 'crm_crm_service.view')
        return self.render('crm/account_detail.html', {
            **record_context(self, account), 'account': account, 'credit_tone': CREDIT_TONE[account.credit_status],
            'contacts': self.visible(Contact).filter(account=account).prefetch_related('phones')[:20],
            'deals': deals.select_related('stage', 'owner')[:10], 'quotations': quotes.order_by('-pk')[:10],
            'contracts': self.visible(AMCContract).filter(account=account)[:10] if service else [],
            'tickets': self.visible(ServiceTicket).filter(account=account)[:10] if service else [],
            'leads': self.visible(Lead).filter(account=account).select_related('unit')[:10],
            'children': self.visible(Account).filter(parent=account)[:10],
            'won': deals.filter(stage__is_won=True).aggregate(total=Sum('amount'))['total'] or 0,
            'open_value': deals.filter(closed_at=None).aggregate(total=Sum('amount'))['total'] or 0,
        })


class AccountDelete(DeleteView):
    model, required_permission, list_url = Account, 'crm.delete', 'crm:account_list'


class ContactList(ListView):
    model, page, title, icon = Contact, 'contact_list', 'Contacts', 'contact'
    subtitle = 'People at your customers.'
    add_url, add_label, default_order, import_kind = 'crm:contact_add', 'New contact', 'name', 'contacts'
    search_hint, empty_text = 'Name, company, phone or email', 'People you talk to appear here.'
    columns = (
        Column('name', 'Name', lambda contact: contact.name, 'title', 'name'),
        Column('account', 'Account', lambda contact: contact.account.name if contact.account else '', sort='account__name'),
        Column('designation', 'Designation', lambda contact: contact.designation, sort='designation'),
        Column('phone', 'Phone', lambda contact: contact.phone, 'phone'),
        Column('email', 'Email', lambda contact: contact.email, 'email'),
        Column('flags', 'Note', lambda contact: 'Do not contact' if contact.do_not_contact else 'Decision maker' if contact.is_decision_maker else '',
               'badge', tone=lambda contact: 'danger' if contact.do_not_contact else 'primary'),
    )
    filters = (
        Filter('flag', 'Show', lambda view: (('decision', 'Decision makers'), ('blocked', 'Do not contact')),
               lambda rows, value, view: rows.filter(**({'is_decision_maker': True} if value == 'decision' else {'do_not_contact': True}))),
    )

    def queryset(self):
        return super().queryset().select_related('account').prefetch_related('phones')

    def search(self, rows, text):
        return text_search(rows, text, ('name', 'email', 'account__name', 'designation'), ('phones__number',))


class ContactEdit(FormPage):
    model, form_class, noun, icon, list_url = Contact, ContactForm, 'contact', 'contact', 'crm:contact_list'


class ContactDetail(CRMView):
    def get(self, request, pk):
        contact = self.record(Contact, pk, queryset=lambda rows: rows.select_related('account').prefetch_related('phones'))
        return self.render('crm/contact_detail.html', {
            'record': contact, 'contact': contact, 'kind': 'contact',
            'timeline': contact.activities.select_related('actor__employee_master', 'actor__employee_profile')[:30],
            'deals': self.visible(Opportunity).filter(contact=contact).select_related('stage')[:10],
            'leads': self.visible(Lead).filter(contact=contact).select_related('unit')[:10],
        })


class ContactDelete(DeleteView):
    model, required_permission, list_url = Contact, 'crm.delete', 'crm:contact_list'

