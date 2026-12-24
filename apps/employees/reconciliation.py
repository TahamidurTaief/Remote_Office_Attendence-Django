import logging
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone
from apps.employees.models import Employee, EmployeeProfile, Department, Designation, EmployeeStatus

logger = logging.getLogger(__name__)


def _advance_id_sequence(model):
    """PostgreSQL does not notice ids chosen by us: without this the next ordinary insert picks the same id and fails."""
    if connection.vendor != 'postgresql':
        return
    table, pk = connection.ops.quote_name(model._meta.db_table), connection.ops.quote_name(model._meta.pk.column)
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_get_serial_sequence(%s, %s)', [table, model._meta.pk.column])
        sequence = cursor.fetchone()[0]
        if sequence:
            cursor.execute(
                f'SELECT setval(%s, GREATEST((SELECT MAX({pk}) FROM {table}), (SELECT last_value FROM {sequence})))',
                [sequence])


def reconcile_single_profile(profile):
    """
    Reconciles a single EmployeeProfile with the canonical Employee master model.
    Ensures Department, Designation, and Employee master exist and are linked.
    """
    try:
        with transaction.atomic():
            full_name = (profile.full_name or '').strip()
            if ' ' in full_name:
                first_name, last_name = full_name.split(' ', 1)
            else:
                first_name = full_name or (getattr(profile.user, 'first_name', 'Employee') if profile.user else 'Employee')
                last_name = (getattr(profile.user, 'last_name', 'Staff') or 'Staff') if profile.user else 'Staff'

            dept_obj = None
            if profile.department and profile.department.strip():
                dept_name = profile.department.strip()
                dept_obj = Department.objects.filter(name__iexact=dept_name).first()
                if not dept_obj:
                    dept_obj = Department.objects.create(
                        name=dept_name,
                        is_active=True,
                        is_global=True,
                    )
                if profile.branch and not dept_obj.branches.filter(pk=profile.branch_id).exists():
                    dept_obj.branches.add(profile.branch)

            desig_obj = None
            if profile.designation and profile.designation.strip():
                desig_name = profile.designation.strip()
                desig_obj = Designation.objects.filter(name__iexact=desig_name).first()
                if not desig_obj:
                    desig_obj = Designation.objects.create(
                        name=desig_name,
                        is_active=True,
                        department=dept_obj
                    )
                elif not desig_obj.department_id and dept_obj:
                    desig_obj.department = dept_obj
                    desig_obj.save(update_fields=['department'])

            emp_number = (profile.employee_id or f'EMP-{profile.pk:04d}').strip()

            emp = None
            if profile.master_employee_id:
                emp = Employee.objects.filter(pk=profile.master_employee_id).first()
            if not emp and profile.user_id:
                emp = Employee.objects.filter(user_id=profile.user_id).first()
            if not emp:
                emp = Employee.objects.filter(employee_number=emp_number).first()

            if not emp:
                # Ensure unique employee_number if already taken
                unique_emp_number = emp_number
                if Employee.objects.filter(employee_number=unique_emp_number).exists():
                    unique_emp_number = f"{emp_number}-{profile.pk}"

                user_to_assign = profile.user
                if user_to_assign and Employee.objects.filter(user=user_to_assign).exists():
                    user_to_assign = None

                create_kwargs = dict(
                    employee_number=unique_emp_number,
                    first_name=first_name,
                    last_name=last_name,
                    user=user_to_assign,
                    phone=profile.phone or (profile.user.phone if profile.user else ''),
                    emergency_contact_phone=profile.emergency_contact or '',
                    branch=profile.branch,
                    department=dept_obj,
                    designation=desig_obj,
                    joined_date=profile.joined_date or timezone.localdate(),
                    status=EmployeeStatus.ACTIVE if profile.is_active else EmployeeStatus.INACTIVE,
                    is_trashed=False,
                )
                if not Employee.objects.filter(pk=profile.pk).exists():
                    create_kwargs['id'] = profile.pk

                emp = Employee.objects.create(**create_kwargs)
                if 'id' in create_kwargs:
                    _advance_id_sequence(Employee)
            else:
                updates = []
                if profile.user and not emp.user_id and not Employee.objects.filter(user=profile.user).exclude(pk=emp.pk).exists():
                    emp.user = profile.user
                    updates.append('user')
                if not emp.branch_id and profile.branch_id:
                    emp.branch = profile.branch
                    updates.append('branch')
                if not emp.department_id and dept_obj:
                    emp.department = dept_obj
                    updates.append('department')
                if not emp.designation_id and desig_obj:
                    emp.designation = desig_obj
                    updates.append('designation')
                if not emp.phone and profile.phone:
                    emp.phone = profile.phone
                    updates.append('phone')
                if emp.is_trashed:
                    emp.is_trashed = False
                    updates.append('is_trashed')
                if updates:
                    emp.save(update_fields=updates)

            # Keep OneToOne relation clean
            EmployeeProfile.objects.filter(master_employee_id=emp.pk).exclude(pk=profile.pk).update(master_employee=None)
            if profile.master_employee_id != emp.pk:
                EmployeeProfile.objects.filter(pk=profile.pk).update(master_employee_id=emp.pk)
                return True
            return False

    except Exception as err:
        logger.error(f"Error reconciling profile {profile.pk} ({profile.employee_id}): {err}", exc_info=True)
        return False


def get_unsynced_profiles_queryset(base_qs=None):
    """Returns EmployeeProfile queryset missing a valid linked Employee master."""
    qs = base_qs if base_qs is not None else EmployeeProfile.objects.all()
    return qs.filter(
        Q(master_employee__isnull=True) | ~Q(master_employee_id__in=Employee.objects.values('pk'))
    )


def reconcile_all_employee_profiles():
    """
    Reconciliation service:
    Scans for any EmployeeProfile that has no linked Employee master record,
    or where the linked Employee record is missing/broken.
    Creates or links the canonical Employee master record so it is immediately
    visible in the Employee Directory.
    """
    try:
        profiles = list(
            get_unsynced_profiles_queryset()
            .select_related('user', 'branch', 'master_employee')
        )
    except Exception as e:
        logger.warning(f"Could not load EmployeeProfiles during reconciliation: {e}")
        return 0

    reconciled_count = 0
    for profile in profiles:
        if reconcile_single_profile(profile):
            reconciled_count += 1

    return reconciled_count


def ensure_legacy_profile_for_employee(employee, is_project_manager=None):
    """
    Create or link an EmployeeProfile for a master Employee, even when the
    employee has no login user or phone number.
    """
    from django.utils import timezone

    if not employee or not employee.pk:
        return None, False

    profile = EmployeeProfile.objects.filter(master_employee_id=employee.pk).first()
    if not profile and employee.user_id:
        profile = EmployeeProfile.objects.filter(user_id=employee.user_id).first()
    if not profile and employee.employee_number:
        candidate = EmployeeProfile.objects.filter(employee_id=employee.employee_number).first()
        if candidate and (candidate.master_employee_id is None or candidate.master_employee_id == employee.pk):
            profile = candidate

    user_phone = ''
    if employee.user_id and employee.user:
        user_phone = (employee.user.phone or '').strip()
    phone = (employee.phone or user_phone or '').strip()

    if profile:
        update_fields = []
        if profile.master_employee_id != employee.pk:
            profile.master_employee = employee
            update_fields.append('master_employee')
        if employee.user_id and profile.user_id != employee.user_id:
            if not EmployeeProfile.objects.filter(user_id=employee.user_id).exclude(pk=profile.pk).exists():
                profile.user = employee.user
                update_fields.append('user')
        full_name = employee.get_full_name()
        if full_name and profile.full_name != full_name:
            profile.full_name = full_name
            update_fields.append('full_name')
        if profile.branch_id != employee.branch_id:
            profile.branch = employee.branch
            update_fields.append('branch')
        if phone and profile.phone != phone:
            if not EmployeeProfile.objects.filter(phone=phone).exclude(pk=profile.pk).exists():
                profile.phone = phone
                update_fields.append('phone')
        is_active_val = employee.is_login_allowed()
        if profile.is_active != is_active_val:
            profile.is_active = is_active_val
            update_fields.append('is_active')
        if is_project_manager is not None and profile.is_project_manager != bool(is_project_manager):
            profile.is_project_manager = bool(is_project_manager)
            update_fields.append('is_project_manager')

        if update_fields:
            profile._syncing_from_master = True
            try:
                profile.save(update_fields=update_fields)
            finally:
                profile._syncing_from_master = False
        return profile, False

    if phone and EmployeeProfile.objects.filter(phone=phone).exists():
        phone = ''

    user_obj = None
    if employee.user_id and not EmployeeProfile.objects.filter(user_id=employee.user_id).exists():
        user_obj = employee.user

    profile = EmployeeProfile(
        user=user_obj,
        master_employee=employee,
        employee_id=employee.employee_number,
        full_name=employee.get_full_name(),
        department=employee.department.name if employee.department_id else '',
        designation=employee.designation.name if employee.designation_id else '',
        phone=phone,
        joined_date=employee.joined_date or timezone.localdate(),
        branch=employee.branch,
        is_active=employee.is_login_allowed(),
        is_project_manager=bool(is_project_manager) if is_project_manager is not None else False,
    )
    profile._syncing_from_master = True
    try:
        profile.save()
    finally:
        profile._syncing_from_master = False
    return profile, True

