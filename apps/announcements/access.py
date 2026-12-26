"""Who may write, change and read what.

* Everybody reads what was addressed to them; no permission is needed for that. ``announcements.view`` opens the notice board.
* ``announcements.add`` lets a person write. Its data scope decides whom they can address.
* The author looks after their own work until it is published: change it, publish it, throw it away.
* ``announcements.edit`` and ``announcements.delete`` are needed for what is published, and for the work of other authors
  within the scope of that permission.
"""
from django.contrib.auth import get_user_model
from django.db.models import Exists, OuterRef, Q

from apps.accounts.engine import PermissionEngine
from apps.accounts.models import DataScope
from apps.attendance.scoping import get_scoped_employee_queryset
from apps.employees.models import EmployeeProfile
from apps.tenants.models import TenantMembership

from .models import Announcement

ADD, EDIT, DELETE, VIEW = 'announcements.add', 'announcements.edit', 'announcements.delete', 'announcements.view'
COMPANY_WIDE = (DataScope.GLOBAL, DataScope.COMPANY)


def can(user, codename):
    return PermissionEngine.evaluate(user, codename, action_type=codename.rpartition('.')[2])


def is_company_wide(user, codename):
    result = can(user, codename)
    return bool(result.allowed and result.data_scope in COMPANY_WIDE)


# ── Whom an author can address ───────────────────────────────────────────


def accounts(tenant):
    """People of the company who can sign in."""
    here = TenantMembership.objects.filter(user=OuterRef('pk'), is_active=True)
    return (get_user_model().objects.filter(is_active=True)
            .filter(Exists(here.filter(tenant=tenant)) | ~Exists(here))
            .exclude(employee_master__is_trashed=True).exclude(employee_master__status='archived')
            .exclude(employee_profile__is_active=False))


def addressable(author, tenant):
    """Employees with an account inside the data scope of the author's ``add`` permission, without the author."""
    people = EmployeeProfile.objects.active_operational().filter(user__in=accounts(tenant))
    return get_scoped_employee_queryset(author, ADD, action='add', base_qs=people).exclude(user=author)


def recipients(announcement):
    """Accounts it goes to, by the rights the author has now. An author who left or lost the right reaches nobody."""
    author, everybody = announcement.author, accounts(announcement.tenant)
    if author is None or not author.is_active or not can(author, ADD).allowed:
        return everybody.none()
    if announcement.audience == Announcement.EVERYONE and is_company_wide(author, ADD):
        return everybody.exclude(pk=author.pk)  # also accounts without an employee record
    people = addressable(author, announcement.tenant)
    if announcement.audience == Announcement.BRANCHES:
        people = in_branches(people, announcement.branches.all())
    elif announcement.audience == Announcement.DEPARTMENTS:
        people = in_departments(people, announcement.departments.all())
    elif announcement.audience == Announcement.PEOPLE:
        people = people.filter(pk__in=announcement.people.values('pk'))
    return everybody.filter(pk__in=people.order_by().values('user_id'))


def in_branches(people, branches):
    """The branch of the employee record counts. The older profile is asked only when there is none."""
    chosen = [branch.pk for branch in branches]
    return people.filter(Q(master_employee__branch__in=chosen) | Q(master_employee__branch__isnull=True, branch__in=chosen))


def in_departments(people, departments):
    departments = list(departments)
    chosen = Q(master_employee__department__in=[department.pk for department in departments])
    for department in departments:  # the older profile holds a name instead of a department
        chosen |= Q(master_employee__department__isnull=True, department__iexact=department.name)
    return people.filter(chosen)


# ── Whose work somebody may look after ───────────────────────────────────


def looked_after(user, tenant, codename=EDIT):
    """The person's own work and, with ``codename``, that of the authors in its scope."""
    items = Announcement.objects.filter(tenant=tenant)
    if is_company_wide(user, codename):
        return items
    mine = Q(author=user)
    if can(user, codename).allowed:
        authors = get_scoped_employee_queryset(user, codename, action=codename.rpartition('.')[2], include_inactive=True)
        mine |= Q(author__in=authors.order_by().values('user_id'))
    return items.filter(mine)


def _has(user, item, codename):
    return can(user, codename).allowed and looked_after(user, item.tenant, codename).filter(pk=item.pk).exists()


def may_edit(user, item):
    own_plan = item.author_id == user.pk and not item.is_public and can(user, ADD).allowed
    return bool(own_plan or _has(user, item, EDIT))


def may_delete(user, item):
    own_plan = item.author_id == user.pk and not item.is_public and can(user, ADD).allowed
    return bool(own_plan or _has(user, item, DELETE))


def may_remind(user, item):
    if item.status != Announcement.PUBLISHED or item.is_expired:
        return False
    return bool(item.author_id == user.pk and can(user, ADD).allowed or _has(user, item, EDIT))


def readers(user, item):
    """Receipts ``user`` may see: all of them for the author, those of people in their scope for somebody else."""
    receipts = item.receipts.all()
    if item.author_id == user.pk or is_company_wide(user, EDIT):
        return receipts
    people = get_scoped_employee_queryset(user, EDIT, action='edit', include_inactive=True)
    return receipts.filter(user__in=people.order_by().values('user_id'))
