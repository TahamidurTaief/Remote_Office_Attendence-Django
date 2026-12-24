from django.contrib import messages
from django.core.exceptions import ValidationError
from django.http import Http404
from django.shortcuts import redirect
from django.urls import reverse

from apps.tenants.query import for_tenant

from ..models import LeadSource
from ..services import exports, importing
from .base import CRMView, explain

LIST_URL = {'leads': 'crm:lead_list', 'accounts': 'crm:account_list', 'contacts': 'crm:contact_list', 'products': 'crm:product_list'}


class ImportBase(CRMView):
    def dispatch(self, request, *args, **kwargs):
        if kwargs['kind'] not in importing.FIELDS:
            raise Http404
        self.required_permission = importing.PERMISSION[kwargs['kind']]
        return super().dispatch(request, *args, **kwargs)


class ImportUpload(ImportBase):
    def get(self, request, kind):
        if 'template' in request.GET:
            return exports.response('csv', f'{kind}-template', [label for _, label, _, _ in importing.FIELDS[kind]], [])
        return self.page(kind)

    def page(self, kind, error='', status=200):
        return self.render('crm/import_upload.html', {'kind': kind, 'fields': importing.FIELDS[kind], 'error': error,
                                                      'list_url': reverse(LIST_URL[kind]), 'max_rows': importing.MAX_ROWS}, status=status)

    def post(self, request, kind):
        upload = request.FILES.get('file')
        try:
            if upload is None:
                raise ValidationError('Choose a file first.')
            header, rows = importing.read(upload)
        except ValidationError as error:
            return self.page(kind, explain(error), status=422)
        token = importing.store(self.tenant, {'kind': kind, 'user': request.user.pk, 'name': upload.name[:200], 'header': header, 'rows': rows})
        return redirect('crm:import_map', kind=kind, token=token)


class ImportMap(ImportBase):
    """Match columns, check without saving, then import. The same page serves all three."""

    def stored(self, kind, token):
        try:
            data = importing.load(self.tenant, token)
        except ValidationError as error:
            messages.error(self.request, explain(error))
            return None
        if data['kind'] != kind or data['user'] != self.request.user.pk:
            raise Http404
        return data

    def page(self, kind, token, data, mapping, *, result=None, chosen=None, error='', status=200):
        fields = [{'key': key, 'label': label, 'required': required, 'column': mapping.get(key)} for key, label, required, _ in importing.FIELDS[kind]]
        return self.render('crm/import_map.html', {
            'kind': kind, 'token': token, 'name': data['name'], 'total': len(data['rows']), 'fields': fields, 'result': result, 'error': error,
            'columns': [(index, text, next((row[index] for row in data['rows'][:20] if row[index]), '')[:40]) for index, text in enumerate(data['header'])],
            'units': self.units(), 'sources': for_tenant(LeadSource, self.tenant).filter(is_active=True), 'chosen': chosen or {},
            'list_url': reverse(LIST_URL[kind])}, status=status)

    def get(self, request, kind, token):
        data = self.stored(kind, token)
        if data is None:
            return redirect('crm:import', kind=kind)
        state = importing.progress(self.tenant, token)
        if state:  # started earlier and interrupted
            return self.render('crm/import_run.html', {'kind': kind, 'name': data['name'], 'state': state, 'total': len(data['rows']), 'waiting': True,
                                                       'percent': state['next'] * 100 // len(data['rows'])})
        return self.page(kind, token, data, importing.guess_mapping(kind, data['header']))

    def post(self, request, kind, token):
        data = self.stored(kind, token)
        if data is None:
            return redirect('crm:import', kind=kind)
        post = request.POST
        if post.get('action') == 'continue':
            return self.carry_on(kind, token, data)
        mapping = {key: int(post[f'map-{key}']) for key, *_ in importing.FIELDS[kind]
                   if post.get(f'map-{key}', '').isdigit() and int(post[f'map-{key}']) < len(data['header'])}
        chosen = {'unit': post.get('unit', ''), 'source': post.get('source', ''), 'policy': 'update' if post.get('policy') == 'update' else 'skip'}
        missing = [label for key, label, required, _ in importing.FIELDS[kind] if required and key not in mapping]
        if missing:
            return self.page(kind, token, data, mapping, chosen=chosen, error=f"Choose a column for: {', '.join(missing)}.", status=422)
        if post.get('action') == 'import':
            importing.start(self.tenant, token, mapping=mapping, **chosen)
            return self.carry_on(kind, token, data)
        result = self.importer(kind, chosen).check(data['rows'], mapping)
        if post.get('action') == 'errors':
            table = [[number, reason, *row] for number, reason, row in result['errors']]
            return exports.response('csv', f'{kind}-problems', ['Row', 'Problem', *data['header']], table)
        return self.page(kind, token, data, mapping, result=result, chosen=chosen)

    def importer(self, kind, chosen):
        return importing.Importer(
            kind, self.tenant, self.request.user, self.employee, policy=chosen['policy'],
            unit=next((unit for unit in self.units() if str(unit.pk) == chosen['unit']), None),
            source=for_tenant(LeadSource, self.tenant).filter(pk=chosen['source']).first() if chosen['source'].isdigit() else None)

    def carry_on(self, kind, token, data):
        """Save rows for a few seconds. The page that shows how far it is asks for the next ones by itself."""
        request, state = self.request, importing.progress(self.tenant, token)
        if state:
            state = importing.advance(self.tenant, token, data['rows'], self.importer(kind, state))
        if state is None:
            return redirect('crm:import_map', kind=kind, token=token)
        if state['next'] < len(data['rows']):
            return self.render('crm/import_run.html', {'kind': kind, 'name': data['name'], 'state': state, 'total': len(data['rows']),
                                                       'percent': state['next'] * 100 // len(data['rows'])})
        importing.forget(self.tenant, token)
        messages.success(request, f"{state['created']} added, {state['updated']} updated, {state['skipped']} skipped.")
        if state['errors']:
            fixed = importing.store(self.tenant, {'kind': kind, 'user': request.user.pk, 'name': f"Not imported from {data['name']}"[:200],
                                                  'header': ['Problem', *data['header']], 'rows': [[reason, *data['rows'][number - 2]] for number, reason in state['errors']]})
            messages.warning(request, f"{len(state['errors'])} row(s) had problems and were not imported. They are listed here.")
            return redirect('crm:import_problems', kind=kind, token=fixed)
        return redirect(LIST_URL[kind])


class ImportProblems(ImportMap):
    http_method_names = ['get']

    def get(self, request, kind, token):
        data = self.stored(kind, token)
        if data is None:
            return redirect(LIST_URL[kind])
        if 'download' in request.GET:
            return exports.response('csv', f'{kind}-problems', data['header'], data['rows'])
        return self.render('crm/import_problems.html', {'kind': kind, 'name': data['name'], 'header': data['header'],
                                                        'rows': data['rows'][:100], 'total': len(data['rows']), 'list_url': reverse(LIST_URL[kind])})
