from django.db import migrations
from django.utils import timezone


def backfill_missing_profiles(apps, schema_editor):
    Employee = apps.get_model('employees', 'Employee')
    EmployeeProfile = apps.get_model('employees', 'EmployeeProfile')

    for emp in Employee.objects.select_related('user', 'branch', 'department', 'designation').all():
        profile = EmployeeProfile.objects.filter(master_employee_id=emp.pk).first()
        if not profile and emp.user_id:
            profile = EmployeeProfile.objects.filter(user_id=emp.user_id).first()
        if not profile and emp.employee_number:
            candidate = EmployeeProfile.objects.filter(employee_id=emp.employee_number).first()
            if candidate and (candidate.master_employee_id is None or candidate.master_employee_id == emp.pk):
                profile = candidate

        if profile:
            update_fields = []
            if profile.master_employee_id != emp.pk:
                profile.master_employee_id = emp.pk
                update_fields.append('master_employee_id')
            if emp.user_id and profile.user_id is None:
                if not EmployeeProfile.objects.filter(user_id=emp.user_id).exclude(pk=profile.pk).exists():
                    profile.user_id = emp.user_id
                    update_fields.append('user_id')
            if update_fields:
                profile.save(update_fields=update_fields)
            continue

        user_phone = (emp.user.phone or '').strip() if emp.user_id and emp.user else ''
        phone = (emp.phone or user_phone or '').strip()
        if phone and EmployeeProfile.objects.filter(phone=phone).exists():
            phone = ''

        user_id = emp.user_id if (emp.user_id and not EmployeeProfile.objects.filter(user_id=emp.user_id).exists()) else None
        full_name = f"{emp.first_name or ''} {emp.last_name or ''}".strip() or emp.employee_number

        EmployeeProfile.objects.create(
            user_id=user_id,
            master_employee_id=emp.pk,
            employee_id=emp.employee_number,
            full_name=full_name,
            department=emp.department.name if emp.department_id else '',
            designation=emp.designation.name if emp.designation_id else '',
            phone=phone,
            joined_date=emp.joined_date or timezone.localdate(),
            branch_id=emp.branch_id,
            is_active=(emp.status == 'active' and not emp.is_suspended and not emp.is_trashed),
        )


class Migration(migrations.Migration):

    dependencies = [
        ('employees', '0039_employeeprofile_nullable_user_blank_phone'),
    ]

    operations = [
        migrations.RunPython(backfill_missing_profiles, reverse_code=migrations.RunPython.noop),
    ]
