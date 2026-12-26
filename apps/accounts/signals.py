import logging
from datetime import timedelta
from django.conf import settings
from django.contrib.auth.signals import user_logged_in
from django.db.models.signals import post_save, post_delete
from django.dispatch import receiver
from django.utils import timezone
from apps.accounts.rbac_models import RolePermission, UserRoleAssignment, UserPermissionOverride, Role
from apps.accounts.engine import PermissionEngine
from apps.accounts.viewer import people_changed

logger = logging.getLogger(__name__)


@receiver(user_logged_in)
def store_initial_session_expiry(sender, request, user, **kwargs):
    """Store an explicit expiry datetime in the session so ThrottledSessionExpiryMiddleware can compare it."""
    session = getattr(request, 'session', None)
    if session is not None and not session.get_expire_at_browser_close():
        full_age = getattr(settings, 'SESSION_COOKIE_AGE', 30 * 24 * 60 * 60)
        session.set_expiry(timezone.now() + timedelta(seconds=full_age))


@receiver([post_save, post_delete], sender=UserRoleAssignment)
def invalidate_user_role_assignment_cache(sender, instance, **kwargs):
    if instance and instance.user:
        PermissionEngine.invalidate_user_cache(instance.user)


@receiver([post_save, post_delete], sender=UserPermissionOverride)
def invalidate_user_permission_override_cache(sender, instance, **kwargs):
    if instance and instance.user:
        PermissionEngine.invalidate_user_cache(instance.user)


@receiver([post_save, post_delete], sender='employees.Employee')
@receiver([post_save, post_delete], sender='employees.EmployeeProfile')
def refresh_figures_after_staff_change(sender, **kwargs):
    people_changed()


def _invalidate_role_members(role_id):
    PermissionEngine.invalidate_user_ids(
        UserRoleAssignment.objects.filter(role_id=role_id).values_list('user_id', flat=True))


@receiver([post_save, post_delete], sender=RolePermission)
def invalidate_role_permission_cache(sender, instance, **kwargs):
    _invalidate_role_members(instance.role_id)


@receiver([post_save, post_delete], sender=Role)
def invalidate_role_cache(sender, instance, **kwargs):
    _invalidate_role_members(instance.pk)


@receiver([post_save, post_delete], sender=settings.AUTH_USER_MODEL)
def invalidate_new_or_deleted_user_cache(sender, instance, created=True, **kwargs):
    """SQLite reuses the id of a deleted user; the next account must not start with their cached rights."""
    if created:
        PermissionEngine.forget_account(instance.pk, instance.rbac_version)
