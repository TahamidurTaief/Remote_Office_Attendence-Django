"""Sidebar counters. One provider, one cache entry per user."""
from django.core.cache import cache

TIMEOUT = 60


def cache_key(user_id):
    return f'nav_badges:v1:{user_id}'


def invalidate(user_id):
    cache.delete(cache_key(user_id))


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


PROVIDERS = {
    'admin': {'pending_leave': _pending_leave, 'pending_expense': _pending_expense},
    'staff': {'pending_tasks': _pending_tasks},
}


def get_badges(user, shell):
    key = f'{cache_key(user.pk)}:{shell}'
    badges = cache.get(key)
    if badges is None:
        badges = {name: provider(user) for name, provider in PROVIDERS[shell].items()}
        cache.set(key, badges, TIMEOUT)
    return badges
