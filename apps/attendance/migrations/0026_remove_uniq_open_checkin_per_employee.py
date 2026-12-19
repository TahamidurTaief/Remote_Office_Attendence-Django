import importlib

from django.db import migrations


def _remove_constraint_if_exists(apps, schema_editor):
    mig_0024 = importlib.import_module(
        'apps.attendance.migrations.0024_unique_open_checkin_per_employee'
    )
    mig_0024.remove_constraint_if_exists(apps, schema_editor)


def _restore_constraint_if_no_duplicates(apps, schema_editor):
    mig_0024 = importlib.import_module(
        'apps.attendance.migrations.0024_unique_open_checkin_per_employee'
    )
    mig_0024.apply_constraint_if_no_duplicates(apps, schema_editor)


class Migration(migrations.Migration):

    dependencies = [
        ('attendance', '0025_alter_attendancelocation_latitude_longitude'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RemoveConstraint(
                    model_name='attendance',
                    name='uniq_open_checkin_per_employee',
                ),
            ],
            database_operations=[
                migrations.RunPython(
                    _remove_constraint_if_exists,
                    reverse_code=_restore_constraint_if_no_duplicates,
                ),
            ],
        ),
    ]
