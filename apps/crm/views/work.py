"""Overview, follow-ups, activity log, files, search box, saved views."""
from datetime import timedelta
from urllib.parse import parse_qsl, urlencode

from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db.models import Case, Count, Sum, When
from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import NoReverseMatch, reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.accounts.templatetags.ui_tags import ft_datetime
from apps.tenants.query import for_tenant
from fieldtrack.hx import changed, refused, wants_row

from ..forms import ActivityForm, FollowUpForm
from ..models import (
    AMCContract, AMCVisit, Account, Activity, Attachment, Contact, FollowUp, Lead, Opportunity, Product, Quotation, SavedView,
    ServiceTicket, SiteSurvey,
)
from ..scoping import can, visible_attachments
from ..services import activities, files
from ..services.records import trash
from apps.admin_panel.dashboard_cache import cached_dashboard_data
from .base import ActionView, Column, CRMView, Filter, ListView, Tab, day_range, explain
from .deals import pipeline_totals
from .leads import person, text_search

PARENTS = {'lead': Lead, 'opportunity': Opportunity, 'account': Account, 'contact': Contact}
FILE_PARENTS = {'lead': (Lead, 'crm'), 'opportunity': (Opportunity, 'crm'), 'account': (Account, 'crm'),
                'survey': (SiteSurvey, 'crm_crm_service'), 'visit': (AMCVisit, 'crm_crm_service'),
                'ticket': (ServiceTicket, 'crm_crm_service')}


class Overview(CRMView):
    """What needs doing now, then how the pipeline stands."""

    def get(self, request):
        # Asked for again within seconds (menu, back, refresh) it is not counted again; own changes show at once.
        return self.render('crm/overview.html', cached_dashboard_data(request.user, 'crm', self.numbers, self.tenant.pk))

    def numbers(self):
        request = self.request
        now, today = timezone.now(), timezone.localdate()
        start, end = day_range(today, today)
        leads_, deals = self.visible(Lead), self.visible(Opportunity)
        open_leads = leads_.filter(status__in=Lead.OPEN)
        mine = self.visible(FollowUp).filter(status=FollowUp.OPEN)
        if self.employee:
            mine = mine.filter(assignee=self.employee)
        waiting = open_leads.filter(responded_at=None)
        quotes = self.visible(Quotation) if can(request.user, 'crm_crm_quotations.view') else Quotation.objects.none()
        service = can(request.user, 'crm_crm_service.view')
        month_start, _ = day_range(today.replace(day=1), today)
        won = deals.filter(stage__is_won=True, closed_at__gte=month_start)
        late = list(waiting.filter(response_due_at__lt=now).select_related('unit').order_by('response_due_at')[:6])
        new = list(waiting.exclude(response_due_at__lt=now).select_related('unit').order_by('response_due_at')[:max(2, 8 - len(late))])
        return {
            'late_leads': late, 'new_leads': new, 'lead_groups': [{'late': True, 'rows': late}, {'late': False, 'rows': new}],
            'followups': mine.filter(due_at__lt=end).select_related('lead', 'opportunity', 'account', 'assignee').order_by('due_at')[:8],
            'followup_count': mine.filter(due_at__lt=end).count(),
            'late_count': waiting.filter(response_due_at__lt=now).count(), 'open_leads': open_leads.count(),
            'unassigned': open_leads.filter(owner=None).count(),
            'approvals': quotes.filter(status=Quotation.PENDING).select_related('account', 'owner')[:5] if can(request.user, 'crm_crm_quotations.approve') else [],
            'expiring': quotes.filter(status=Quotation.SENT, valid_until__lte=today + timedelta(days=3)).select_related('account')[:5],
            'renewals': self.visible(AMCContract).filter(status='active', end_date__lte=today + timedelta(days=60)).select_related('account').order_by('end_date')[:5] if service else [],
            'closing': deals.filter(closed_at=None, expected_close__lte=today + timedelta(days=7)).select_related('account', 'stage').order_by('expected_close')[:5],
            'totals': pipeline_totals(deals), 'won': pipeline_sum(won), 'mine_only': bool(self.employee),
        }


def pipeline_sum(rows):
    return rows.aggregate(count=Count('pk'), amount=Sum('amount'))


class FollowUps(ListView):
    model, page, title, icon = FollowUp, 'followups', 'Follow-ups', 'phone-call'
    subtitle, default_order, template = 'Planned calls and visits, most urgent first.', 'due_at', 'crm/followups.html'
    search_hint, empty_text = 'Search follow-ups', 'Nothing planned here. Open a lead or deal to plan the next call.'
    columns = (
        Column('title', 'What', lambda item: item.title, 'title', 'title'),
        Column('parent', 'About', lambda item: str(item.parent or '')),
        Column('due', 'Due', lambda item: item.due_at, 'due', 'due_at'),
        Column('assignee', 'Who', lambda item: person(item.assignee), 'person', 'assignee__first_name'),
    )
    tabs = (
        Tab('due', 'Due today', lambda rows, view: rows.filter(status='open', due_at__lt=day_range(timezone.localdate(), timezone.localdate())[1])),
        Tab('upcoming', 'Later', lambda rows, view: rows.filter(status='open', due_at__gte=day_range(timezone.localdate(), timezone.localdate())[1])),
        Tab('done', 'Done', lambda rows, view: rows.filter(status='done')),
    )
    filters = (Filter('who', 'Whose', lambda view: (('me', 'Only mine'),),
                      lambda rows, value, view: rows.filter(assignee=view.employee) if view.employee else rows),)

    def queryset(self):
        return super().queryset().select_related('lead', 'opportunity', 'account', 'assignee')

    def search(self, rows, text):
        return text_search(rows, text, ('title', 'lead__name', 'lead__company', 'opportunity__name', 'account__name'))


class FollowUpAction(CRMView):
    """Done, undo, postpone. Answers with the updated line, so the page does not reload."""
    http_method_names, required_permission = ['post'], 'crm.edit'

    def post(self, request, pk, action):
        item = self.record(FollowUp, pk, self.required_permission)
        try:
            if action == 'done':
                item = activities.finish(item, actor=request.user, note=request.POST.get('note', '')[:1000])
            elif action == 'undo':
                item = activities.reopen(item)
            elif action == 'cancel':
                item = activities.finish(item, actor=request.user, cancelled=True)
            else:
                days = request.POST.get('days', '1')
                moment = timezone.localtime(max(item.due_at, timezone.now())) + timedelta(days=int(days) if days in ('1', '3', '7') else 1)
                item = activities.postpone(item, moment)
        except ValidationError as error:
            if wants_row(request):
                return refused(explain(error))
            messages.error(request, explain(error))
        if wants_row(request):
            said = {'done': 'Done', 'undo': 'Open again', 'cancel': 'Cancelled'}.get(action) or f'Moved to {ft_datetime(item.due_at)}'
            return changed(request, self.render('crm/_followup.html', {'item': item, 'show_parent': request.POST.get('parent') == '1'}),
                           toast=f'{item.title}: {said[0].lower()}{said[1:]}.')
        return self.back('crm:followups')


class ActivityLog(ListView):
    model, page, title, icon = Activity, 'activities', 'Activity log', 'history'
    subtitle, default_order = 'Calls, messages, visits and changes.', '-happened_at'
    search_hint, empty_text = 'Search the log', 'Calls and notes you log appear here.'
    columns = (
        Column('when', 'When', lambda item: item.happened_at, 'datetime', 'happened_at'),
        Column('kind', 'Kind', lambda item: item.get_kind_display(), 'badge', 'kind'),
        Column('summary', 'What', lambda item: item.summary, 'title'),
        Column('about', 'About', lambda item: str(item.lead or item.opportunity or item.account or item.contact or '')),
        Column('who', 'Who', lambda item: item.actor_name, 'person'),
        Column('body', 'Note', lambda item: item.body[:200]),
    )
    filters = (
        Filter('kind', 'Kind', lambda view: Activity.KINDS, lambda rows, value, view: rows.filter(kind=value)),
        Filter('days', 'Period', lambda view: (('1', 'Today'), ('7', '7 days'), ('30', '30 days')),
               lambda rows, value, view: rows.filter(happened_at__gte=day_range(timezone.localdate() - timedelta(days=int(value) - 1), timezone.localdate())[0])),
    )

    def queryset(self):
        return super().queryset().select_related('lead', 'opportunity', 'account', 'contact', 'actor__employee_master', 'actor__employee_profile')

    def search(self, rows, text):
        return text_search(rows, text, ('summary', 'body'))

    def row_url(self, item):
        parent = item.lead or item.opportunity or item.account or item.contact
        return parent.get_absolute_url() if parent else ''


class RecordAction(ActionView):
    """Base for actions on a lead, deal, account or contact given by ``kind`` in the address."""
    required_permission = 'crm.edit'

    def post(self, request, kind, pk):
        self.model = PARENTS[kind]
        return super().post(request, pk)


class LogCall(RecordAction):
    def perform(self, record, data):
        post = self.request.POST
        moment = parse_datetime(post.get('followup_at', '')) if post.get('followup_at') else None
        if moment and timezone.is_naive(moment):
            moment = timezone.make_aware(moment)
        _, suggest_lost = activities.log_call(record, post.get('outcome', ''), actor=self.request.user, employee=self.employee,
                                              note=post.get('note', '')[:4000], followup_at=moment)
        if suggest_lost:
            messages.warning(self.request, f'{record.no_answer_count} calls without an answer. Consider closing this lead.')
            return None
        if record.next_followup_at:
            return f'Call saved. Next call {timezone.localtime(record.next_followup_at):%d %b, %H:%M}.'
        return 'Call saved.'


class LogActivity(RecordAction):
    form_class = ActivityForm

    def perform(self, record, data):
        first_line = data['body'].strip().splitlines()[0]
        label = dict(Activity.KINDS)[data['kind']]
        activities.log(record, data['kind'], first_line if data['kind'] == 'note' else f'{label}: {first_line}',
                       actor=self.request.user, body=data['body'] if data['body'].strip() != first_line else '')
        return 'Saved to the timeline.'


class PlanFollowUp(RecordAction):
    form_class = FollowUpForm

    def perform(self, record, data):
        if isinstance(record, Contact):
            raise ValidationError('Plan follow-ups on a lead, deal or account.')
        activities.plan(record, data['title'], data['due_at'], assignee=data['assignee'] or record.owner or self.employee,
                        actor=self.request.user)
        return f"Planned for {timezone.localtime(data['due_at']):%d %b, %H:%M}."


class Upload(CRMView):
    http_method_names = ['post']
    required_permission = 'crm.edit'

    def dispatch(self, request, *args, **kwargs):
        self.required_permission = f"{FILE_PARENTS[kwargs['kind']][1]}.edit"
        return super().dispatch(request, *args, **kwargs)

    def post(self, request, kind, pk):
        record = self.record(FILE_PARENTS[kind][0], pk, self.required_permission)
        try:
            saved = [files.attach(record, kind, upload, actor=request.user) for upload in request.FILES.getlist('files')[:10]]
        except ValidationError as error:
            if 'application/json' in request.headers.get('Accept', ''):
                return JsonResponse({'error': explain(error)}, status=422)
            messages.error(request, explain(error))
            return redirect(record)
        if 'application/json' in request.headers.get('Accept', ''):
            return JsonResponse({'saved': len(saved)})
        messages.success(request, f'{len(saved)} file(s) added.') if saved else messages.error(request, 'Choose a file first.')
        return redirect(record)


class DeleteFile(CRMView):
    http_method_names = ['post']

    def dispatch(self, request, *args, **kwargs):
        # Service engineers have no rights on the CRM module itself, only on service jobs.
        if request.user.is_authenticated and not can(request.user, 'crm.edit'):
            self.required_permission = 'crm_crm_service.edit'
        else:
            self.required_permission = 'crm.edit'
        return super().dispatch(request, *args, **kwargs)

    def post(self, request, pk):
        item = visible_attachments(request.user, self.tenant).filter(pk=pk).first()
        if item is None:
            messages.error(request, 'That file is already gone.')
            return self.back('crm:overview')
        trash(item, actor=request.user, request=request)
        messages.success(request, f'{item.name} is in the trash.')
        return self.back('crm:overview')


class Pick(CRMView):
    """Suggestions for the type-to-search fields."""
    KINDS = {
        'account': (Account, ('name', 'city'), ('phone',), 'crm.view'),
        'contact': (Contact, ('name', 'account__name'), ('phones__number',), 'crm.view'),
        'deal': (Opportunity, ('name', 'account__name'), (), 'crm.view'),
        'contract': (AMCContract, ('number', 'title', 'account__name'), (), 'crm_crm_service.view'),
        'product': (Product, ('name', 'sku', 'brand'), (), 'crm_crm_products.view'),
    }

    def dispatch(self, request, *args, **kwargs):
        self.required_permission = self.KINDS[kwargs['kind']][3]
        return super().dispatch(request, *args, **kwargs)

    def get(self, request, kind):
        model, names, phones, _ = self.KINDS[kind]
        rows = self.visible(model)
        text = request.GET.get('q', '').strip()[:60]
        if text:
            rows = text_search(rows, text, names, phones)
        related = request.GET.get('account', '')
        if related.isdigit() and kind in ('contact', 'deal', 'contract'):
            rows = rows.filter(account_id=related)
        if kind == 'product':
            unit = request.GET.get('unit', '')
            rows = rows.filter(is_active=True).prefetch_related('prices')
            if unit.isdigit():
                rows = rows.annotate(other_unit=Case(When(unit_id=unit, then=0), default=1)).order_by('other_unit', 'name')
            items = [{'id': item.pk, 'text': item.name, 'hint': item.sku, 'price': str(item.price_on() if item.price_on() is not None else ''),
                      'tax': str(item.tax_percent), 'unit_label': item.unit_label} for item in rows[:12]]
        else:
            if kind != 'account':
                rows = rows.select_related('account')
            items = [{'id': item.pk, 'text': str(item), 'hint': item.city if kind == 'account' else str(item.account or '')} for item in rows[:12]]
        return JsonResponse({'items': items})


class SaveView(CRMView):
    http_method_names = ['post']

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and not can(request.user, 'crm.view'):
            self.required_permission = 'crm_crm_service.view'
        return super().dispatch(request, *args, **kwargs)

    def post(self, request):
        page, name = request.POST.get('page', '')[:30], request.POST.get('name', '').strip()[:60]
        try:
            url = reverse(f'crm:{page}')
        except NoReverseMatch:
            return redirect('crm:overview')
        query = urlencode([(key, value) for key, value in parse_qsl(request.POST.get('query', '').lstrip('?')[:1000])
                           if key in ('q', 'tab', 'sort', 'unit', 'status', 'source', 'owner', 'type', 'credit', 'flag', 'kind',
                                      'days', 'who', 'state', 'stage', 'engineer', 'category', 'size')])
        if not name:
            messages.error(request, 'Give the view a name.')
        elif for_tenant(SavedView, self.tenant).filter(user=request.user).count() >= 50:
            messages.error(request, 'You have 50 saved views. Delete one first.')
        else:
            SavedView.objects.update_or_create(user=request.user, page=page, name=name, defaults={
                'tenant': self.tenant, 'query': query, 'is_shared': bool(request.POST.get('shared')) and can(request.user, 'crm.approve')})
            messages.success(request, f'View "{name}" saved.')
        return redirect(f'{url}?{query}')


class DeleteSavedView(CRMView):
    http_method_names = ['post']

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated and not can(request.user, 'crm.view'):
            self.required_permission = 'crm_crm_service.view'
        return super().dispatch(request, *args, **kwargs)

    def post(self, request, pk):
        SavedView.objects.filter(tenant=self.tenant, user=request.user, pk=pk).delete()
        messages.success(request, 'View deleted.')
        return self.back('crm:overview')

