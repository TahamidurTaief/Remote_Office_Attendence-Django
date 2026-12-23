"""Which CRM rows a person may see. Every view and export starts from ``visible()``.

The tenant always applies. Inside it, the data scope of the permission decides:
own rows, the team's rows, the department's, the branch's or all. Rows nobody
owns yet are shown from team scope upwards, so somebody can assign them.
"""
from django.db.models import Q
from django.http import Http404

from apps.accounts.engine import PermissionEngine
from apps.accounts.models import DataScope
from apps.employees.hierarchy_services import OrgHierarchyService
from apps.employees.models import Employee
from apps.tenants.query import for_tenant

from .models import (
    AMCContract, AMCVisit, Account, Activity, Attachment, Contact, FollowUp, Lead, Opportunity, Product, Quotation,
    ServiceTicket, SiteSurvey,
)

ALL = object()

# Permission that opens a kind of record, and the paths that make a row "mine".
RULES = {
    Lead: ('crm.view', ('owner',)),
    Opportunity: ('crm.view', ('owner',)),
    Account: ('crm.view', ('owner', 'opportunities__owner', 'leads__owner')),
    Contact: ('crm.view', ('account__owner', 'account__opportunities__owner', 'leads__owner')),
    FollowUp: ('crm.view', ('assignee', 'lead__owner', 'opportunity__owner')),
    Activity: ('crm.view', ('lead__owner', 'opportunity__owner', 'account__owner')),
    Quotation: ('crm_crm_quotations.view', ('owner', 'opportunity__owner')),
    SiteSurvey: ('crm_crm_service.view', ('engineer', 'opportunity__owner')),
    AMCContract: ('crm_crm_service.view', ('owner', 'engineer')),
    AMCVisit: ('crm_crm_service.view', ('engineer', 'contract__owner', 'contract__engineer')),
    ServiceTicket: ('crm_crm_service.view', ('engineer', 'contract__owner', 'contract__engineer')),
    Product: ('crm_crm_products.view', None),  # the catalogue is shared by everybody who may open it
}


PARENTS = {FollowUp: ('lead', 'opportunity', 'account'), Activity: ('lead', 'opportunity', 'account')}


def can(user, codename):
    return bool(user and user.is_authenticated and (user.is_superuser or PermissionEngine.evaluate(user, codename).allowed))


def current_employee(user):
    """Employee master record of a user, or None."""
    if not hasattr(user, '_crm_employee'):
        employee = getattr(user, 'employee_master', None)
        if employee is None:
            profile = getattr(user, 'employee_profile', None)
            employee = getattr(profile, 'master_employee', None)
        user._crm_employee = employee
    return user._crm_employee


def owner_scope(user, codename):
    """``ALL``, or ``(employee ids, include unowned rows)``. No permission gives an empty set."""
    cache = user.__dict__.setdefault('_crm_scope', {})
    if codename not in cache:
        cache[codename] = _owner_scope(user, codename)
    return cache[codename]


def _owner_scope(user, codename):
    if not user.is_authenticated:
        return frozenset(), False
    if user.is_superuser:
        return ALL
    result = PermissionEngine.evaluate(user, codename)
    if not result.allowed:
        return frozenset(), False
    if result.data_scope in (DataScope.GLOBAL, DataScope.COMPANY):
        return ALL
    employee = current_employee(user)
    if employee is None:
        return frozenset(), False
    if result.data_scope == DataScope.TEAM:
        ids = OrgHierarchyService.get_all_subordinates(employee).values_list('pk', flat=True)
    elif result.data_scope == DataScope.DEPARTMENT and employee.department_id:
        ids = Employee.objects.filter(department_id=employee.department_id).values_list('pk', flat=True)
    elif result.data_scope == DataScope.BRANCH and employee.branch_id:
        ids = Employee.objects.filter(branch_id=employee.branch_id).values_list('pk', flat=True)
    else:
        return frozenset([employee.pk]), False
    return frozenset([employee.pk, *ids]), True


def visible(model, user, tenant, codename=None):
    """Live rows of ``model`` in ``tenant`` this person may see."""
    permission, paths = RULES[model]
    codename = codename or permission
    rows = for_tenant(model, tenant)
    if any(field.name == 'is_trashed' for field in model._meta.fields):
        rows = rows.filter(is_trashed=False)
    for parent in PARENTS.get(model, ()):  # work on a trashed record is gone together with it
        rows = rows.exclude(**{f'{parent}__is_trashed': True})
    scope = owner_scope(user, codename)
    if scope is ALL or (paths is None and can(user, codename)):
        return rows
    ids, unowned = scope
    if paths is None or not ids:
        return rows.none()
    mine = Q()
    for path in paths:
        mine |= Q(**{f'{path}__in': ids})
    if model in (Account, Contact):
        mine |= Q(created_by=user)
    if unowned:
        # Only the first path is the owner; the others are ways to reach a row.
        mine |= Q(**{f'{paths[0]}__isnull': True})
    if any('__' in path for path in paths):
        # A subquery instead of joins: no duplicate rows, and annotations stay correct.
        return rows.filter(pk__in=for_tenant(model, tenant).filter(mine).order_by().values('pk'))
    return rows.filter(mine)


def get_visible(model, user, tenant, pk, codename=None, queryset=None):
    """The row, or 404: whether a hidden record exists is not revealed."""
    rows = visible(model, user, tenant, codename)
    if queryset is not None:
        rows = queryset(rows)
    record = rows.filter(pk=pk).first()
    if record is None:
        raise Http404(f'{model._meta.verbose_name} not found')
    return record


def visible_attachments(user, tenant):
    """An attachment is as visible as the record it hangs on."""
    allowed = Q()
    for name, model in (('lead', Lead), ('opportunity', Opportunity), ('account', Account), ('survey', SiteSurvey),
                        ('visit', AMCVisit), ('ticket', ServiceTicket)):
        allowed |= Q(**{f'{name}__in': visible(model, user, tenant).order_by().values('pk')})
    return for_tenant(Attachment, tenant).filter(allowed, is_trashed=False)


def assignable_employees(user, tenant, codename='crm.edit'):
    """People this user may hand work to."""
    employees = Employee.objects.filter(is_trashed=False, user__is_active=True).exclude(status='archived')
    scope = owner_scope(user, codename)
    if scope is not ALL:
        employees = employees.filter(pk__in=scope[0])
    return employees.order_by('first_name', 'last_name')
