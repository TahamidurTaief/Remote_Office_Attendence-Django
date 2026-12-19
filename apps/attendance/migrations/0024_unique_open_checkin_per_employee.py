import logging

from django.db import migrations, models
from django.db.models import Count

logger = logging.getLogger(__name__)

OPEN_CHECKIN_CONSTRAINT = models.UniqueConstraint(
    fields=['employee'],
    condition=models.Q(
        attendance_type='check_in',
        check_out_time__isnull=True,
        is_expired=False,
    ),
    name='uniq_open_checkin_per_employee',
)


def apply_constraint_if_no_duplicates(apps, schema_editor):
    Attendance = apps.get_model('attendance', 'Attendance')
    dup_groups = list(
        Attendance.objects.filter(
            attendance_type='check_in',
            check_out_time__isnull=True,
            is_expired=False,
        )
        .values('employee_id')
        .annotate(cnt=Count('id'))
        .filter(cnt__gt=1)
    )
    if dup_groups:
        dup_ids_by_employee = {}
        for grp in dup_groups:
            emp_id = grp['employee_id']
            ids = list(
                Attendance.objects.filter(
                    employee_id=emp_id,
                    attendance_type='check_in',
                    check_out_time__isnull=True,
                    is_expired=False,
                )
                .order_by('id')
                .values_list('id', flat=True)
            )
            dup_ids_by_employee[emp_id] = ids
        warning_msg = (
            "WARNING: Existing duplicate open check-in sessions found; skipping "
            f"constraint '{OPEN_CHECKIN_CONSTRAINT.name}'. Duplicate IDs by employee_id: {dup_ids_by_employee}"
        )
        logger.warning(warning_msg)
        print(warning_msg)
        return

    schema_editor.add_constraint(Attendance, OPEN_CHECKIN_CONSTRAINT)


def remove_constraint_if_exists(apps, schema_editor):
    Attendance = apps.get_model('attendance', 'Attendance')
    with schema_editor.connection.cursor() as cursor:
        constraints = schema_editor.connection.introspection.get_constraints(
            cursor, Attendance._meta.db_table
        )
    if OPEN_CHECKIN_CONSTRAINT.name in constraints:
        schema_editor.remove_constraint(Attendance, OPEN_CHECKIN_CONSTRAINT)


class Migration(migrations.Migration):

    dependencies = [
        ('attendance', '0023_retentionrunlog_attendancecoveragerecord'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.AddConstraint(
                    model_name='attendance',
                    constraint=OPEN_CHECKIN_CONSTRAINT,
                ),
            ],
            database_operations=[
                migrations.RunPython(
                    apply_constraint_if_no_duplicates,
                    reverse_code=remove_constraint_if_exists,
                ),
            ],
        ),
    ]
