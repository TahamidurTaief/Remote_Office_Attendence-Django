from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Count, F, Sum
from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.functional import cached_property

from apps.accounts.templatetags.ui_tags import ft_datetime, money
from apps.tenants.query import for_tenant

from ..forms import LostForm, OpportunityForm, ProjectForm
from ..models import LostReason, Opportunity, PipelineStage
from ..scoping import can
from ..services import activities, assignment, pipeline
from .base import ActionView, CRMView, DeleteView, FormPage, RowEdit, explain
from .leads import assignees, owner_filter, record_context, text_search

FIRST, CARDS = 4, 30


class Pipeline(CRMView):
    """Board of one business unit. Each column starts with the cards that fit on a screen; scrolling on asks for the next 30."""

    def deals(self):
        rows = self.visible(Opportunity).filter(unit=self.unit).select_related('account', 'owner', 'stage')
        text = self.request.GET.get('q', '').strip()[:100]
        if text:
            rows = text_search(rows, text, ('name', 'account__name', 'contact__name'))
        owner = self.request.GET.get('owner', '')
        if owner in {str(key) for key, _ in self.owner_choices}:
            rows = rows.filter(**({'owner__isnull': True} if owner == 'none' else {'owner_id': owner}))
        return rows

    @cached_property
    def owner_choices(self):
        return owner_filter().choices(self)

    def get(self, request):
        units = self.units()
        self.unit = next((unit for unit in units if str(unit.pk) == request.GET.get('unit')), units[0])
        stages = list(self.unit.stages.all())
        rows = self.deals()
        if request.headers.get('HX-Request') and request.GET.get('stage'):
            stage = next((item for item in stages if str(item.pk) == request.GET['stage']), stages[0])
            offset = request.GET.get('offset', '0')
            return self.render('crm/_cards.html', {
                **self.column(rows, stage, int(offset) if offset.isdigit() else 0),
                'q': request.GET.get('q', ''), 'owner': request.GET.get('owner', '')})
        totals = {row['stage']: row for row in rows.order_by().values('stage').annotate(count=Count('pk'), amount=Sum('amount'))}
        columns = [{**self.column(rows, stage), 'count': totals.get(stage.pk, {}).get('count', 0),
                    'amount': totals.get(stage.pk, {}).get('amount') or 0} for stage in stages]
        return self.render('crm/pipeline.html', {
            'columns': columns, 'units': units, 'unit': self.unit, 'owners': self.owner_choices, 'q': request.GET.get('q', ''),
            'owner': request.GET.get('owner', ''), 'has_deals': bool(totals), 'assignees': assignees(self),
            'lost_reasons': list(for_tenant(LostReason, self.tenant).filter(is_active=True).values_list('pk', 'name')),
        })

    @staticmethod
    def column(rows, stage, offset=0):
        size = CARDS if offset else FIRST
        cards = list(rows.filter(stage=stage).order_by('-stage_changed_at', '-pk')[offset:offset + size + 1])
        return {'stage': stage, 'cards': cards[:size], 'next_offset': offset + size if len(cards) > size else None}


class DealMove(CRMView):
    """Used by the board and by the stage buttons on the deal page."""
    http_method_names, required_permission = ['post'], 'crm.edit'

    def post(self, request, pk):
        deal = self.record(Opportunity, pk, self.required_permission)
        stage = PipelineStage.objects.filter(tenant=self.tenant, pk=request.POST.get('stage') or 0).first() \
            if request.POST.get('stage', '').isdigit() else None
        reason = LostReason.objects.filter(tenant=self.tenant, pk=request.POST['reason']).first() \
            if request.POST.get('reason', '').isdigit() else None
        wants_json = 'application/json' in request.headers.get('Accept', '')
        try:
            if stage is None:
                raise ValidationError('That stage does not exist any more. Reload the page.')
            deal = pipeline.move(deal, stage, actor=request.user, lost_reason=reason, lost_note=request.POST.get('note', ''))
        except (ValidationError, PermissionDenied) as error:
            if wants_json:
                return JsonResponse({'error': explain(error), 'url': deal.get_absolute_url()}, status=422)
            messages.error(request, explain(error))
            return redirect(deal)
        if wants_json:
            totals = self.visible(Opportunity).filter(unit=deal.unit).order_by().values('stage').annotate(count=Count('pk'), amount=Sum('amount'))
            return JsonResponse({
                'ok': True, 'won': stage.is_won, 'url': deal.get_absolute_url(),
                'offer_project': stage.is_won and deal.unit.creates_project and not deal.project_id,
                'columns': {row['stage']: {'count': row['count'], 'amount': money(row['amount'] or 0)} for row in totals}})
        messages.success(request, f'{deal.name}: {stage.name}.')
        return redirect(deal)


class DealSet(RowEdit, CRMView):
    """Owner or date of the next step, changed on the card or on the page of the deal."""
    model, fields, row_id, gone_url = Opportunity, ('owner', 'next'), 'deal-', 'crm:pipeline'

    def set_owner(self, deal, value):
        person = self.person_from(value)
        assignment.hand_over(deal, person, actor=self.request.user)
        return f'{deal.name} now belongs to {person.get_full_name()}.'

    def set_next(self, deal, value):
        if not deal.is_open:
            raise ValidationError('This deal is closed.')
        try:
            day = parse_date(value)
        except ValueError:
            day = None
        if day is None or day < timezone.localdate():
            raise ValidationError('Choose today or a later day.')
        item = activities.set_next(deal, day, employee=self.employee, actor=self.request.user)
        return f'{item.title}: {ft_datetime(item.due_at)}.'

    def fresh(self, pk):
        return self.visible(Opportunity).select_related('account', 'owner', 'stage').filter(pk=pk).first()

    def draw(self, deal):
        return self.render('crm/_card.html', {'deal': deal})


class DealEdit(FormPage):
    model, form_class, noun, icon, list_url = Opportunity, OpportunityForm, 'deal', 'target', 'crm:pipeline'

    def initial(self):
        return {'unit': self.units()[0].pk if self.units() else None, **super().initial()}

    def save(self, form, record):
        deal = form.save()
        if record is None:
            activities.log(deal, 'system', 'Deal created', actor=self.request.user)
        return deal


class DealDetail(CRMView):
    def get(self, request, pk):
        deal = self.record(Opportunity, pk, queryset=lambda rows: rows.select_related(
            'unit', 'stage', 'account', 'contact', 'owner', 'source', 'branch', 'lead', 'project', 'lost_reason').prefetch_related('contact__phones'))
        options = {'tenant': self.tenant, 'user': request.user}
        won = deal.stage.is_won
        return self.render('crm/opportunity_detail.html', {
            **record_context(self, deal), 'deal': deal, 'assignees': assignees(self),
            'details': [(item['label'], deal.details.get(item['key'])) for item in deal.unit.lead_fields if deal.details.get(item['key'])],
            'quotations': deal.quotations.filter(is_trashed=False).order_by('-pk')[:10] if can(request.user, 'crm_crm_quotations.view') else [],
            'surveys': deal.surveys.filter(is_trashed=False).select_related('engineer'),
            'contracts': deal.contracts.filter(is_trashed=False), 'lost_form': LostForm(**options),
            'project_form': ProjectForm(record=deal, **options) if won and not deal.project_id and deal.unit.creates_project else None,
            'quote_may': self.may('crm_crm_quotations'), 'service_may': self.may('crm_crm_service'),
            **self.stage_steps(deal),
        })

    @staticmethod
    def stage_steps(deal):
        stages = list(deal.unit.stages.all())
        steps = [{'stage': stage, 'missing': '' if stage.is_lost or stage.pk == deal.stage_id
                  else ', '.join(pipeline.missing_for(deal, stage)).lower()} for stage in stages]
        following = next((step for step in steps if step['stage'].sort_order > deal.stage.sort_order and not step['stage'].is_lost), None)
        return {'stage_steps': steps, 'lost_stage': next((stage.pk for stage in stages if stage.is_lost), ''),
                'next_missing': f"{following['stage'].name} needs: {following['missing']}." if deal.is_open and following and following['missing'] else ''}


class DealProject(ActionView):
    model, required_permission, form_class = Opportunity, 'crm.edit', ProjectForm

    def perform(self, deal, data):
        project = pipeline.create_project(deal, actor=self.request.user, **data)
        if can(self.request.user, 'projects.view'):
            return f'Project created: {project.name}.', reverse('projects:project_detail', args=[project.pk])
        return f'Project created: {project.name}.'


class DealDelete(DeleteView):
    model, required_permission, list_url = Opportunity, 'crm.delete', 'crm:pipeline'


def pipeline_totals(rows):
    """Open value and weighted value of ``rows``, computed by the database."""
    open_rows = rows.filter(stage__is_won=False, stage__is_lost=False)
    return open_rows.aggregate(count=Count('pk'), weighted=Sum(F('amount') * F('probability') / 100), amount=Sum('amount'))
