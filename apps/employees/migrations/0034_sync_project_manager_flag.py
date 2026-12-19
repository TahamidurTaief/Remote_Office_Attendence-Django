from django.db import migrations, models


def sync_project_manager_flag(apps, schema_editor):
    EmployeeProfile = apps.get_model('employees', 'EmployeeProfile')
    UserRoleAssignment = apps.get_model('accounts', 'UserRoleAssignment')

    pm_user_ids = list(
        UserRoleAssignment.objects.filter(role__code='project_manager')
        .values_list('user_id', flat=True)
    )
    pm_profile_ids = list(
        EmployeeProfile.objects.filter(is_project_manager=False)
        .filter(
            models.Q(user_id__in=pm_user_ids)
            | models.Q(user__role='project_manager')
            | models.Q(managed_projects__isnull=False)
        )
        .values_list('pk', flat=True)
        .distinct()
    )
    if pm_profile_ids:
        EmployeeProfile.objects.filter(pk__in=pm_profile_ids).update(is_project_manager=True)


class Migration(migrations.Migration):

    dependencies = [
        ('employees', '0033_backfill_is_project_manager'),
        ('accounts', '0018_usersecurityprofile_workspace_password_hash_and_more'),
        ('projects', '0024_gantt_import_batch'),
    ]

    operations = [
        migrations.RunPython(sync_project_manager_flag, migrations.RunPython.noop),
    ]
