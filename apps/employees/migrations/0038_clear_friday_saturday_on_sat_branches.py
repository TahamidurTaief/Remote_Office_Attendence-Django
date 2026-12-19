from django.db import migrations


def clear_friday_saturday_on_saturday_working_branches(apps, schema_editor):
    Employee = apps.get_model("employees", "Employee")
    OfficeSchedule = apps.get_model("branches", "OfficeSchedule")

    sat_branch_ids = [
        sched.branch_id
        for sched in OfficeSchedule.objects.all().only("branch_id", "working_days")
        if any(str(day).strip().lower() == "saturday" for day in (sched.working_days or []))
    ]

    if not sat_branch_ids:
        print("Cleared weekly_holiday_policy on 0 employee(s) (no Saturday-working branch schedules).")
        return

    updated = Employee.objects.filter(
        weekly_holiday_policy="Friday, Saturday",
        branch_id__in=sat_branch_ids,
    ).update(weekly_holiday_policy="")
    print(f"Cleared weekly_holiday_policy='Friday, Saturday' on {updated} Saturday-working branch employee(s).")


class Migration(migrations.Migration):

    dependencies = [
        ("employees", "0037_clear_default_weekly_holiday_policy"),
        ("branches", "0002_officeschedule"),
    ]

    operations = [
        migrations.RunPython(
            clear_friday_saturday_on_saturday_working_branches,
            reverse_code=migrations.RunPython.noop,
        ),
    ]
