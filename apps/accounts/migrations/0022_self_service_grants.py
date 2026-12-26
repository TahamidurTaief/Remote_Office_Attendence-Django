"""bootstrap_rbac applies the defaults of a role once, so roles that exist already get the corrected ones here."""
import secrets

from django.db import migrations

SELF_SERVICE_PERMISSIONS = ('leave.view', 'leave.add', 'expense.view', 'expense.add')
SELF_SERVICE_ROLES = ('staff', 'employee', 'manager', 'project_manager', 'hr', 'finance', 'sales_executive',
                      'sales_manager', 'service_engineer', 'crm_admin')
STAFF_ROLES = ('staff', 'employee')


def correct_grants(apps, schema_editor):
    Role = apps.get_model('accounts', 'Role')
    Permission = apps.get_model('accounts', 'Permission')
    RolePermission = apps.get_model('accounts', 'RolePermission')
    UserRoleAssignment = apps.get_model('accounts', 'UserRoleAssignment')
    User = apps.get_model('accounts', 'CustomUser')

    # Only the scope the old default used: another one was chosen by an administrator.
    RolePermission.objects.filter(
        role__code__in=STAFF_ROLES, permission__module__code__startswith='schedule',
        permission__action__code__in=('edit', 'update'), data_scope='branch',
    ).delete()

    self_service = list(Permission.objects.filter(codename__in=SELF_SERVICE_PERMISSIONS))
    schedule_view = list(Permission.objects.filter(module__code__startswith='schedule', action__code='view'))
    roles = list(Role.objects.filter(code__in=SELF_SERVICE_ROLES))
    for role in roles:
        for permission in self_service + (schedule_view if role.code in STAFF_ROLES else []):
            # A wider scope that is already there stays.
            RolePermission.objects.get_or_create(role=role, permission=permission, defaults={'data_scope': 'own'})

    # Historical models send no signals: make every worker forget the cached rights.
    members = UserRoleAssignment.objects.filter(role__in=roles).values('user_id')
    User.objects.filter(pk__in=members).update(rbac_version=secrets.randbits(62) + 1)


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0021_customuser_rbac_version'),
    ]

    operations = [
        migrations.RunPython(correct_grants, migrations.RunPython.noop),
    ]
