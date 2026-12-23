"""In-app and push messages about CRM work. Each one opens the record it is about."""
from django.db import transaction
from django.db.models import Q

from apps.accounts.models import UserPreference
from apps.notifications.models import Notification
from apps.tenants.context import get_default_tenant


def notify(group, employees, title, message='', url='', skip_user=None):
    """Tell ``employees`` (or users) once. ``group`` is a CRM notification type people can mute."""
    users = {}
    for person in employees:
        user = getattr(person, 'user', person) if person is not None else None
        if user is not None and user.pk and user.is_active and user != skip_user:
            users[user.pk] = user
    for user_id in UserPreference.muted_user_ids(group, users):
        users.pop(user_id, None)
    for user in users.values():
        # On commit: a push message goes over the network and must not announce work that is rolled back.
        transaction.on_commit(lambda user=user: Notification.objects.create(
            recipient=user, title=title[:200], message=message, notif_type=group, link=url[:255]))
    return len(users)


def managers_of(employee, tenant):
    """The reporting manager, or everybody of the company who may approve CRM work when there is none."""
    if employee and employee.reporting_manager and employee.reporting_manager.user:
        return [employee.reporting_manager]
    from django.contrib.auth import get_user_model
    from apps.accounts.models import RolePermission
    roles = RolePermission.objects.filter(permission__codename='crm.approve').values('role_id')
    users = get_user_model().objects.filter(is_active=True, role_assignments__role_id__in=roles).distinct()
    default = get_default_tenant()
    ours = Q(tenant_memberships__tenant=tenant, tenant_memberships__is_active=True)
    if default and tenant.pk == default.pk:  # accounts without a membership belong to the default company
        ours |= Q(tenant_memberships=None)
    return list(users.filter(ours)[:10])
