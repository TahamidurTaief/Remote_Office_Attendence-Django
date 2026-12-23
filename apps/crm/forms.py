"""Forms. Every choice is limited to the tenant and to what the person may see, so a forged id is just invalid."""
from decimal import Decimal

from django import forms
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.forms import BaseFormSet, formset_factory
from django.template.loader import render_to_string
from django.urls import reverse_lazy
from django.utils import timezone
from django.utils.safestring import mark_safe

from apps.employees.models import Employee
from apps.tenants.app_settings import get_setting
from apps.tenants.query import for_tenant

from .models import (
    AMCContract, AMCVisit, Account, Contact, ContactPhone, Lead, LostReason, Opportunity,
    PipelineStage, Product, ProductCategory, ProductPrice, Quotation, ServiceTicket, SiteSurvey, Tag,
)
from .phones import display_phone, normalize_phone
from .scoping import RULES, assignable_employees, can, current_employee, visible
from .services import leads

LOCAL_DATETIME = '%Y-%m-%dT%H:%M'


class PickerInput(forms.TextInput):
    """Type-to-search instead of a list with thousands of options."""
    template_name = 'crm/widgets/picker.html'
    input_type = 'hidden'

    def __init__(self, kind):
        super().__init__()
        self.kind = kind
        self.label_for = lambda value: ''

    @property
    def is_hidden(self):
        return False

    def get_context(self, name, value, attrs):
        context = super().get_context(name, value, attrs)
        context['widget'].update(url=reverse_lazy('crm:pick', args=[self.kind]), text=self.label_for(value) if value else '', kind=self.kind)
        return context

    def render(self, name, value, attrs=None, renderer=None):
        return mark_safe(render_to_string(self.template_name, self.get_context(name, value, attrs)))


class PhoneField(forms.CharField):
    def __init__(self, **kwargs):
        super().__init__(max_length=30, widget=forms.TextInput(attrs={'inputmode': 'tel', 'placeholder': '01712-345678'}), **kwargs)

    def prepare_value(self, value):
        return display_phone(value)

    def clean(self, value):
        value = super().clean(value)
        if not value:
            return ''
        number = normalize_phone(value)
        if not number:
            raise ValidationError('Check the phone number. Numbers from abroad start with +.')
        return number


class CRMForm(forms.ModelForm):
    """``Meta.main`` is always visible; the remaining fields sit under "More details"."""

    def __init__(self, *args, tenant, user, **kwargs):
        self.tenant, self.user = tenant, user
        super().__init__(*args, **kwargs)
        for name, field in self.fields.items():
            if isinstance(field, forms.DateTimeField):
                field.widget = forms.DateTimeInput(attrs={'type': 'datetime-local'}, format=LOCAL_DATETIME)
                field.input_formats = [LOCAL_DATETIME]
            elif isinstance(field, forms.DateField):
                field.widget = forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d')
            elif isinstance(field.widget, forms.Textarea):
                field.widget.attrs['rows'] = 3
            elif isinstance(field, forms.DecimalField):
                field.widget.attrs.update(min=0, inputmode='decimal')
            if isinstance(field, forms.ModelChoiceField):
                self.limit(name, field)

    def limit(self, name, field):
        model = field.queryset.model
        if model is Employee:
            field.queryset = assignable_employees(self.user, self.tenant, getattr(self.Meta, 'permission', 'crm.edit'))
            current = getattr(self.instance, f'{name}_id', None)
            if current:
                field.queryset = field.queryset.model.objects.filter(Q(pk=current) | Q(pk__in=field.queryset.values('pk')))
            field.label_from_instance = lambda employee: employee.get_full_name()
        elif model in RULES:
            field.queryset = visible(model, self.user, self.tenant)
            picker = {Account: 'account', Contact: 'contact', Opportunity: 'deal', AMCContract: 'contract'}.get(model)
            if picker:
                field.widget = PickerInput(picker)
                field.widget.label_for = lambda value: str(field.queryset.filter(pk=value).first() or '') if str(value).isdigit() else ''
        elif hasattr(model, 'tenant_id') or any(item.name == 'tenant' for item in model._meta.fields):
            field.queryset = for_tenant(model, self.tenant)
            if any(item.name == 'is_active' for item in model._meta.fields):
                field.queryset = field.queryset.filter(Q(is_active=True) | Q(pk=getattr(self.instance, f'{name}_id', None)))

    def main_fields(self):
        return [self[name] for name in self.Meta.main if name in self.fields]

    def more_fields(self):
        return [self[name] for name in self.fields if name not in self.Meta.main and name not in getattr(self.Meta, 'aside', ())]

    @property
    def more_open(self):
        return any(field.errors for field in self.more_fields())

    def save(self, commit=True):
        self.instance.tenant = self.tenant
        if self.instance.pk is None and hasattr(self.instance, 'created_by_id') and self.instance.created_by_id is None:
            self.instance.created_by = self.user
        return super().save(commit)

    def _get_validation_exclusions(self):
        return super()._get_validation_exclusions() | {'tenant'}


class TagField(forms.CharField):
    """Comma separated; new names are created."""

    def __init__(self, **kwargs):
        super().__init__(required=False, max_length=300, help_text='Separate with commas.', **kwargs)

    def clean(self, value):
        names = list(dict.fromkeys(part.strip()[:40] for part in (super().clean(value) or '').split(',') if part.strip()))
        return names[:10]


def save_tags(record, names):
    record.tags.set([Tag.objects.get_or_create(tenant=record.tenant, name=name)[0] for name in names])


class TaggedForm(CRMForm):
    tag_names = TagField(label='Tags')

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.initial['tag_names'] = ', '.join(tag.name for tag in self.instance.tags.all())

    def save(self, commit=True):
        record = super().save(commit)
        save_tags(record, self.cleaned_data['tag_names'])
        return record


class LeadForm(TaggedForm):
    phone = PhoneField(required=False)

    class Meta:
        model = Lead
        fields = ['unit', 'name', 'phone', 'company', 'source', 'requirement', 'city', 'email', 'has_whatsapp', 'address', 'budget',
                  'priority', 'owner', 'branch', 'consent']
        main = ['unit', 'name', 'phone', 'company', 'source', 'requirement', 'city']
        widgets = {'requirement': forms.Textarea(attrs={'placeholder': 'What do they need?'})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['requirement'].label = 'What do they need?'
        self.fields['owner'].help_text = 'Leave empty to assign automatically.'
        self.questions = []
        for unit in self.fields['unit'].queryset:
            names = []
            for question in unit.lead_fields:
                name = f"q-{unit.pk}-{question['key']}"
                if question['type'] == 'choice':
                    field = forms.ChoiceField(choices=[('', '\u2014'), *[(item, item) for item in question.get('choices', [])]])
                else:
                    field = forms.CharField(max_length=300)
                    if question['type'] == 'number':
                        field.widget.attrs['inputmode'] = 'decimal'
                field.required, field.label = False, question['label']
                self.fields[name] = field
                if self.instance.pk and self.instance.unit_id == unit.pk:
                    self.initial[name] = self.instance.details.get(question['key'], '')
                names.append(name)
            self.questions.append((unit.pk, names))
        if self.instance.pk:
            self.fields['unit'].disabled = True
            del self.fields['owner']  # changing hands goes through "Assign", which informs the new owner

    def question_groups(self):
        return [(unit_id, [self[name] for name in names]) for unit_id, names in self.questions if names]

    def more_fields(self):
        return [field for field in super().more_fields() if not field.name.startswith('q-')]

    def clean(self):
        data = super().clean()
        if not data.get('phone') and not data.get('email') and 'phone' not in self.errors and 'email' not in self.errors:
            self.add_error('phone', 'A phone number or an email address is needed.')
        unit = data.get('unit')
        if unit:
            prefix = f'q-{unit.pk}-'
            raw = {name[len(prefix):]: value for name, value in data.items() if name.startswith(prefix)}
            try:
                data['details'] = leads.clean_details(unit, raw)
            except ValidationError as error:
                for key, messages in error.message_dict.items():
                    self.add_error(prefix + key, messages)
        return data

    def capture_data(self):
        names = [name for name in self.Meta.fields if name not in ('unit', 'owner')]
        return {**{name: self.cleaned_data[name] for name in names}, 'details': self.cleaned_data['details']}

    def save(self, commit=True):
        self.instance.details = self.cleaned_data['details']
        self.instance.score = leads.score(self.instance)
        return super().save(commit)


class AccountForm(TaggedForm):
    phone = PhoneField(required=False)

    class Meta:
        model = Account
        fields = ['name', 'account_type', 'phone', 'email', 'city', 'address', 'owner', 'sector', 'website', 'region', 'tin', 'bin',
                  'parent', 'credit_status', 'notes']
        main = ['name', 'account_type', 'phone', 'email', 'city', 'address', 'owner']

    def clean(self):
        data = super().clean()
        parent = data.get('parent')
        while parent and self.instance.pk:
            if parent.pk == self.instance.pk:
                self.add_error('parent', 'A company cannot be below itself.')
                break
            parent = parent.parent
        return data

    def possible_duplicates(self):
        """Live accounts with the same name, phone or email, whoever owns them. Names only."""
        same = Q(name__iexact=self.cleaned_data['name'])
        if self.cleaned_data.get('phone'):
            same |= Q(phone=self.cleaned_data['phone'])
        if self.cleaned_data.get('email'):
            same |= Q(email__iexact=self.cleaned_data['email'])
        return list(for_tenant(Account, self.tenant).filter(same, is_trashed=False).exclude(pk=self.instance.pk)
                    .select_related('owner')[:3])


class ContactForm(CRMForm):
    phone = PhoneField(label='Phone')
    second_phone = PhoneField(label='Second phone', required=False)
    whatsapp = forms.BooleanField(label='First number uses WhatsApp', required=False)

    class Meta:
        model = Contact
        fields = ['name', 'account', 'designation', 'email', 'preferred_channel', 'is_decision_maker', 'do_not_contact', 'notes']
        main = ['name', 'phone', 'whatsapp', 'account', 'designation', 'email']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['phone'].required = False
        if self.instance.pk:
            numbers = list(self.instance.phones.all())
            if numbers:
                self.initial.update(phone=numbers[0].number, whatsapp=numbers[0].is_whatsapp)
            if len(numbers) > 1:
                self.initial['second_phone'] = numbers[1].number

    def clean(self):
        data = super().clean()
        if not data.get('phone') and not data.get('email') and not self.errors:
            self.add_error('phone', 'A phone number or an email address is needed.')
        return data

    def save(self, commit=True):
        contact = super().save(commit)
        wanted = [number for number in (self.cleaned_data['phone'], self.cleaned_data['second_phone']) if number]
        # Only the two numbers on the form are managed here; any further numbers stay.
        shown = [row.pk for row in list(contact.phones.all())[:2]]
        contact.phones.filter(pk__in=shown).exclude(number__in=wanted).delete()
        for index, number in enumerate(dict.fromkeys(wanted)):
            ContactPhone.objects.update_or_create(contact=contact, number=number, defaults={
                'tenant': contact.tenant, 'is_primary': index == 0,
                **({'is_whatsapp': self.cleaned_data['whatsapp']} if index == 0 else {})})
        return contact


class OpportunityForm(TaggedForm):
    class Meta:
        model = Opportunity
        fields = ['name', 'unit', 'account', 'contact', 'amount', 'expected_close', 'next_step', 'owner', 'source', 'branch',
                  'requirement']
        main = ['name', 'unit', 'account', 'contact', 'amount', 'expected_close', 'next_step']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.fields['unit'].disabled = True

    def clean(self):
        data = super().clean()
        account, contact = data.get('account'), data.get('contact')
        if account and contact and contact.account_id and contact.account_id != account.pk:
            self.add_error('contact', f'{contact} works for {contact.account}.')
        return data

    def save(self, commit=True):
        if self.instance.pk is None:
            stage = self.cleaned_data['unit'].stages.filter(is_won=False, is_lost=False).first()
            self.instance.stage, self.instance.probability = stage, stage.probability
            self.instance.owner = self.instance.owner or current_employee(self.user)
        return super().save(commit)

    def clean_unit(self):
        unit = self.cleaned_data['unit']
        if not unit.stages.filter(is_won=False, is_lost=False).exists():
            raise ValidationError('This unit has no open stage. Add one in Settings > CRM.')
        return unit


class SpecsField(forms.CharField):
    """One "Name: value" per line."""
    widget = forms.Textarea

    def prepare_value(self, value):
        return '\n'.join(f'{key}: {text}' for key, text in value.items()) if isinstance(value, dict) else value

    def clean(self, value):
        specs = {}
        for line in (super().clean(value) or '').splitlines():
            if not line.strip():
                continue
            key, separator, text = line.partition(':')
            if not separator or not key.strip():
                raise ValidationError(f'Write "Name: value" on each line. This one is different: {line[:40]}')
            specs[key.strip()[:60]] = text.strip()[:200]
        return specs


class ProductForm(CRMForm):
    price = forms.DecimalField(max_digits=14, decimal_places=2, min_value=0, required=False,
                               help_text='Leave empty for "price on request".')
    price_from = forms.DateField(label='Price valid from', required=False)
    category_name = forms.CharField(label='Category', max_length=100, required=False)
    specs = SpecsField(label='Specifications', required=False, help_text='One per line, for example "Brightness: 700 nits".')

    class Meta:
        model = Product
        fields = ['name', 'sku', 'unit', 'unit_label', 'tax_percent', 'brand', 'warranty_months', 'description', 'specs', 'is_active']
        main = ['name', 'sku', 'unit', 'category_name', 'price', 'price_from', 'unit_label']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.initial.update(price=self.instance.price_on(), price_from=timezone.localdate(),
                                category_name=self.instance.category.name if self.instance.category else '')
        else:
            self.initial.setdefault('tax_percent', get_setting('crm.default_tax', self.tenant))

    def clean_sku(self):
        sku = self.cleaned_data['sku'].strip()
        clash = for_tenant(Product, self.tenant).filter(sku__iexact=sku).exclude(pk=self.instance.pk).first()
        if clash:
            raise ValidationError(f'{clash.name} already uses this model number' + (' and is in the trash.' if clash.is_trashed else '.'))
        return sku

    def save(self, commit=True):
        name = self.cleaned_data['category_name'].strip()
        self.instance.category = ProductCategory.objects.get_or_create(
            tenant=self.tenant, unit=self.cleaned_data['unit'], name=name)[0] if name else None
        product = super().save(commit)
        price = self.cleaned_data['price']
        if price is not None and price != self.initial.get('price'):
            ProductPrice.objects.update_or_create(
                product=product, valid_from=self.cleaned_data['price_from'] or timezone.localdate(),
                defaults={'tenant': self.tenant, 'price': price})
        return product


class QuotationForm(CRMForm):
    class Meta:
        model = Quotation
        permission = 'crm_crm_quotations.edit'
        fields = ['unit', 'account', 'contact', 'opportunity', 'subject', 'valid_until', 'discount_percent', 'owner', 'issue_date',
                  'terms', 'internal_note']
        main = ['unit', 'account', 'contact', 'opportunity', 'subject', 'valid_until', 'discount_percent']
        aside = []

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.fields['unit'].disabled = True
        self.fields['internal_note'].help_text = 'Never printed.'
        if not can(self.user, 'crm.view'):
            del self.fields['opportunity']

    def clean(self):
        data = super().clean()
        if data.get('valid_until') and data.get('issue_date') and data['valid_until'] < data['issue_date']:
            self.add_error('valid_until', 'This is before the quotation date.')
        account, deal, contact, unit = (data.get(name) for name in ('account', 'opportunity', 'contact', 'unit'))
        if deal and account and deal.account_id != account.pk:
            self.add_error('opportunity', f'This deal belongs to {deal.account}.')
        if deal and unit and deal.unit_id != unit.pk:
            self.add_error('opportunity', f'This deal belongs to {deal.unit}.')
        if contact and account and contact.account_id not in (None, account.pk):
            self.add_error('contact', f'{contact} works for {contact.account}.')
        return data


class LineForm(forms.Form):
    product = forms.IntegerField(required=False, widget=forms.HiddenInput)
    description = forms.CharField(max_length=300)
    details = forms.CharField(max_length=2000, required=False)
    quantity = forms.DecimalField(max_digits=10, decimal_places=2, min_value=Decimal('0.01'))
    unit_label = forms.CharField(max_length=20, required=False)
    unit_price = forms.DecimalField(max_digits=14, decimal_places=2, min_value=0)
    discount_percent = forms.DecimalField(max_digits=5, decimal_places=2, min_value=0, max_value=100, required=False)
    tax_percent = forms.DecimalField(max_digits=5, decimal_places=2, min_value=0, max_value=100, required=False)


class BaseLineFormSet(BaseFormSet):
    def __init__(self, *args, user, tenant, **kwargs):
        self.user, self.tenant = user, tenant
        super().__init__(*args, **kwargs)

    def clean(self):
        if any(self.errors):
            return
        used = [form for form in self.forms if form.cleaned_data]
        if not used:
            raise ValidationError('Add at least one line.')
        wanted = {form.cleaned_data['product'] for form in used if form.cleaned_data.get('product')}
        known = set(for_tenant(Product, self.tenant).filter(pk__in=wanted).values_list('pk', flat=True))
        if wanted - known:
            raise ValidationError('A product on this quotation does not exist any more.')

    def lines(self):
        return [{
            'product_id': row.get('product') or None, 'description': row['description'], 'details': row.get('details') or '',
            'quantity': row['quantity'], 'unit_label': row.get('unit_label') or 'pcs', 'unit_price': row['unit_price'],
            'discount_percent': row.get('discount_percent') or Decimal('0'), 'tax_percent': row.get('tax_percent') or Decimal('0'),
        } for row in (form.cleaned_data for form in self.forms) if row]


LineFormSet = formset_factory(LineForm, formset=BaseLineFormSet, extra=0, min_num=1, max_num=200, validate_max=True, absolute_max=200)


class SurveyForm(CRMForm):
    class Meta:
        model = SiteSurvey
        permission = 'crm_crm_service.edit'
        fields = ['opportunity', 'scheduled_at', 'engineer', 'address']
        main = fields

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['engineer'].queryset = field_engineers(self.tenant)


class ContractForm(CRMForm):
    class Meta:
        model = AMCContract
        permission = 'crm_crm_service.edit'
        fields = ['title', 'account', 'unit', 'start_date', 'end_date', 'value', 'visits_per_year', 'engineer', 'contact', 'owner',
                  'sla_hours', 'opportunity', 'equipment']
        main = ['title', 'account', 'unit', 'start_date', 'end_date', 'value', 'visits_per_year']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['engineer'].queryset = field_engineers(self.tenant)

    def clean(self):
        data = super().clean()
        if data.get('start_date') and data.get('end_date') and data['end_date'] <= data['start_date']:
            self.add_error('end_date', 'The contract has to end after it starts.')
        return data


class VisitForm(CRMForm):
    class Meta:
        model = AMCVisit
        permission = 'crm_crm_service.edit'
        fields = ['due_date', 'engineer']
        main = fields

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['engineer'].queryset = field_engineers(self.tenant)


class TicketForm(CRMForm):
    class Meta:
        model = ServiceTicket
        permission = 'crm_crm_service.edit'
        fields = ['title', 'account', 'contract', 'priority', 'description', 'engineer', 'contact']
        main = ['title', 'account', 'contract', 'priority', 'description', 'engineer']

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['engineer'].queryset = field_engineers(self.tenant)

    def clean(self):
        data = super().clean()
        contract = data.get('contract')
        if contract and data.get('account') and contract.account_id != data['account'].pk:
            self.add_error('contract', f'This contract belongs to {contract.account}.')
        return data


def field_engineers(tenant):
    """People who can be sent out: everybody whose role allows working on service jobs."""
    from apps.accounts.models import RolePermission
    roles = RolePermission.objects.filter(permission__codename='crm_crm_service.edit').values('role_id')
    return Employee.objects.filter(is_trashed=False, user__is_active=True, user__role_assignments__role_id__in=roles) \
        .exclude(status='archived').distinct().order_by('first_name', 'last_name')


# --- Small forms inside dialogs ------------------------------------------------------------------

class ActionForm(forms.Form):
    def __init__(self, *args, tenant, user, record=None, **kwargs):
        self.tenant, self.user, self.record = tenant, user, record
        super().__init__(*args, **kwargs)
        self.setup()

    def setup(self):
        pass


def _when(**extra):
    return forms.DateTimeField(input_formats=[LOCAL_DATETIME], widget=forms.DateTimeInput(
        attrs={'type': 'datetime-local'}, format=LOCAL_DATETIME), **extra)


class ActivityForm(ActionForm):
    kind = forms.ChoiceField(label='What', choices=[('note', 'Note'), ('meeting', 'Meeting'), ('whatsapp', 'WhatsApp'),
                                                   ('email', 'Email'), ('visit', 'Site visit')])
    body = forms.CharField(label='What happened?', max_length=4000, widget=forms.Textarea(attrs={'rows': 3}))


class FollowUpForm(ActionForm):
    title = forms.CharField(label='What to do', max_length=200, initial='Call')
    due_at = _when(label='When')
    assignee = forms.ModelChoiceField(label='Who', queryset=Employee.objects.none(), required=False)

    def setup(self):
        self.fields['assignee'].queryset = assignable_employees(self.user, self.tenant)
        self.fields['assignee'].label_from_instance = lambda employee: employee.get_full_name()


class AssignForm(ActionForm):
    owner = forms.ModelChoiceField(label='Hand to', queryset=Employee.objects.none())

    def setup(self):
        self.fields['owner'].queryset = assignable_employees(self.user, self.tenant)
        self.fields['owner'].label_from_instance = lambda employee: employee.get_full_name()


class LostForm(ActionForm):
    reason = forms.ModelChoiceField(label='Why?', queryset=LostReason.objects.none())
    note = forms.CharField(label='Note', max_length=300, required=False)

    def setup(self):
        self.fields['reason'].queryset = for_tenant(LostReason, self.tenant).filter(is_active=True)


class ConvertForm(ActionForm):
    account = forms.ChoiceField(label='Customer', widget=forms.RadioSelect)
    contact = forms.ChoiceField(label='Contact', widget=forms.RadioSelect)
    deal_name = forms.CharField(label='Deal name', max_length=200)
    amount = forms.DecimalField(label='Expected amount', max_digits=14, decimal_places=2, min_value=0, required=False)
    stage = forms.ModelChoiceField(label='Stage', queryset=PipelineStage.objects.none())

    def setup(self):
        lead = self.record
        self.accounts, self.contacts = leads.matches(lead)
        self.fields['account'].choices = [
            *[(str(item.pk), f'{item.name}, {item.city}' if item.city else item.name) for item in self.accounts],
            ('new', f'New customer: {lead.company or lead.name}')]
        self.fields['contact'].choices = [
            *[(str(item.pk), f'{item.name}, {item.account}' if item.account else item.name) for item in self.contacts],
            ('new', f'New contact: {lead.name}')]
        self.fields['stage'].queryset = lead.unit.stages.filter(is_won=False, is_lost=False)
        self.initial.update(account=self.fields['account'].choices[0][0], contact=self.fields['contact'].choices[0][0],
                            deal_name=f'{lead.company or lead.name} - {lead.unit.name}', amount=lead.budget,
                            stage=self.fields['stage'].queryset.first())

    def chosen(self, name):
        return {str(item.pk): item for item in (self.accounts if name == 'account' else self.contacts)}.get(self.cleaned_data[name])


class ProjectForm(ActionForm):
    project_type = forms.ModelChoiceField(label='Project type', queryset=None)
    start_date = forms.DateField(label='Starts on', initial=timezone.localdate, widget=forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'))
    location = forms.CharField(max_length=255, required=False)

    def setup(self):
        from apps.projects.models import ProjectType
        self.fields['project_type'].queryset = ProjectType.objects.all()
        self.fields['location'].initial = self.record.account.address or self.record.account.city if self.record else ''


class SendForm(ActionForm):
    to = forms.EmailField(label='To')
    message = forms.CharField(max_length=5000, widget=forms.Textarea(attrs={'rows': 9}))


class NoteForm(ActionForm):
    note = forms.CharField(label='Note', max_length=300, required=False, widget=forms.Textarea(attrs={'rows': 2}))
