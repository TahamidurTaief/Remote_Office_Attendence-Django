from apps.accounts.models import Action, DataScope, Module, Permission, UserPermissionOverride


def allow_attendance_approval(user, scope=DataScope.COMPANY):
    """What the HR role gives after bootstrap_rbac. The text in user.role alone allows nothing."""
    permission, _ = Permission.objects.get_or_create(codename='attendance.approve', defaults={
        'module': Module.objects.get_or_create(code='attendance', defaults={'name': 'Attendance'})[0],
        'action': Action.objects.get_or_create(code='approve', defaults={'name': 'Approve'})[0],
        'name': 'Attendance Approve'})
    UserPermissionOverride.objects.create(user=user, permission=permission, is_granted=True, data_scope=scope)
