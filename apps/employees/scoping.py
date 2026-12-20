from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.http import Http404

from apps.accounts.engine import PermissionEngine
from apps.accounts.models import DataScope


_ACTION_TYPE_MAP = {
    'view': 'view',
    'add': 'create',
    'create': 'create',
    'edit': 'update',
    'update': 'update',
    'delete': 'delete',
    'approve': 'approve',
    'export': 'export',
}


def _normalize_action_type(action):
    return _ACTION_TYPE_MAP.get(action, action or 'view')


def _resolve_user_branch(user):
    emp_master = getattr(user, 'employee_master', None)
    emp_profile = getattr(user, 'employee_profile', None)
    if emp_master and getattr(emp_master, 'branch_id', None):
        return emp_master.branch
    if emp_profile and getattr(emp_profile, 'branch_id', None):
        return emp_profile.branch
    return None


def _extract_user_department_identity(user):
    """
    Extract canonical department IDs and names from user context.
    Supports both master Employee.department (FK) and EmployeeProfile.department (CharField).
    """
    emp_master = getattr(user, 'employee_master', None)
    emp_profile = getattr(user, 'employee_profile', None)

    dept_ids = set()
    dept_names = set()

    if emp_master:
        dept_fk = getattr(emp_master, 'department', None)
        if dept_fk is not None:
            if hasattr(dept_fk, 'id'):
                dept_ids.add(dept_fk.id)
                name = getattr(dept_fk, 'name', None)
                if name and isinstance(name, str) and name.strip():
                    dept_names.add(name.strip())
            elif isinstance(dept_fk, int):
                dept_ids.add(dept_fk)
            elif isinstance(dept_fk, str) and dept_fk.strip():
                dept_names.add(dept_fk.strip())
        if getattr(emp_master, 'department_id', None):
            dept_ids.add(emp_master.department_id)

    if emp_profile:
        prof_dept = getattr(emp_profile, 'department', None)
        if prof_dept is not None:
            if hasattr(prof_dept, 'id'):
                dept_ids.add(prof_dept.id)
                name = getattr(prof_dept, 'name', None)
                if name and isinstance(name, str) and name.strip():
                    dept_names.add(name.strip())
            elif isinstance(prof_dept, int):
                dept_ids.add(prof_dept)
            elif isinstance(prof_dept, str) and prof_dept.strip():
                dept_names.add(prof_dept.strip())

    user_dept = getattr(user, 'department', None)
    if user_dept is not None:
        if hasattr(user_dept, 'id'):
            dept_ids.add(user_dept.id)
            name = getattr(user_dept, 'name', None)
            if name and isinstance(name, str) and name.strip():
                dept_names.add(name.strip())
        elif isinstance(user_dept, int):
            dept_ids.add(user_dept)
        elif isinstance(user_dept, str) and user_dept.strip():
            dept_names.add(user_dept.strip())

    if dept_names:
        from apps.employees.models import Department
        try:
            name_q = Q()
            for name in dept_names:
                name_q |= Q(name__iexact=name)
            for m in Department.objects.filter(name_q).values('id', 'name'):
                dept_ids.add(m['id'])
                if m.get('name'):
                    dept_names.add(m['name'].strip())
        except Exception:
            pass

    if dept_ids and not dept_names:
        from apps.employees.models import Department
        try:
            for n in Department.objects.filter(id__in=dept_ids).values_list('name', flat=True):
                if n and n.strip():
                    dept_names.add(n.strip())
        except Exception:
            pass

    return dept_ids, dept_names


def get_scoped_employee_queryset(user, codename='employees.view', action='view', base_qs=None):
    """
    Authoritative database-scoped queryset for Employee.
    Enforces PermissionEngine, DataScope, branch/department/hierarchy/own context,
    and explicit revocations. Fails closed when required scope context is missing.
    """
    from apps.employees.models import Employee

    if base_qs is None:
        base_qs = Employee.objects.all()

    if not user or not user.is_authenticated:
        return base_qs.none()

    if user.is_superuser:
        return base_qs

    perm_action = _normalize_action_type(action)
    eval_res = PermissionEngine.evaluate(user, codename, action_type=perm_action)
    if not eval_res.allowed:
        return base_qs.none()

    scope = eval_res.data_scope
    if scope in (DataScope.GLOBAL, DataScope.COMPANY):
        return base_qs

    emp_master = getattr(user, 'employee_master', None)
    emp_profile = getattr(user, 'employee_profile', None)

    if scope == DataScope.BRANCH:
        user_branch = _resolve_user_branch(user)
        if not user_branch:
            return base_qs.none()
        return base_qs.filter(branch=user_branch)

    if scope == DataScope.DEPARTMENT:
        dept_ids, dept_names = _extract_user_department_identity(user)
        if not dept_ids and not dept_names:
            return base_qs.none()
        dept_q = Q()
        if dept_ids:
            dept_q |= Q(department_id__in=dept_ids)
        for name in dept_names:
            dept_q |= Q(department__name__iexact=name)
        return base_qs.filter(dept_q).distinct()

    if scope == DataScope.TEAM:
        if not emp_master:
            return base_qs.none()
        from apps.employees.hierarchy_services import OrgHierarchyService
        sub_ids = list(OrgHierarchyService.get_all_subordinates(emp_master).values_list('id', flat=True))
        sub_ids.append(emp_master.id)
        return base_qs.filter(pk__in=sub_ids)

    if scope == DataScope.OWN:
        own_q = Q(user=user)
        if emp_master:
            own_q |= Q(pk=emp_master.pk)
        if emp_profile and getattr(emp_profile, 'master_employee_id', None):
            own_q |= Q(pk=emp_profile.master_employee_id)
        return base_qs.filter(own_q).distinct()

    return base_qs.none()


def get_scoped_employee_profile_queryset(user, codename='employees.view', action='view', base_qs=None):
    """
    Authoritative database-scoped queryset for legacy EmployeeProfile.
    """
    from apps.employees.models import EmployeeProfile

    if base_qs is None:
        base_qs = EmployeeProfile.objects.all()

    if not user or not user.is_authenticated:
        return base_qs.none()

    if user.is_superuser:
        return base_qs

    perm_action = _normalize_action_type(action)
    eval_res = PermissionEngine.evaluate(user, codename, action_type=perm_action)
    if not eval_res.allowed:
        return base_qs.none()

    scope = eval_res.data_scope
    if scope in (DataScope.GLOBAL, DataScope.COMPANY):
        return base_qs

    emp_master = getattr(user, 'employee_master', None)
    emp_profile = getattr(user, 'employee_profile', None)

    if scope == DataScope.BRANCH:
        user_branch = _resolve_user_branch(user)
        if not user_branch:
            return base_qs.none()
        return base_qs.filter(
            Q(master_employee__branch=user_branch) |
            Q(master_employee__isnull=True, branch=user_branch)
        ).distinct()

    if scope == DataScope.DEPARTMENT:
        dept_ids, dept_names = _extract_user_department_identity(user)
        if not dept_ids and not dept_names:
            return base_qs.none()
        dept_q = Q()
        if dept_ids:
            dept_q |= Q(master_employee__department_id__in=dept_ids)
        for name in dept_names:
            dept_q |= Q(department__iexact=name)
            dept_q |= Q(master_employee__department__name__iexact=name)
        return base_qs.filter(dept_q).distinct()

    if scope == DataScope.TEAM:
        if not emp_master:
            return base_qs.none()
        from apps.employees.hierarchy_services import OrgHierarchyService
        sub_ids = list(OrgHierarchyService.get_all_subordinates(emp_master).values_list('id', flat=True))
        sub_ids.append(emp_master.id)
        return base_qs.filter(master_employee_id__in=sub_ids)

    if scope == DataScope.OWN:
        own_q = Q(user=user)
        if emp_profile:
            own_q |= Q(pk=emp_profile.pk)
        return base_qs.filter(own_q).distinct()

    return base_qs.none()


def _fallback_employee_number_q(pk):
    pk_str = str(pk)
    emp_num_q = Q(employee_number=pk_str)
    if isinstance(pk, int) or pk_str.isdigit():
        emp_num_q |= Q(employee_number=f"EMP-{int(pk_str):04d}")
    else:
        emp_num_q |= Q(employee_number=f"EMP-{pk_str}")
    return emp_num_q


def get_scoped_employee_or_404(user, pk, codename='employees.view', action='view', base_qs=None, allow_fallback=True):
    """
    Resolve an Employee within the user's authorized scope without mutating DB state.
    Raises Http404 if the record does not exist or is outside the user's scope
    (do not reveal out-of-scope records exist).
    """
    from apps.employees.models import Employee, EmployeeProfile

    if not pk:
        raise Http404("No Employee found matching empty ID")

    scoped_qs = get_scoped_employee_queryset(user, codename=codename, action=action, base_qs=base_qs)

    obj = scoped_qs.filter(pk=pk).first()
    if obj:
        return obj

    if Employee.objects.filter(pk=pk).exists():
        raise Http404(f"No Employee found matching ID {pk}")

    if allow_fallback:
        obj = scoped_qs.filter(legacy_profile__pk=pk).first()
        if obj:
            return obj
        if EmployeeProfile.objects.filter(pk=pk).exists() or Employee.objects.filter(legacy_profile__pk=pk).exists():
            raise Http404(f"No Employee found matching ID {pk}")

        obj = scoped_qs.filter(user_id=pk).first()
        if obj:
            return obj
        if Employee.objects.filter(user_id=pk).exists():
            raise Http404(f"No Employee found matching ID {pk}")

        emp_num_q = _fallback_employee_number_q(pk)
        obj = scoped_qs.filter(emp_num_q).first()
        if obj:
            return obj

    raise Http404(f"No Employee found matching ID {pk}")


def get_scoped_employee_by_uuid_or_404(user, emp_uuid, codename='employees.view', action='view', base_qs=None):
    """
    Resolve an Employee by UUID within the user's authorized scope.
    Raises Http404 if the UUID does not exist or is outside the user's scope.
    """
    if not emp_uuid:
        raise Http404("No Employee found matching empty UUID")

    scoped_qs = get_scoped_employee_queryset(user, codename=codename, action=action, base_qs=base_qs)
    obj = scoped_qs.filter(uuid=emp_uuid).first()
    if obj:
        return obj

    raise Http404(f"No Employee found matching UUID {emp_uuid}")


def get_scoped_employee_profile_or_404(user, pk, codename='employees.view', action='view', base_qs=None, allow_master_fallback=False):
    """
    Resolve an EmployeeProfile within the user's authorized scope.
    Raises Http404 if not found or outside the user's scope.
    """
    if not pk:
        raise Http404("Employee profile not found")

    scoped_qs = get_scoped_employee_profile_queryset(user, codename=codename, action=action, base_qs=base_qs)
    obj = scoped_qs.filter(pk=pk).first()
    if obj:
        return obj

    if allow_master_fallback:
        obj = scoped_qs.filter(master_employee_id=pk).first()
        if obj:
            return obj

    raise Http404("Employee profile not found")


def get_scoped_master_employee_queryset(user, permission_code='payroll.view', action_type='view'):
    """
    Shared master Employee scoping helper (used by payroll and cross-module views).
    Evaluates `permission_code` + `action_type` via PermissionEngine and filters
    Employee by GLOBAL/COMPANY, BRANCH, DEPARTMENT, TEAM, or OWN.
    """
    from apps.employees.models import Employee

    if not user or not user.is_authenticated:
        return Employee.objects.none()
    if user.is_superuser:
        return Employee.objects.all()

    res = PermissionEngine.evaluate(user, permission_code, action_type=action_type)
    if not res.allowed:
        return Employee.objects.none()

    scope = res.data_scope
    if scope in (DataScope.GLOBAL, DataScope.COMPANY):
        return Employee.objects.all()

    emp_master = getattr(user, 'employee_master', None)
    emp_profile = getattr(user, 'employee_profile', None)

    if scope == DataScope.BRANCH:
        branch = None
        if emp_profile and getattr(emp_profile, 'canonical_branch', None):
            branch = emp_profile.canonical_branch
        elif emp_master and getattr(emp_master, 'branch', None):
            branch = emp_master.branch
        elif emp_profile and getattr(emp_profile, 'branch', None):
            branch = emp_profile.branch
        if not branch:
            return Employee.objects.none()
        return Employee.objects.filter(branch_id=getattr(branch, 'id', branch))

    if scope == DataScope.DEPARTMENT:
        from apps.attendance.scoping import _extract_user_department_identity as _extract_att_dept_identity
        dept_ids, dept_names = _extract_att_dept_identity(user)
        if not dept_ids and not dept_names:
            return Employee.objects.none()
        dept_q = Q()
        if dept_ids:
            dept_q |= Q(department_id__in=dept_ids)
        for name in dept_names:
            dept_q |= Q(department__name__iexact=name)
        return Employee.objects.filter(dept_q).distinct()

    if scope == DataScope.TEAM:
        actor_master = emp_master or getattr(emp_profile, 'master_employee', None)
        if not actor_master:
            return Employee.objects.none()
        from apps.employees.hierarchy_services import OrgHierarchyService
        sub_ids = list(OrgHierarchyService.get_all_subordinates(actor_master).values_list('id', flat=True))
        sub_ids.append(actor_master.id)
        return Employee.objects.filter(id__in=sub_ids)

    # OWN
    if emp_master:
        return Employee.objects.filter(pk=emp_master.pk)
    return Employee.objects.filter(user_id=user.id)


def validate_target_employee_scope(user, codename, branch=None, department=None, action='add'):
    """
    Validates that a created/updated employee's branch/department does not escape
    the actor's authorized DataScope.
    """
    if not user or not user.is_authenticated:
        raise PermissionDenied("Authentication required.")
    if user.is_superuser:
        return

    perm_action = _normalize_action_type(action)
    eval_res = PermissionEngine.evaluate(user, codename, action_type=perm_action)
    if not eval_res.allowed:
        raise PermissionDenied(f"Permission denied for {codename}.")

    scope = eval_res.data_scope
    if scope in (DataScope.GLOBAL, DataScope.COMPANY):
        return

    if scope == DataScope.BRANCH:
        user_branch = _resolve_user_branch(user)
        if not user_branch or (branch is not None and branch != user_branch):
            raise PermissionDenied("You do not have permission to manage employees outside your branch.")
        return

    if scope == DataScope.DEPARTMENT:
        dept_ids, dept_names = _extract_user_department_identity(user)
        if not dept_ids and not dept_names:
            raise PermissionDenied("Department context is required.")
        if department is not None:
            dept_id = getattr(department, 'id', department)
            dept_name = getattr(department, 'name', '')
            in_ids = dept_id in dept_ids
            in_names = dept_name and dept_name.strip().lower() in {n.lower() for n in dept_names}
            if not (in_ids or in_names):
                raise PermissionDenied("You do not have permission to manage employees outside your department.")
        return

    if scope in (DataScope.TEAM, DataScope.OWN):
        user_branch = _resolve_user_branch(user)
        if user_branch and branch is not None and branch != user_branch:
            raise PermissionDenied("You do not have permission to manage employees outside your branch.")


def get_missing_scope_message(user, codename='employees.view', action='view'):
    """
    Returns (title, description) when an authenticated non-superuser has a scoped
    permission whose required context (e.g. branch for BRANCH scope) is missing,
    causing fail-closed empty results. Returns (None, None) otherwise.
    """
    if not user or not user.is_authenticated or user.is_superuser:
        return None, None

    perm_action = _normalize_action_type(action)
    eval_res = PermissionEngine.evaluate(user, codename, action_type=perm_action)
    if not eval_res.allowed:
        return None, None

    scope = eval_res.data_scope
    if scope == DataScope.BRANCH and not _resolve_user_branch(user):
        return (
            "No Branch Assigned",
            "Your account is restricted to branch scope, but no branch is assigned to your profile. Contact an administrator to assign a branch.",
        )
    if scope == DataScope.DEPARTMENT:
        dept_ids, dept_names = _extract_user_department_identity(user)
        if not dept_ids and not dept_names:
            return (
                "No Department Assigned",
                "Your account is restricted to department scope, but no department is assigned to your profile.",
            )
    if scope == DataScope.TEAM and not getattr(user, 'employee_master', None):
        return (
            "No Employee Profile Linked",
            "Your account is restricted to team scope, but no employee record is linked to your user.",
        )
    return None, None
