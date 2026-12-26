"""Sidebar counters. One provider, one cache entry per user."""
from django.core.cache import cache
from django.db import transaction

from .viewer import viewer_key

TIMEOUT = 60


def cache_key(user_id):
    return f'nav_badges:v2:{user_id}'


def invalidate(user_id):
    invalidate_many([user_id])


def invalidate_many(user_ids):
    """After the commit, or a page opened meanwhile would keep the old counters."""
    keys = [f'{cache_key(user_id)}:{shell}' for user_id in user_ids for shell in PROVIDERS]
    if keys:
        transaction.on_commit(lambda: cache.delete_many(keys))


def _allowed(user, codename):
    from apps.accounts.engine import PermissionEngine
    return user.is_superuser or PermissionEngine.evaluate(user, codename).allowed


def _pending_leave(user):
    from apps.attendance.scoping import get_scoped_employee_queryset
    from apps.leave.models import LeaveRequest
    if not _allowed(user, 'leave.view'):
        return 0
    queryset = LeaveRequest.objects.filter(status='pending')
    if not user.is_superuser:
        queryset = queryset.filter(employee__in=get_scoped_employee_queryset(user))
    return queryset.count()


def _pending_expense(user):
    from apps.expense.views import get_scoped_expense_queryset
    if not _allowed(user, 'expense.view'):
        return 0
    return get_scoped_expense_queryset(user, 'expense.view', 'view').filter(
        status__in=['pending_manager', 'pending_finance', 'pending_accounts']).count()


def _pending_tasks(user):
    from apps.projects.models import ProjectTask
    return ProjectTask.objects.filter(responsible_person__user=user).exclude(status='Completed').count()


def _tenant(user):
    """The request's tenant when there is a request, so that both counters do not look it up again."""
    from apps.tenants.context import _tenant_context, get_user_tenant
    return _tenant_context.get() or get_user_tenant(user)


def _crm_leads(user):
    from apps.crm.scoping import can
    from apps.crm.services.today import waiting_leads
    return waiting_leads(user, _tenant(user)).count() if can(user, 'crm.view') else 0


def _crm_followups(user):
    from apps.crm.scoping import can
    from apps.crm.services.today import my_followups
    return my_followups(user, _tenant(user)).count() if can(user, 'crm.view') else 0


def _announcements(user):
    from apps.announcements.services import unread
    return unread(user, _tenant(user)).count()


CRM = {'crm_leads': _crm_leads, 'crm_followups': _crm_followups}
PROVIDERS = {
    'admin': {'pending_leave': _pending_leave, 'pending_expense': _pending_expense, 'announcements': _announcements, **CRM},
    'staff': {'pending_tasks': _pending_tasks, 'announcements': _announcements, **CRM},
}


def get_badges(user, shell):
    key = f'{cache_key(user.pk)}:{shell}'
    viewer = viewer_key(user)
    counted_for, badges = cache.get(key) or (None, None)
    if counted_for != viewer:
        badges = {name: provider(user) for name, provider in PROVIDERS[shell].items()}
        cache.set(key, (viewer, badges), TIMEOUT)
    return badges
