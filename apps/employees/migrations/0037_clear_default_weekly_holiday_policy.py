from django.db import migrations


def clear_default_weekly_holiday_policy(apps, schema_editor):
    Employee = apps.get_model('employees', 'Employee')
    updated = Employee.objects.filter(weekly_holiday_policy='Friday, Saturday').update(
        weekly_holiday_policy=''
    )
    print(f"Cleared default weekly_holiday_policy on {updated} employee(s).")


class Migration(migrations.Migration):

    dependencies = [
        ('employees', '0036_alter_employee_weekly_holiday_policy'),
    ]

    operations = [
        migrations.RunPython(
            clear_default_weekly_holiday_policy,
            reverse_code=migrations.RunPython.noop,
        ),
    ]
