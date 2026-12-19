from django.db import migrations, models


def backfill_is_project_manager(apps, schema_editor):
    EmployeeProfile = apps.get_model('employees', 'EmployeeProfile')
    UserRoleAssignment = apps.get_model('accounts', 'UserRoleAssignment')

    pm_user_ids = list(
        UserRoleAssignment.objects.filter(role__code='project_manager')
        .values_list('user_id', flat=True)
    )
    EmployeeProfile.objects.filter(
        is_project_manager=False
    ).filter(
        models.Q(user_id__in=pm_user_ids) | models.Q(user__role='project_manager')
    ).update(is_project_manager=True)


class Migration(migrations.Migration):

    dependencies = [
        ('employees', '0032_alter_employee_payment_method_and_more'),
        ('accounts', '0018_usersecurityprofile_workspace_password_hash_and_more'),
    ]

    operations = [
        migrations.RunPython(backfill_is_project_manager, migrations.RunPython.noop),
    ]
