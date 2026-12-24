from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.shortcuts import redirect
from django.utils import timezone
from django.utils.functional import cached_property

from apps.tenants.query import for_tenant

from ..forms import AssignForm, ConvertForm, FollowUpForm, LeadForm, LostForm
from ..models import Activity, FollowUp, Lead, LeadSource, LostReason, Opportunity, UnitMember
from ..phones import phone_search_digits
from ..scoping import assignable_employees, can, visible
from ..services import activities, assignment, leads
from ..services.records import trash
from .base import ActionView, Column, CRMView, DeleteView, Filter, FormPage, ListView, RowEdit, Tab, explain

STATUS_TONE = {'new': 'info', 'contacted': 'primary', 'qualified': 'success', 'converted': 'success', 'lost': 'neutral'}


def text_search(rows, text, names, phones=()):
    """Every word must appear somewhere; a phone number is found however it is written."""
    digits = phone_search_digits(text) if phones else ''
    if digits:
        found = Q()
        for name in phones:
            found |= Q(**{f'{name}__contains': digits})
        return rows.filter(found).distinct() if any('__' in name for name in phones) else rows.filter(found)
    for word in text.split()[:6]:
        found = Q()
        for name in names:
            found |= Q(**{f'{name}__icontains': word})
        rows = rows.filter(found)
    return rows


def person(employee):
    return employee.get_full_name() if employee else ''


def unit_filter():
    return Filter('unit', 'Business unit', lambda view: [(unit.pk, unit.name) for unit in view.units()],
                  lambda rows, value, view: rows.filter(unit_id=value))


def sales_people(people, tenant):
    """Those who are in a unit, or look after a lead or deal. Subqueries: joining all leads takes a second at 20,000."""
    def ids(model, field):
        return model.objects.filter(tenant=tenant, **{f'{field}__isnull': False}).order_by().values(field).distinct()
    return people.filter(Q(pk__in=ids(UnitMember, 'employee')) | Q(pk__in=ids(Lead, 'owner')) | Q(pk__in=ids(Opportunity, 'owner')))


def owner_filter(path='owner', label='Owner'):
    def choices(view):
        if not hasattr(view, '_owners'):
            people = assignable_employees(view.request.user, view.tenant, view.required_permission)
            view._owners = [('none', 'Nobody'), *[(item.pk, item.get_full_name()) for item in sales_people(people, view.tenant)[:200]]]
        return view._owners
    return Filter(path, label, choices, lambda rows, value, view: rows.filter(
        **({f'{path}__isnull': True} if value == 'none' else {f'{path}_id': value})))


def assignees(view):
    """[(id, name)] this person may give a lead or deal to, for the menus."""
    if not view.may()['edit']:
        return []
    people = sales_people(assignable_employees(view.request.user, view.tenant), view.tenant)
    return [(item.pk, item.get_full_name()) for item in people[:200]]


class LeadList(ListView):
    model, page, title, icon, row_id = Lead, 'lead_list', 'Leads', 'user-plus', 'lead-'
    subtitle = 'Enquiries that are not deals yet.'
    add_url, add_label, bulk, import_kind = 'crm:lead_add', 'New lead', True, 'leads'
    search_hint = 'Name, company, phone or email'
    empty_text = 'New enquiries from the websites, WhatsApp and phone calls appear here.'
    columns = (
        Column('name', 'Name', lambda lead: lead.name, 'title', 'name'),
        Column('company', 'Company', lambda lead: lead.company, sort='company'),
        Column('phone', 'Phone', lambda lead: lead.phone, 'phone'),
        Column('unit', 'Unit', lambda lead: lead.unit.name, sort='unit__sort_order'),
        Column('status', 'Status', lambda lead: lead.get_status_display(), 'badge', 'status', tone=lambda lead: STATUS_TONE[lead.status], edit='status'),
        Column('score', 'Score', lambda lead: lead.score, 'score', 'score'),
        Column('owner', 'Owner', lambda lead: person(lead.owner), 'person', 'owner__first_name', edit='owner'),
        Column('next', 'Next follow-up', lambda lead: lead.next_followup_at, 'due', 'next_followup_at'),
        Column('created', 'Received', lambda lead: lead.created_at, 'datetime', 'created_at'),
        Column('source', 'Source', lambda lead: lead.source.name if lead.source else '', hidden=True),
        Column('city', 'City', lambda lead: lead.city, sort='city', hidden=True),
        Column('email', 'Email', lambda lead: lead.email, 'email', hidden=True),
        Column('budget', 'Budget', lambda lead: lead.budget, 'money', 'budget', hidden=True),
    )
    tabs = (
        Tab('open', 'Open', lambda rows, view: rows.filter(status__in=Lead.OPEN)),
        Tab('response', 'Waiting for first response', lambda rows, view: rows.filter(status__in=Lead.OPEN, responded_at=None)),
        Tab('unassigned', 'Unassigned', lambda rows, view: rows.filter(status__in=Lead.OPEN, owner=None)),
        Tab('closed', 'Closed', lambda rows, view: rows.exclude(status__in=Lead.OPEN)),
        Tab('all', 'All', lambda rows, view: rows),
    )
    filters = (
        unit_filter(),
        Filter('status', 'Status', lambda view: Lead.STATUSES, lambda rows, value, view: rows.filter(status=value)),
        Filter('source', 'Source', lambda view: view.sources, lambda rows, value, view: rows.filter(source_id=value)),
        owner_filter(),
    )

    @cached_property
    def sources(self):
        return list(for_tenant(LeadSource, self.tenant).values_list('pk', 'name'))

    def queryset(self):
        return super().queryset().select_related('unit', 'source', 'owner')

    def search(self, rows, text):
        return text_search(rows, text, ('name', 'company', 'email', 'city', 'requirement'), ('phone',))

    def extra(self, records):
        return {'assignees': assignees(self),
                'lost_reasons': list(for_tenant(LostReason, self.tenant).filter(is_active=True).values_list('pk', 'name'))}


class LeadEdit(FormPage):
    model, form_class, noun, icon, list_url = Lead, LeadForm, 'lead', 'user-plus', 'crm:lead_list'

    def initial(self):
        first = self.units()[0].pk if self.units() else None
        return {'unit': first, **super().initial()}

    def save(self, form, record):
        user = self.request.user
        if record:
            return form.save()
        owner = form.cleaned_data.get('owner')
        if owner is None and self.employee and not can(user, 'crm.approve'):
            owner = self.employee  # sales people keep what they enter themselves
        lead, created = leads.capture(self.tenant, form.cleaned_data['unit'], actor=user, owner=owner, **form.capture_data())
        if created:
            from ..forms import save_tags
            save_tags(lead, form.cleaned_data['tag_names'])
            messages.success(self.request, f'Lead saved and given to {lead.owner.get_full_name()}.' if lead.owner else
                             'Lead saved. Nobody is available, so it is still unassigned.')
        elif not self.visible(Lead).filter(pk=lead.pk).exists():
            messages.info(self.request, f'This person already has an open lead with {person(lead.owner) or "nobody yet"}. '
                                        'Your note was added to it.')
            return redirect('crm:lead_list')
        else:
            messages.info(self.request, 'This person already had an open lead. It is now marked as a repeat enquiry.')
        return redirect(lead)


def record_context(view, record):
    """Timeline, follow-ups, files and dialogs, shared by leads, deals and accounts."""
    timeline = record.activities.select_related('actor__employee_master', 'actor__employee_profile')
    tomorrow = (timezone.localtime() + timezone.timedelta(days=1)).replace(hour=10, minute=0)
    return {
        'record': record,
        'timeline': timeline[:30], 'timeline_total': timeline.count(),
        'followups': record.followups.filter(is_trashed=False, status=FollowUp.OPEN).select_related('assignee'),
        'attachments': record.attachments.filter(is_trashed=False),
        'outcomes': Activity.OUTCOMES, 'activity_kinds': [('note', 'Note'), ('meeting', 'Meeting'), ('whatsapp', 'WhatsApp'),
                                                          ('email', 'Email'), ('visit', 'Site visit')],
        'followup_form': FollowUpForm(tenant=view.tenant, user=view.request.user, initial={
            'due_at': tomorrow, 'title': 'Call', 'assignee': getattr(record, 'owner_id', None)}),
        'kind': activities.PARENT_FIELD[type(record)],
    }


class LeadDetail(CRMView):
    def get(self, request, pk):
        lead = self.record(Lead, pk, queryset=lambda rows: rows.select_related('unit', 'source', 'owner', 'branch', 'lost_reason', 'account', 'contact'))
        options = {'tenant': self.tenant, 'user': request.user}
        editable = self.may()['edit'] and lead.is_open
        others = visible(Lead, request.user, self.tenant).exclude(pk=lead.pk).filter(phone=lead.phone).select_related('unit')[:5] \
            if lead.phone else []
        return self.render('crm/lead_detail.html', {
            **record_context(self, lead), 'lead': lead, 'score_parts': leads.score_parts(lead), 'others': others,
            'deal': getattr(lead, 'opportunity', None), 'status_tone': STATUS_TONE[lead.status], 'editable': editable,
            'suggest_lost': editable and lead.no_answer_count >= self.no_answer_limit(),
            'assign_form': AssignForm(initial={'owner': lead.owner_id}, **options), 'lost_form': LostForm(initial={'reason': self.suggested_reason(lead)}, **options),
            'convert_form': ConvertForm(record=lead, **options) if editable else None,
        })

    def suggested_reason(self, lead):
        if lead.no_answer_count < self.no_answer_limit():
            return None
        return for_tenant(LostReason, self.tenant).filter(is_active=True, name__iexact='no response').first()

    def no_answer_limit(self):
        from apps.tenants.app_settings import get_setting
        return get_setting('crm.no_answer_limit', self.tenant)


class LeadAction(ActionView):
    model, required_permission = Lead, 'crm.edit'


class LeadAssign(LeadAction):
    form_class = AssignForm

    def perform(self, lead, data):
        assignment.assign(lead, data['owner'], actor=self.request.user)
        message = f"{lead} now belongs to {data['owner'].get_full_name()}."
        if not self.visible(Lead).filter(pk=lead.pk).exists():
            return message, '/crm/leads/'
        return message


class LeadSet(RowEdit, LeadList):
    """Owner or status, chosen in the list."""
    fields, gone_url = ('owner', 'status'), 'crm:lead_list'

    def set_owner(self, lead, value):
        person = self.person_from(value)
        assignment.assign(lead, person, actor=self.request.user)
        return f'{lead} now belongs to {person.get_full_name()}.'

    def set_status(self, lead, value):
        return f'{lead}: {leads.set_status(lead, value, actor=self.request.user).get_status_display().lower()}.'

    def fresh(self, pk):
        return self.queryset().filter(pk=pk).first()

    def draw(self, lead):
        return self.render('crm/_row.html', {'view': self, 'row': self.row(lead)})


class LeadQualify(LeadAction):
    def perform(self, lead, data):
        if not lead.is_open:
            raise ValidationError('This lead is closed.')
        leads.set_status(lead, Lead.QUALIFIED, actor=self.request.user)
        return 'Marked as qualified.'


class LeadLost(LeadAction):
    form_class = LostForm

    def perform(self, lead, data):
        leads.close_lost(lead, data['reason'], actor=self.request.user, note=data['note'])
        return f'{lead} is closed.'


class LeadReopen(LeadAction):
    def perform(self, lead, data):
        leads.reopen(lead, actor=self.request.user)
        return f'{lead} is open again.'


class LeadConvert(LeadAction):
    form_class = ConvertForm

    def post(self, request, pk):
        lead = self.record(Lead, pk, self.required_permission)
        if lead.status == Lead.CONVERTED:
            return redirect(lead.opportunity)
        form = ConvertForm(request.POST, tenant=self.tenant, user=request.user, record=lead)
        if not form.is_valid():
            messages.error(request, 'Choose a customer, a contact, a deal name and a stage.')
            return redirect(lead)
        data = form.cleaned_data
        try:
            deal = leads.convert(lead, actor=request.user, account=form.chosen('account'), contact=form.chosen('contact'),
                                 deal_name=data['deal_name'], amount=data['amount'], stage=data['stage'])
        except ValidationError as error:
            messages.error(request, explain(error))
            return redirect(lead)
        messages.success(request, f'{lead} is now a deal.')
        return redirect(deal)


class LeadDelete(DeleteView):
    model, required_permission, list_url = Lead, 'crm.delete', 'crm:lead_list'


class LeadBulk(CRMView):
    """Assign, close or delete the ticked leads. Rows the person may not touch are ignored."""
    http_method_names, required_permission = ['post'], 'crm.edit'

    def post(self, request):
        ids = [int(value) for value in request.POST.getlist('ids')[:200] if value.isdigit()]
        action = request.POST.get('action', '')
        permission = 'crm.delete' if action == 'delete' else 'crm.edit'
        rows = list(self.visible(Lead, permission).filter(pk__in=ids).select_related('unit', 'owner'))
        form = {'assign': AssignForm, 'lost': LostForm}.get(action)
        if form:
            form = form(request.POST, tenant=self.tenant, user=request.user)
        if not rows or action not in ('assign', 'lost', 'delete') or (form and not form.is_valid()):
            messages.error(request, 'Tick at least one lead and choose what to do with it.')
            return self.back('crm:lead_list')
        done, problems = 0, []
        for lead in rows:
            try:
                if action == 'assign':
                    assignment.assign(lead, form.cleaned_data['owner'], actor=request.user)
                elif action == 'lost':
                    leads.close_lost(lead, form.cleaned_data['reason'], actor=request.user)
                else:
                    trash(lead, actor=request.user, request=request)
                done += 1
            except ValidationError as error:
                problems.append(f'{lead}: {explain(error)}')
        word = {'assign': 'reassigned', 'lost': 'closed', 'delete': 'moved to the trash'}[action]
        if done:
            messages.success(request, f'{done} lead(s) {word}.')
        if problems:
            messages.warning(request, ' '.join(problems[:3]))
        return self.back('crm:lead_list')
