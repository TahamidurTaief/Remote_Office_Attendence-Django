"""Shared behaviour of CRM pages: tenant, permission, record lookup, lists and form pages."""
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from typing import Callable

from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db.models import Q
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views import View

from apps.accounts.mixins import RBACPermissionRequiredMixin
from apps.audit.services import AuditService
from apps.tenants.query import for_tenant
from apps.tenants.services import CompanyConfigurationService
from fieldtrack.hx import changed, refused

from ..defaults import ensure_defaults
from ..models import BusinessUnit, SavedView
from ..scoping import assignable_employees, can, current_employee, get_visible, visible
from ..services import exports
from ..services.records import restore, trash, undo

ACTIONS = ('view', 'add', 'edit', 'delete', 'export', 'approve')


class CRMView(RBACPermissionRequiredMixin, View):
    """``area`` is the permission prefix; pages without their own permission use the CRM module itself."""
    area = 'crm'
    required_permission = 'crm.view'

    def dispatch(self, request, *args, **kwargs):
        if request.user.is_authenticated:
            self.tenant = CompanyConfigurationService.get_canonical_tenant(request)
            if self.tenant is None:
                raise PermissionDenied('No active company for this account.')
            if not BusinessUnit.objects.filter(tenant=self.tenant).exists():
                ensure_defaults(self.tenant)
        return super().dispatch(request, *args, **kwargs)

    def may(self, area=None):
        return {action: can(self.request.user, f'{area or self.area}.{action}') for action in ACTIONS}

    def visible(self, model, codename=None):
        return visible(model, self.request.user, self.tenant, codename)

    def record(self, model, pk, codename=None, queryset=None):
        return get_visible(model, self.request.user, self.tenant, pk, codename, queryset)

    def units(self):
        if not hasattr(self, '_units'):
            self._units = list(for_tenant(BusinessUnit, self.tenant).filter(is_active=True))
        return self._units

    @property
    def employee(self):
        return current_employee(self.request.user)

    def render(self, template, context=None, status=200):
        return render(self.request, template, {'may': self.may(), 'now': timezone.now(), 'today': timezone.localdate(), **(context or {})}, status=status)

    def back(self, fallback):
        """Where the person came from, if that is a page of ours."""
        target = self.request.POST.get('next') or ''
        if target.startswith('/') and url_has_allowed_host_and_scheme(target, allowed_hosts={self.request.get_host()},
                                                                      require_https=self.request.is_secure()):
            return redirect(target)
        return redirect(fallback)


def explain(error):
    """ValidationError -> one readable sentence."""
    return ' '.join(error.messages) if isinstance(error, ValidationError) else str(error)


class ActionView(CRMView):
    """POST that changes one record, says what happened and returns to the page."""
    http_method_names = ['post']
    model = None
    form_class = None
    lookup_permission = None  # data scope to use for the lookup; default: the permission of the action

    def post(self, request, pk, **kwargs):
        record = self.record(self.model, pk, self.lookup_permission or self.required_permission)
        form = None
        if self.form_class:
            form = self.form_class(request.POST, tenant=self.tenant, user=request.user, record=record)
            if not form.is_valid():
                problems = ' '.join(f'{form.fields[name].label or name}: {text}' if name in form.fields else text
                                    for name, texts in form.errors.items() for text in texts)
                messages.error(request, problems)
                return self.back(record)
        try:
            result = self.perform(record, form.cleaned_data if form else {}, **kwargs)
        except (ValidationError, PermissionDenied) as error:
            messages.error(request, explain(error) or 'You may not do that.')
            return self.back(record)
        if isinstance(result, HttpResponse):
            return result
        if isinstance(result, tuple):
            messages.success(request, result[0])
            return redirect(result[1])
        if result:
            messages.success(request, result)
        return self.back(record)

    def perform(self, record, data, **kwargs):
        raise NotImplementedError


class DeleteView(ActionView):
    list_url = ''

    def perform(self, record, data):
        entry = trash(record, actor=self.request.user, reason=self.request.POST.get('reason', '')[:200], request=self.request)
        self.request.session['crm_undo'] = {'entry': entry.pk, 'label': str(record)[:120]}
        return f'{record} is in the trash.', reverse(self.list_url)


class UndoDelete(CRMView):
    http_method_names = ['post']

    def post(self, request, pk):
        try:
            entry = undo(request.user, self.tenant, pk)
            restore(entry, actor=request.user, request=request)
        except (ValidationError, PermissionDenied) as error:
            messages.error(request, explain(error))
            return redirect('crm:overview')
        messages.success(request, f'{entry.object_label} is back.')
        return redirect(entry.content_object.get_absolute_url())


# --- Lists ---------------------------------------------------------------------------------------

@dataclass(frozen=True)
class Column:
    key: str
    label: str
    value: Callable
    kind: str = 'text'  # text, title, money, date, datetime, phone, email, badge, score, person, number
    sort: str = ''
    hidden: bool = False  # off until chosen in the column menu
    tone: Callable = None
    edit: str = ''  # name of a field that can be changed in the row; the list view needs a RowEdit for it


@dataclass(frozen=True)
class Filter:
    name: str
    label: str
    choices: Callable  # view -> [(value, label)]
    apply: Callable  # (queryset, value, view) -> queryset


@dataclass
class Tab:
    key: str
    label: str
    apply: Callable
    count: int = field(default=None)


def day_range(first, last):
    start = timezone.make_aware(datetime.combine(first, time.min))
    return start, timezone.make_aware(datetime.combine(last + timedelta(days=1), time.min))


class ListView(CRMView):
    model = None
    page = ''  # name of the URL and of saved views
    title = subtitle = icon = ''
    add_url = add_label = ''
    columns = ()
    filters = ()
    tabs = ()
    default_order = '-created_at'
    search_hint = 'Search'
    empty_text = ''
    bulk = False
    row_id = ''  # start of the id of a row that can be swapped by itself
    import_kind = ''
    export_limit, csv_limit = 20000, 100000
    per_page = 25
    template = 'crm/list.html'

    def queryset(self):
        return self.visible(self.model)

    def search(self, rows, text):
        return rows

    def filtered(self, rows=None):
        """(queryset, values of the filters in use)"""
        rows = self.queryset() if rows is None else rows
        params, used = self.request.GET, {}
        text = params.get('q', '').strip()[:100]
        if text:
            rows, used['q'] = self.search(rows, text), text
        for item in self.filters:
            value = params.get(item.name, '')
            if value and value in {str(key) for key, _ in item.choices(self)}:
                rows, used[item.name] = item.apply(rows, value, self), value
        return rows, used

    def ordered(self, rows):
        sort = self.request.GET.get('sort', '')
        allowed = {column.sort for column in self.columns if column.sort}
        if sort.lstrip('-') in allowed and not sort.startswith('--'):
            return rows.order_by(sort, '-pk')
        return rows.order_by(self.default_order, '-pk')

    def get(self, request):
        rows, used = self.filtered()
        active = next((tab for tab in self.tabs if tab.key == request.GET.get('tab')), self.tabs[0] if self.tabs else None)
        if active:
            rows = active.apply(rows, self)
        rows = self.ordered(rows)
        if request.GET.get('export') in ('csv', 'xlsx'):
            return self.export(rows, request.GET['export'])
        size = request.GET.get('size', '')
        size = int(size) if size in ('25', '50', '100') else self.per_page
        page = Paginator(rows, size).get_page(request.GET.get('page'))
        records = list(page.object_list)
        context = {
            'view': self, 'page_obj': page, 'rows': [self.row(record) for record in records], 'used': used, 'active_tab': active,
            'filter_list': [{'item': item, 'choices': item.choices(self), 'value': used.get(item.name, '')} for item in self.filters],
            'sort': request.GET.get('sort', ''), 'size': size, 'shown': self.shown_columns(),
            'saved_views': SavedView.objects.filter(Q(user=request.user) | Q(is_shared=True), tenant=self.tenant, page=self.page),
            **self.extra(records),
        }
        if request.headers.get('HX-Request') and request.headers.get('HX-Target') == 'crm-list':
            return self.render('crm/_list_body.html', context)
        return self.render(self.template, context)

    def extra(self, records):
        return {}

    def shown_columns(self):
        """The columns this browser chose (crm.js writes the cookie), else the default ones."""
        chosen = self.request.COOKIES.get(f'crm_columns_{self.page}', '').split('.')
        if chosen == ['']:
            return [column for column in self.columns if not column.hidden]
        return [column for column in self.columns if column.kind == 'title' or column.key in chosen]

    def row(self, record):
        return {'record': record, 'url': self.row_url(record), 'cells': [self.cell(column, record) for column in self.shown_columns()]}

    @staticmethod
    def cell(column, record):
        value = column.value(record)
        css = 'wide' if column.kind == 'title' else 'num' if column.kind in ('money', 'number', 'price') else 'when' if column.kind in ('datetime', 'due') else ''
        if value == '' or value is None and column.kind != 'price':
            css += ' blank'
        return {'column': column, 'value': value, 'css': css.strip(), 'tone': column.tone(record) if column.tone else 'neutral'}

    def row_url(self, record):
        return record.get_absolute_url()

    def export(self, rows, kind):
        if not self.may()['export']:
            raise PermissionDenied('Your role may not export.')
        total = rows.count()
        limit = self.csv_limit if kind == 'csv' else self.export_limit
        if total > limit:
            other = f', or choose CSV, which holds {self.csv_limit:,}' if total <= self.csv_limit else ''
            messages.error(self.request, f'Exports stop at {limit:,} rows; this list has {total:,}. Filter it first{other}.')
            return redirect(self.request.path)
        table = ([column.value(record) for column in self.columns] for record in rows.iterator(chunk_size=1000))
        AuditService.log_event(action='exported', actor=self.request.user, module='crm', object_type=self.model.__name__,
                               object_label=f'{total} rows', request=self.request)
        name, header = self.page.replace('_list', 's'), [column.label for column in self.columns]
        return exports.stream_csv(name, header, table) if kind == 'csv' else exports.response(kind, name, header, table)


class RowEdit:
    """Mixin: change one field of one record in place. ``set_<field>(record, value)`` returns what to say.

    Refusals answer 422 and the browser puts the old value back. A row the person may no longer see disappears.
    """
    http_method_names, required_permission = ['post'], 'crm.edit'
    fields = ()

    def post(self, request, pk):
        record = self.record(self.model, pk, self.required_permission)
        name = next((name for name in self.fields if name in request.POST), None)
        if name is None:
            return refused('Nothing was changed.')
        try:
            said = getattr(self, f'set_{name}')(record, request.POST[name])
        except (ValidationError, PermissionDenied) as error:
            return refused(explain(error))
        record = self.fresh(pk)
        if request.headers.get('HX-Target', '').startswith(self.row_id):
            return changed(request, self.draw(record) if record else HttpResponse(), toast=said)
        return changed(request, toast=said, refresh=True) if record else changed(request, toast=said, redirect_to=reverse(self.gone_url))

    def person_from(self, value):
        person = assignable_employees(self.request.user, self.tenant).filter(pk=value).first() if value.isdigit() else None
        if person is None:
            raise ValidationError('Choose somebody you may hand work to.')
        return person


# --- Form pages ----------------------------------------------------------------------------------

class FormPage(CRMView):
    """Create (no pk) or edit one record."""
    model = None
    form_class = None
    noun = ''
    icon = ''
    list_url = ''
    template = 'crm/form.html'

    def dispatch(self, request, *args, **kwargs):
        self.required_permission = f"{self.area}.{'edit' if kwargs.get('pk') else 'add'}"
        return super().dispatch(request, *args, **kwargs)

    def instance(self, pk):
        return self.record(self.model, pk, self.required_permission) if pk else None

    def initial(self):
        """Defaults from links such as ?account=12."""
        return {name: value for name, value in self.request.GET.items() if name in self.form_class.Meta.fields}

    def build(self, record, data=None):
        return self.form_class(data, tenant=self.tenant, user=self.request.user, instance=record,
                               initial=None if record else self.initial())

    def guard(self, record):
        """Raise ValidationError when the record cannot be edited now."""

    def page(self, form, record, status=200, **extra):
        context = {'form': form, 'record': record, 'noun': self.noun, 'icon': self.icon,
                   'title': f'Edit {self.noun}' if record else f'New {self.noun}',
                   'cancel_url': record.get_absolute_url() if record else reverse(self.list_url)}
        return self.render(self.template, {**context, **extra}, status=status)

    def get(self, request, pk=None):
        record = self.instance(pk)
        try:
            self.guard(record)
        except ValidationError as error:
            messages.error(request, explain(error))
            return redirect(record)
        return self.page(self.build(record), record)

    def post(self, request, pk=None):
        record = self.instance(pk)
        form = self.build(record, request.POST)
        try:
            self.guard(record)
            if form.is_valid():
                saved = self.save(form, record)
                if isinstance(saved, HttpResponse):
                    return saved
                messages.success(request, f'{self.noun.capitalize()} saved.')
                return redirect(saved)
        except ValidationError as error:
            form.add_error(None, error)
        return self.page(form, record, status=422)

    def save(self, form, record):
        return form.save()


def not_found(message='Not found'):
    raise Http404(message)
