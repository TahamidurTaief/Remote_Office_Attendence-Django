"""Settings > CRM: units with their stages, questions and members, lead sources, lost reasons, and website keys."""
import json

from django import forms
from django.contrib import messages
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Count, ProtectedError, Q
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.text import slugify

from apps.audit.services import AuditService
from apps.employees.models import Employee
from apps.tenants.query import for_tenant
from apps.tenants.settings_views import SettingsView

from ..defaults import ensure_defaults
from ..models import BusinessUnit, InboundKey, LeadSource, LostReason, PipelineStage, UnitMember
from ..services import inbound


class CRMSettingsView(SettingsView):
    view_permission, edit_permission = 'crm_crm_settings.view', 'crm_crm_settings.edit'

    def render(self, template, context, status=200):
        return render(self.request, template, {'can_edit': self.can_edit, **context}, status=status)


def posted_rows(request, name, limit=100):
    """Rows of a c-row-editor: a JSON list of flat objects."""
    try:
        rows = json.loads(request.POST.get(name, '[]'))
    except ValueError:
        rows = None
    if not isinstance(rows, list) or len(rows) > limit or not all(isinstance(row, dict) for row in rows):
        raise ValidationError('The list could not be read. Reload the page and try again.')
    return [{key: value if isinstance(value, (bool, list)) else str(value if value is not None else '').strip() for key, value in row.items()} for row in rows]


def whole(text, label, low, high, empty=None):
    if text == '' and empty is not False:
        return empty
    if not str(text).isdigit() or not low <= int(text) <= high:
        raise ValidationError(f'{label} must be a number from {low} to {high}.')
    return int(text)


def sync(model, existing, wanted, **fixed):
    """Make the stored rows equal to ``wanted`` (dicts with an optional ``id``). Rows in use stay and are reported."""
    known = {str(row.pk): row for row in existing}
    keep = {row.get('id') for row in wanted} & set(known)
    for key, row in known.items():
        if key not in keep:
            try:
                row.delete()
            except ProtectedError:
                raise ValidationError(f'"{row}" is in use and cannot be removed.')
    if model is not UnitMember:
        # Two rows may swap names; a temporary name keeps the unique rule satisfied in between.
        for data in wanted:
            row = known.get(data.get('id', ''))
            if row and row.name != data['name']:
                model.objects.filter(pk=row.pk).update(name=f'~{row.pk}')
    for data in wanted:
        row = known.get(data.pop('id', ''))
        values = {**fixed, **data}
        if row is None:
            model.objects.create(**values)
        elif any(getattr(row, name) != value for name, value in values.items()):
            for name, value in values.items():
                setattr(row, name, value)
            row.save()


class UnitForm(forms.ModelForm):
    checklist = forms.CharField(label='Site survey checklist', required=False, max_length=4000, widget=forms.Textarea(attrs={'rows': 6}),
                                help_text='One point per line.')

    class Meta:
        model = BusinessUnit
        fields = ['name', 'quote_prefix', 'website', 'phone', 'email', 'won_needs_quote', 'creates_project', 'is_active', 'quote_terms']
        widgets = {'quote_terms': forms.Textarea(attrs={'rows': 5})}
        help_texts = {'quote_prefix': 'Starts every quotation number, for example HV-2026-0001.'}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.initial['checklist'] = '\n'.join(self.instance.survey_checklist)

    def clean_quote_prefix(self):
        prefix = self.cleaned_data['quote_prefix'].strip().upper()
        if not prefix.isalnum() or not prefix.isascii():
            raise ValidationError('Use letters and digits only.')
        if prefix in ('AMC', 'TK'):
            raise ValidationError('This prefix is used for contracts or tickets.')
        if BusinessUnit.objects.filter(tenant=self.instance.tenant, quote_prefix=prefix).exclude(pk=self.instance.pk).exists():
            raise ValidationError('Another unit uses this prefix.')
        return prefix

    def save(self, commit=True):
        self.instance.survey_checklist = [line.strip()[:200] for line in self.cleaned_data['checklist'].splitlines() if line.strip()]
        return super().save(commit)


def clean_questions(rows):
    questions, keys = [], set()
    for row in rows:
        label = row.get('label', '')[:80]
        if not label:
            raise ValidationError('Every question needs a text.')
        kind = row.get('type') if row.get('type') in ('text', 'number', 'choice') else 'text'
        choices = [part.strip()[:80] for part in str(row.get('choices', '')).split(',') if part.strip()]
        if kind == 'choice' and len(choices) < 2:
            raise ValidationError(f'"{label}" needs at least two answers, separated by commas.')
        key = row.get('key') or slugify(label).replace('-', '_')[:40] or f'question_{len(questions) + 1}'
        while key in keys:
            key += '_2'
        keys.add(key)
        questions.append({'key': key, 'label': label, 'type': kind, **({'choices': choices} if kind == 'choice' else {})})
    return questions


def clean_stages(rows):
    allowed = dict(PipelineStage.REQUIRABLE)
    stages = []
    for order, row in enumerate(rows):
        name = row.get('name', '')[:60]
        if not name:
            raise ValidationError('Every stage needs a name.')
        outcome = row.get('outcome', '')
        stages.append({'id': row.get('id', ''), 'name': name, 'sort_order': order, 'is_won': outcome == 'won', 'is_lost': outcome == 'lost',
                       'probability': 100 if outcome == 'won' else 0 if outcome == 'lost' else whole(row.get('probability', ''), f'{name}: chance', 0, 100, 0),
                       'sla_days': whole(row.get('sla_days', ''), f'{name}: days', 1, 365),
                       'required_fields': [key for key in (row.get('required') or []) if key in allowed]})
    names = [stage['name'].lower() for stage in stages]
    if len(set(names)) != len(names):
        raise ValidationError('Two stages have the same name.')
    if sum(stage['is_won'] for stage in stages) != 1 or sum(stage['is_lost'] for stage in stages) != 1:
        raise ValidationError('A pipeline needs exactly one stage that means won and one that means lost.')
    if not any(not stage['is_won'] and not stage['is_lost'] for stage in stages):
        raise ValidationError('A pipeline needs at least one open stage.')
    return stages


class UnitList(CRMSettingsView):
    def get(self, request):
        ensure_defaults(self.tenant)
        units = for_tenant(BusinessUnit, self.tenant).annotate(
            stage_count=Count('stages', distinct=True), member_count=Count('members', filter=Q(members__receives_leads=True), distinct=True))
        return self.render('crm/settings/units.html', {'units': units})

    def post(self, request):
        name = request.POST.get('name', '').strip()[:80]
        code = slugify(name)[:20]
        if not code or for_tenant(BusinessUnit, self.tenant).filter(Q(code=code) | Q(name__iexact=name)).exists():
            messages.error(request, 'Choose a name that no other unit has.')
            return redirect('settings:crm_units')
        used = set(for_tenant(BusinessUnit, self.tenant).values_list('quote_prefix', flat=True)) | {'AMC', 'TK'}
        letters = code.replace('-', '').upper()
        prefix = next(text for text in [letters[:2], letters[:3], letters[:4], *(f'{letters[:2]}{number}' for number in range(1, 1000))] if text not in used)
        with transaction.atomic():
            unit = BusinessUnit.objects.create(tenant=self.tenant, code=code, name=name, quote_prefix=prefix, sort_order=99)
            for order, (stage, chance, won, lost) in enumerate((('New', 20, 0, 0), ('Quoted', 60, 0, 0), ('Won', 100, 1, 0), ('Lost', 0, 0, 1))):
                PipelineStage.objects.create(tenant=self.tenant, unit=unit, name=stage, probability=chance, sort_order=order, is_won=won, is_lost=lost)
        messages.success(request, f'{name} added with a simple pipeline. Adjust it here.')
        return redirect('settings:crm_unit', pk=unit.pk)


class UnitDetail(CRMSettingsView):
    def unit(self, pk):
        return get_object_or_404(for_tenant(BusinessUnit, self.tenant), pk=pk)

    def page(self, unit, form=None, posted=None, error='', status=200):
        posted = posted or {}
        people = Employee.objects.filter(is_trashed=False, user__is_active=True).exclude(status='archived').order_by('first_name', 'last_name')
        stages = [{'id': str(stage.pk), 'name': stage.name, 'probability': stage.probability, 'sla_days': stage.sla_days or '',
                   'required': stage.required_fields, 'outcome': 'won' if stage.is_won else 'lost' if stage.is_lost else ''} for stage in unit.stages.all()]
        return self.render('crm/settings/unit.html', {
            'unit': unit, 'form': form or UnitForm(instance=unit), 'error': error, 'requirable': PipelineStage.REQUIRABLE,
            'stages_json': json.dumps(posted.get('stages', stages)),
            'questions_json': json.dumps(posted.get('questions', [{**item, 'choices': ', '.join(item.get('choices', []))} for item in unit.lead_fields])),
            'members_json': json.dumps(posted.get('members', [{'id': str(item.pk), 'employee': str(item.employee_id), 'cities': item.cities, 'receives': item.receives_leads}
                                              for item in unit.members.select_related('employee')])),
            'people': [(str(item.pk), item.get_full_name()) for item in people]}, status=status)

    def get(self, request, pk):
        return self.page(self.unit(pk))

    def post(self, request, pk):
        unit = self.unit(pk)
        form, posted = UnitForm(request.POST, instance=unit), {}
        try:
            posted = {name: posted_rows(request, name) for name in ('stages', 'questions', 'members')}
            if not form.is_valid():
                return self.page(unit, form, posted, status=422)
            stages, questions = clean_stages(posted['stages']), clean_questions(posted['questions'])
            people = set(Employee.objects.filter(is_trashed=False).values_list('pk', flat=True))
            members = [{'id': row.get('id', ''), 'employee_id': int(row['employee']), 'cities': row.get('cities', '')[:300],
                        'receives_leads': bool(row.get('receives'))} for row in posted['members'] if str(row.get('employee', '')).isdigit()]
            if len({row['employee_id'] for row in members}) != len(members):
                raise ValidationError('A person is listed twice.')
            if {row['employee_id'] for row in members} - people:
                raise ValidationError('One of the people does not exist any more.')
            with transaction.atomic():
                form.instance.lead_fields = questions
                form.save()
                sync(PipelineStage, unit.stages.all(), stages, tenant=self.tenant, unit=unit)
                sync(UnitMember, unit.members.all(), members, tenant=self.tenant, unit=unit)
        except ValidationError as error:
            unit.refresh_from_db()
            return self.page(unit, form, posted, ' '.join(error.messages), status=422)
        messages.success(request, f'{unit.name} saved.')
        return redirect('settings:crm_unit', pk=unit.pk)


class Lists(CRMSettingsView):
    """Lead sources and lost reasons."""

    def page(self, posted=None, error='', status=200):
        posted = posted or {}
        rows = {name: [{'id': str(item.pk), 'name': item.name, 'active': item.is_active} for item in for_tenant(model, self.tenant)]
                for name, model in (('sources', LeadSource), ('reasons', LostReason))}
        rows.update(posted)
        lists = [('sources', 'Lead sources', json.dumps(rows['sources'])), ('reasons', 'Reasons for losing a deal', json.dumps(rows['reasons']))]
        return self.render('crm/settings/lists.html', {'lists': lists, 'error': error}, status=status)

    def get(self, request):
        ensure_defaults(self.tenant)
        return self.page()

    def post(self, request):
        posted = {}
        try:
            posted = {name: posted_rows(request, name) for name in ('sources', 'reasons')}
            with transaction.atomic():
                for name, model in (('sources', LeadSource), ('reasons', LostReason)):
                    names = [row.get('name', '')[:80] for row in posted[name]]
                    if not all(names):
                        raise ValidationError('Every line needs a name.')
                    if len({text.lower() for text in names}) != len(names):
                        raise ValidationError('A name is listed twice.')
                    existing = {str(row.pk): row for row in for_tenant(model, self.tenant)}
                    wanted = []
                    codes = {row.code for row in existing.values()} if model is LeadSource else set()
                    for row in posted[name]:
                        data = {'id': row.get('id', ''), 'name': row['name'][:80], 'is_active': bool(row.get('active'))}
                        if model is LeadSource and data['id'] not in existing:
                            code = base = slugify(data['name'])[:34] or 'source'
                            number = 2
                            while code in codes:
                                code, number = f'{base}-{number}', number + 1
                            codes.add(code)
                            data['code'] = code
                        wanted.append(data)
                    gone = set(existing) - {row['id'] for row in wanted}
                    for key in gone:
                        if existing[key].leads.exists() or existing[key].opportunities.exists():
                            raise ValidationError(f'"{existing[key]}" is used by leads or deals. Switch it off instead of removing it.')
                    sync(model, existing.values(), wanted, tenant=self.tenant)
        except ValidationError as error:
            return self.page(posted, ' '.join(error.messages), status=422)
        messages.success(request, 'Lists saved.')
        return redirect('settings:crm_lists')


class KeyForm(forms.Form):
    name = forms.CharField(max_length=80)
    unit = forms.ModelChoiceField(label='Business unit', queryset=BusinessUnit.objects.none())
    source = forms.ModelChoiceField(label='Lead source', queryset=LeadSource.objects.none())

    def __init__(self, *args, tenant, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['unit'].queryset = for_tenant(BusinessUnit, tenant).filter(is_active=True)
        self.fields['source'].queryset = for_tenant(LeadSource, tenant).filter(is_active=True)


class Integrations(CRMSettingsView):
    """Keys that let the company websites send leads. A secret is shown once, right after it was made."""
    sensitive = True

    def page(self, form=None, shown=None, status=200):
        response = self.render('crm/settings/integrations.html', {
            'form': form or KeyForm(tenant=self.tenant), 'shown': shown, 'keys': for_tenant(InboundKey, self.tenant).select_related('unit', 'source'),
            'endpoint': self.request.build_absolute_uri('/api/crm/inbound/leads/')}, status=status)
        response['Cache-Control'] = 'no-store'
        return response

    def get(self, request):
        ensure_defaults(self.tenant)
        return self.page()

    def log(self, action, key):
        AuditService.log_event(action=action, actor=self.request.user, module='settings', instance=key, object_label=f'Website key {key.name}', request=self.request)

    def post(self, request):
        action = request.POST.get('action', 'create')
        if action == 'create':
            form = KeyForm(request.POST, tenant=self.tenant)
            if not form.is_valid():
                return self.page(form, status=422)
            key, secret = inbound.create_key(self.tenant, **form.cleaned_data)
            self.log('created', key)
            return self.page(shown={'key': key, 'secret': secret})
        key = get_object_or_404(for_tenant(InboundKey, self.tenant), pk=request.POST.get('key') if request.POST.get('key', '').isdigit() else 0)
        if action == 'rotate':
            secret = inbound.rotate(key)
            self.log('rotated', key)
            return self.page(shown={'key': key, 'secret': secret, 'rotated': True})
        if action == 'toggle':
            key.is_active = not key.is_active
            key.save(update_fields=['is_active', 'updated_at'])
            self.log('enabled' if key.is_active else 'disabled', key)
            messages.success(request, f"{key.name} is {'on' if key.is_active else 'off'}.")
        elif action == 'test':
            lead, created = inbound.send_test(key)
            messages.success(request, f'Test lead {"created" if created else "added to the earlier test lead"}: {lead}. Find it under CRM > Leads.')
        return redirect('settings:integrations')
