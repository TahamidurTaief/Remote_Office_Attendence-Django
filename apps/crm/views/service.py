"""Site surveys, AMC contracts, visits and service tickets."""
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db.models import Count, Q
from django.http import JsonResponse
from django.utils import timezone

from ..forms import ContractForm, SurveyForm, TicketForm, VisitForm
from ..models import AMCContract, AMCVisit, Opportunity, ServiceTicket, SiteSurvey
from ..scoping import can
from ..services import service_desk
from .base import ActionView, Column, CRMView, DeleteView, Filter, FormPage, ListView, Tab, explain
from .leads import person, text_search, unit_filter

AREA = 'crm_crm_service'
CONTRACT_TONE = {'active': 'success', 'expired': 'danger', 'cancelled': 'neutral', 'renewed': 'info'}
TICKET_TONE = {'open': 'warning', 'in_progress': 'info', 'resolved': 'success', 'closed': 'neutral'}
VISIT_TONE = {'planned': 'info', 'done': 'success', 'cancelled': 'neutral', 'scheduled': 'info'}


class ServiceHome(CRMView):
    """Today's work for engineers; contracts and tickets that need somebody for the rest."""
    area, required_permission = AREA, f'{AREA}.view'

    def get(self, request):
        today = timezone.localdate()
        visits = self.visible(AMCVisit).filter(status='planned').select_related('contract__account', 'engineer')
        surveys = self.visible(SiteSurvey).filter(status='scheduled').select_related('opportunity__account', 'engineer')
        tickets = self.visible(ServiceTicket).filter(status__in=ServiceTicket.OPEN_STATES).select_related('account', 'engineer')
        contracts = self.visible(AMCContract).filter(status='active')
        return self.render('crm/service.html', {
            'visits': visits.filter(due_date__lte=today + timedelta(days=14)).order_by('due_date')[:10],
            'surveys': surveys.order_by('scheduled_at')[:10], 'tickets': tickets.order_by('due_at')[:10],
            'renewals': contracts.filter(end_date__lte=today + timedelta(days=60)).select_related('account').order_by('end_date')[:10],
            'counts': {
                'contracts': contracts.count(), 'tickets': tickets.count(),
                'late_tickets': tickets.filter(due_at__lt=timezone.now()).count(),
                'late_visits': visits.filter(due_date__lt=today).count()},
        })


class ContractList(ListView):
    area, required_permission = AREA, f'{AREA}.view'
    model, page, title, icon = AMCContract, 'contract_list', 'AMC contracts', 'shield-check'
    subtitle, default_order = 'Maintenance contracts, the next to end first.', 'end_date'
    add_url, add_label = 'crm:contract_add', 'New contract'
    search_hint, empty_text = 'Number, customer or title', 'Create a contract after handover, or with the button above.'
    columns = (
        Column('number', 'Number', lambda item: item.number, 'title', 'number'),
        Column('account', 'Customer', lambda item: item.account.name, sort='account__name'),
        Column('title', 'Title', lambda item: item.title),
        Column('status', 'Status', lambda item: item.get_status_display(), 'badge', 'status', tone=lambda item: CONTRACT_TONE[item.status]),
        Column('ends', 'Ends', lambda item: item.end_date, 'date', 'end_date'),
        Column('value', 'Value', lambda item: item.value, 'money', 'value'),
        Column('visits', 'Visits done', lambda item: f'{item.done_visits} of {item.all_visits}'),
        Column('engineer', 'Engineer', lambda item: person(item.engineer), 'person', 'engineer__first_name'),
    )
    tabs = (
        Tab('active', 'Active', lambda rows, view: rows.filter(status='active')),
        Tab('ending', 'Ending in 60 days', lambda rows, view: rows.filter(status='active', end_date__lte=timezone.localdate() + timedelta(days=60))),
        Tab('all', 'All', lambda rows, view: rows),
    )
    filters = (unit_filter(),)

    def queryset(self):
        live = Q(visits__is_trashed=False)
        return super().queryset().select_related('account', 'engineer').annotate(
            all_visits=Count('visits', filter=live & ~Q(visits__status='cancelled')),
            done_visits=Count('visits', filter=live & Q(visits__status='done')))

    def search(self, rows, text):
        return text_search(rows, text, ('number', 'account__name', 'title'))


class TicketList(ListView):
    area, required_permission = AREA, f'{AREA}.view'
    model, page, title, icon = ServiceTicket, 'ticket_list', 'Service tickets', 'ticket'
    subtitle, default_order = 'Problems customers reported.', 'due_at'
    add_url, add_label = 'crm:ticket_add', 'New ticket'
    search_hint, empty_text = 'Number, customer or problem', 'No tickets here.'
    columns = (
        Column('number', 'Number', lambda item: item.number, 'title', 'number'),
        Column('account', 'Customer', lambda item: item.account.name, sort='account__name'),
        Column('title', 'Problem', lambda item: item.title),
        Column('priority', 'Priority', lambda item: item.get_priority_display(), 'badge', 'priority',
               tone=lambda item: {'urgent': 'danger', 'high': 'warning'}.get(item.priority, 'neutral')),
        Column('status', 'Status', lambda item: item.get_status_display(), 'badge', 'status', tone=lambda item: TICKET_TONE[item.status]),
        Column('due', 'Due', lambda item: item.due_at if item.status in ServiceTicket.OPEN_STATES else None, 'due', 'due_at'),
        Column('engineer', 'Engineer', lambda item: person(item.engineer), 'person', 'engineer__first_name'),
    )
    tabs = (
        Tab('open', 'Open', lambda rows, view: rows.filter(status__in=ServiceTicket.OPEN_STATES)),
        Tab('late', 'Overdue', lambda rows, view: rows.filter(status__in=ServiceTicket.OPEN_STATES, due_at__lt=timezone.now())),
        Tab('all', 'All', lambda rows, view: rows),
    )
    filters = (Filter('priority', 'Priority', lambda view: ServiceTicket.PRIORITIES, lambda rows, value, view: rows.filter(priority=value)),)

    def queryset(self):
        return super().queryset().select_related('account', 'engineer')

    def search(self, rows, text):
        return text_search(rows, text, ('number', 'account__name', 'title'))


class ContractEdit(FormPage):
    area, model, form_class, noun, icon, list_url = AREA, AMCContract, ContractForm, 'contract', 'shield-check', 'crm:contract_list'

    def guard(self, record):
        if record and record.status != AMCContract.ACTIVE:
            raise ValidationError('Only an active contract can be changed.')

    def initial(self):
        data = super().initial()
        today = timezone.localdate()
        data.update(start_date=today, end_date=today.replace(year=today.year + 1, day=min(today.day, 28)) - timedelta(days=1),
                    owner=self.employee.pk if self.employee else None)
        deal = self.request.GET.get('opportunity', '')
        deal = self.visible(Opportunity).filter(pk=deal).first() if deal.isdigit() and can(self.request.user, 'crm.view') else None
        if deal:
            data.update(account=deal.account_id, unit=deal.unit_id, contact=deal.contact_id, opportunity=deal.pk,
                        title=f'Maintenance: {deal.name}'[:200], owner=deal.owner_id or data['owner'])
        elif self.units():
            data.setdefault('unit', self.units()[0].pk)
        return data

    def save(self, form, record):
        contract = form.save(commit=False)
        if record is None:
            return service_desk.create_contract(contract, actor=self.request.user)
        contract.save()
        if {'start_date', 'end_date', 'visits_per_year', 'engineer'} & set(form.changed_data):
            service_desk.plan_visits(contract, actor=self.request.user)
        if 'end_date' in form.changed_data:  # a new end needs its own reminders
            AMCContract.objects.filter(pk=contract.pk).update(renewal_alerts=[])
        return contract


class ContractDetail(CRMView):
    area, required_permission = AREA, f'{AREA}.view'

    def get(self, request, pk):
        contract = self.record(AMCContract, pk, queryset=lambda rows: rows.select_related('account', 'unit', 'contact', 'owner', 'engineer', 'opportunity', 'renewed_from'))
        return self.render('crm/contract_detail.html', {
            'record': contract, 'contract': contract, 'tone': CONTRACT_TONE[contract.status],
            'visits': [(visit, VISIT_TONE[visit.status]) for visit in contract.visits.filter(is_trashed=False).select_related('engineer')],
            'tickets': [(item, TICKET_TONE[item.status]) for item in contract.tickets.filter(is_trashed=False)[:10]],
            'renewed_to': AMCContract.objects.filter(renewed_from=contract, is_trashed=False).first(),
            'sees_customer': can(request.user, 'crm.view'),
        })


class ServiceAction(ActionView):
    area, required_permission = AREA, f'{AREA}.edit'


class ContractRenew(ServiceAction):
    model = AMCContract

    def perform(self, contract, data):
        renewed = service_desk.renew_contract(contract, actor=self.request.user)
        return f'{renewed.number} follows {contract.number}. Check dates and value.', renewed.get_absolute_url()


class ContractDelete(DeleteView):
    area, model, required_permission, list_url = AREA, AMCContract, f'{AREA}.delete', 'crm:contract_list'


class VisitEdit(FormPage):
    area, model, form_class, noun, icon, list_url = AREA, AMCVisit, VisitForm, 'visit', 'calendar-check', 'crm:service'

    def guard(self, record):
        if record.status != 'planned':
            raise ValidationError('This visit is already closed.')

    def save(self, form, record):
        return service_desk.save_visit(form.save(commit=False), actor=self.request.user)


class VisitDetail(CRMView):
    area, required_permission = AREA, f'{AREA}.view'

    def get(self, request, pk):
        visit = self.record(AMCVisit, pk, queryset=lambda rows: rows.select_related('contract__account', 'contract__contact', 'engineer'))
        return self.render('crm/visit_detail.html', {
            'record': visit, 'visit': visit, 'tone': VISIT_TONE[visit.status], 'kind': 'visit', 'contract': visit.contract,
            'attachments': visit.attachments.filter(is_trashed=False), 'sees_customer': can(request.user, 'crm.view')})


class JSONAction(ServiceAction):
    """Also used by the offline queue of the page, which needs a plain yes or no instead of a redirect."""

    def post(self, request, pk):
        if 'application/json' not in request.headers.get('Accept', ''):
            return super().post(request, pk)
        record = self.record(self.model, pk, self.required_permission)
        try:
            self.perform(record, {})
        except ValidationError as error:
            return JsonResponse({'error': explain(error)}, status=422)
        return JsonResponse({'ok': True, 'url': record.get_absolute_url()})


class VisitComplete(JSONAction):
    model = AMCVisit

    def perform(self, visit, data):
        post = self.request.POST
        if visit.status == 'done' and visit.report == post.get('report', '')[:10000]:
            return 'Visit saved.'  # the same report arriving twice after a lost connection
        service_desk.complete_visit(visit, actor=self.request.user, report=post.get('report', '')[:10000],
                                    signed_by=post.get('signed_by', ''), signature=post.get('signature', ''))
        return 'Visit saved.'


class SurveyEdit(FormPage):
    area, model, form_class, noun, icon, list_url = AREA, SiteSurvey, SurveyForm, 'site survey', 'clipboard-list', 'crm:service'

    def guard(self, record):
        if record and record.status != 'scheduled':
            raise ValidationError('This survey is already closed.')

    def initial(self):
        moment = (timezone.localtime() + timedelta(days=1)).replace(hour=11, minute=0)
        return {**super().initial(), 'scheduled_at': moment, 'engineer': self.request.GET.get('engineer')}

    def save(self, form, record):
        return service_desk.save_survey(form.save(commit=False), actor=self.request.user)


class SurveyDetail(CRMView):
    area, required_permission = AREA, f'{AREA}.view'

    def get(self, request, pk):
        survey = self.record(SiteSurvey, pk, queryset=lambda rows: rows.select_related('opportunity__account', 'opportunity__contact', 'opportunity__unit', 'engineer'))
        return self.render('crm/survey_detail.html', {
            'record': survey, 'survey': survey, 'tone': VISIT_TONE[survey.status], 'kind': 'survey',
            'checklist': [(index, item, survey.checklist.get(item, False)) for index, item in enumerate(survey.opportunity.unit.survey_checklist)],
            'attachments': survey.attachments.filter(is_trashed=False), 'sees_deal': can(request.user, 'crm.view')})


class SurveyComplete(JSONAction):
    model = SiteSurvey

    def perform(self, survey, data):
        post = self.request.POST
        ticked = {item: f'check-{index}' in post for index, item in enumerate(survey.opportunity.unit.survey_checklist)}
        service_desk.complete_survey(survey, actor=self.request.user, checklist=ticked, findings=post.get('findings', '').strip()[:10000])
        return 'Survey saved.'


class SurveyCancel(ServiceAction):
    model = SiteSurvey

    def perform(self, survey, data):
        if survey.status != 'scheduled':
            raise ValidationError('This survey is already closed.')
        survey.status = 'cancelled'
        service_desk.save_survey(survey, actor=self.request.user)
        return 'Survey cancelled.'


class TicketEdit(FormPage):
    area, model, form_class, noun, icon, list_url = AREA, ServiceTicket, TicketForm, 'ticket', 'ticket', 'crm:ticket_list'

    def initial(self):
        data = super().initial()
        contract = self.request.GET.get('contract', '')
        contract = self.visible(AMCContract).filter(pk=contract).first() if contract.isdigit() else None
        if contract:
            data.update(account=contract.account_id, contract=contract.pk, engineer=contract.engineer_id, contact=contract.contact_id)
        return data

    def save(self, form, record):
        ticket = form.save(commit=False)
        if record is None:
            return service_desk.open_ticket(ticket, actor=self.request.user)
        ticket.save()
        return ticket


class TicketDetail(CRMView):
    area, required_permission = AREA, f'{AREA}.view'

    def get(self, request, pk):
        ticket = self.record(ServiceTicket, pk, queryset=lambda rows: rows.select_related('account', 'contract', 'contact', 'engineer'))
        return self.render('crm/ticket_detail.html', {
            'record': ticket, 'ticket': ticket, 'tone': TICKET_TONE[ticket.status], 'kind': 'ticket', 'statuses': ServiceTicket.STATUSES,
            'attachments': ticket.attachments.filter(is_trashed=False), 'sees_customer': can(request.user, 'crm.view')})


class TicketStatus(ServiceAction):
    model = ServiceTicket

    def perform(self, ticket, data):
        service_desk.update_ticket(ticket, actor=self.request.user, status=self.request.POST.get('status', ''),
                                   resolution=self.request.POST.get('resolution', '')[:5000])
        return f'{ticket.number} updated.'


class TicketDelete(DeleteView):
    area, model, required_permission, list_url = AREA, ServiceTicket, f'{AREA}.delete', 'crm:ticket_list'
