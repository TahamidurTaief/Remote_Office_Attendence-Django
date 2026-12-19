from django.core.cache import cache
from django.db import connection

BADGE_CACHE_TIMEOUT = 300


def _schema_key():
    return getattr(connection, 'schema_name', 'default')


def expired_data_cache_key(user_id):
    return f'ctx_expired_data_count:{_schema_key()}:{user_id}'


def unread_notif_cache_key(user_id):
    return f'ctx_unread_notifs:{_schema_key()}:{user_id}'


def pending_leave_cache_key():
    return f'ctx_pending_leave_count:{_schema_key()}'


def invalidate_unread_notif_cache(user_id):
    cache.delete(unread_notif_cache_key(user_id))


def invalidate_pending_leave_cache():
    cache.delete(pending_leave_cache_key())


def notifications(request):
    expired_count = 0
    unread_count = 0
    pending_leave_count = 0
    can_access_my_projects = False

    if request.user.is_authenticated:
        from apps.accounts.permissions import user_can_access_my_projects
        can_access_my_projects = user_can_access_my_projects(request.user)

        from apps.accounts.engine import PermissionEngine
        if request.user.is_superuser or PermissionEngine.evaluate(request.user, 'dashboard.view').allowed:
            try:
                if hasattr(request, '_expired_data_count'):
                    expired_count = request._expired_data_count
                else:
                    from apps.attendance.models import Attendance
                    expired_count = cache.get_or_set(
                        expired_data_cache_key(request.user.id),
                        lambda: Attendance.objects.filter(is_expired=True).count(),
                        timeout=BADGE_CACHE_TIMEOUT,
                    )
                    request._expired_data_count = expired_count
            except Exception:
                expired_count = 0

            try:
                if hasattr(request, '_unread_notification_count'):
                    unread_count = request._unread_notification_count
                else:
                    from apps.notifications.models import Notification
                    unread_count = cache.get_or_set(
                        unread_notif_cache_key(request.user.id),
                        lambda: Notification.objects.filter(
                            recipient=request.user, is_read=False
                        ).count(),
                        timeout=BADGE_CACHE_TIMEOUT,
                    )
                    request._unread_notification_count = unread_count
            except Exception:
                unread_count = 0

            try:
                if hasattr(request, '_pending_leave_count'):
                    pending_leave_count = request._pending_leave_count
                else:
                    from apps.leave.models import LeaveRequest
                    pending_leave_count = cache.get_or_set(
                        pending_leave_cache_key(),
                        lambda: LeaveRequest.objects.filter(status='pending').count(),
                        timeout=BADGE_CACHE_TIMEOUT,
                    )
                    request._pending_leave_count = pending_leave_count
            except Exception:
                pending_leave_count = 0

    return {
        'unread_notifications': unread_count,
        'expired_data_count': expired_count,
        'pending_leave_count': pending_leave_count,
        'can_access_my_projects': can_access_my_projects,
    }
