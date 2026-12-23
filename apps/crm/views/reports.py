from datetime import timedelta

from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.utils import timezone
from django.utils.dateparse import parse_date

from apps.audit.services import AuditService

from ..scoping import assignable_employees, can
from ..services import exports, reports
from .base import CRMView

AREA = 'crm_crm_reports'
PERIODS = (('month', 'This month'), ('last-month', 'Last month'), ('quarter', 'Last 90 days'), ('year', 'This year'), ('custom', 'Other dates'))


def period(params):
    """(key, first day, last day). Unusable input falls back to the last 90 days."""
    today = timezone.localdate()
    key = params.get('period', 'quarter')
    if key == 'month':
        return key, today.replace(day=1), today
    if key == 'last-month':
        last = today.replace(day=1) - timedelta(days=1)
        return key, last.replace(day=1), last
    if key == 'year':
        return key, today.replace(month=1, day=1), today.replace(month=12, day=31)
    if key == 'custom':
        try:
            first, last = parse_date(params.get('from', '')), parse_date(params.get('to', ''))
        except ValueError:
            first = last = None
        if first and last and first <= last and (last - first).days <= 1100:
            return key, first, last
    return 'quarter', today - timedelta(days=89), today


class Reports(CRMView):
    area, required_permission = AREA, f'{AREA}.view'

    def get(self, request, key='funnel'):
        user = request.user
        available = [(name, title) for name, title in reports.TITLES.items() if name not in reports.NEEDS or can(user, reports.NEEDS[name])]
        if key not in dict(available) or not can(user, 'crm.view'):
            raise Http404('Report not found')
        chosen, first, last = period(request.GET)
        people = assignable_employees(user, self.tenant, 'crm.view').filter(crm_memberships__isnull=False).distinct()[:200]
        unit = next((item for item in self.units() if str(item.pk) == request.GET.get('unit')), None)
        owner = next((item for item in people if str(item.pk) == request.GET.get('owner')), None)
        report = reports.build(key, reports.Scope(user, self.tenant, first, last, unit, owner))
        kind = request.GET.get('export')
        if kind in ('csv', 'xlsx', 'pdf'):
            if not self.may()['export'] and not can(user, 'crm.export'):
                raise PermissionDenied('Your role may not export.')
            AuditService.log_event(action='exported', actor=user, module='crm', object_type='Report', object_label=report.title, request=request)
            return exports.response(kind, f'crm-{key}', report.header, report.all_rows)
        top = max((row[report.bar] or 0 for row in report.rows), default=0) if report.bar else 0
        rows = [{'cells': list(zip(row, report.kinds)), 'share': round(float(row[report.bar] or 0) / float(top) * 100) if top else 0}
                for row in report.rows]
        query = request.GET.copy()
        query.pop('export', None)
        return self.render('crm/reports.html', {
            'report': report, 'rows': rows, 'total': list(zip(report.total, report.kinds)) if report.total else None,
            'available': available, 'key': key, 'periods': PERIODS, 'period': chosen, 'first': first, 'last': last, 'units': self.units(),
            'unit': unit, 'people': people, 'owner': owner, 'query': query.urlencode(),
            'columns': list(zip(report.header, report.kinds)), 'may_export': self.may()['export'] or can(user, 'crm.export')})
