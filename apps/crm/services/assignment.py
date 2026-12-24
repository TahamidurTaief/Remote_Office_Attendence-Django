"""Who gets a new lead: round robin among the unit's people who are at work today."""
from django.db import transaction
from django.db.models import F
from django.utils import timezone

from apps.attendance.models import AttendanceAbsentLog
from apps.leave.models import LeaveRequest
from apps.tenants.app_settings import get_setting

from ..models import Lead, UnitMember
from .activities import log
from .notify import notify
from .worktime import add_working_minutes


def away_today(employee_ids, day=None):
    """Employees on approved leave or already marked absent."""
    day = day or timezone.localdate()
    on_leave = LeaveRequest.objects.filter(
        status='approved', start_date__lte=day, end_date__gte=day,
        employee__master_employee_id__in=employee_ids).values_list('employee__master_employee_id', flat=True)
    absent = AttendanceAbsentLog.objects.filter(
        date=day, employee__master_employee_id__in=employee_ids).values_list('employee__master_employee_id', flat=True)
    return {*on_leave, *absent}


def _serves(member, city):
    cities = {name.strip().lower() for name in member.cities.split(',') if name.strip()}
    return bool(city) and city.strip().lower() in cities


def pick_member(unit, city='', branch=None):
    """Next in turn, or None when nobody is available. Call inside a transaction: the rows stay locked."""
    members = list(
        UnitMember.objects.select_for_update(of=('self',)).select_related('employee__user', 'employee__reporting_manager')
        .filter(unit=unit, receives_leads=True, employee__is_trashed=False, employee__user__is_active=True)
        .exclude(employee__status__in=('archived', 'suspended', 'terminated', 'resigned'))
        .order_by(F('last_assigned_at').asc(nulls_first=True), 'pk'))
    away = away_today([member.employee_id for member in members])
    members = [member for member in members if member.employee_id not in away]
    for wanted in (
        [member for member in members if _serves(member, city)],
        [member for member in members if branch and member.employee.branch_id == branch.pk],
        [member for member in members if not member.cities.strip()],
        members,
    ):
        if wanted:
            return wanted[0]
    return None


@transaction.atomic
def assign(lead, employee, *, actor=None, automatic=False, quiet=False):
    """Give ``lead`` to ``employee``. The response clock starts with the first assignment and is not reset."""
    lead = Lead.objects.select_for_update().get(pk=lead.pk)
    if lead.owner_id == employee.pk:
        return lead
    previous = lead.owner
    now = timezone.now()
    lead.owner, lead.assigned_at = employee, now
    lead.branch = lead.branch or employee.branch
    if lead.response_due_at is None:
        lead.response_due_at = add_working_minutes(now, get_setting('crm.sla_minutes', lead.tenant), lead.tenant)
    lead.save()
    lead.followups.filter(status='open').update(assignee=employee)
    log(lead, 'system', f'Assigned to {employee.get_full_name()}' + (' automatically' if automatic else ''), actor=actor)
    if not quiet:
        notify('crm_leads', [employee], f'New lead: {lead}' if previous is None else f'Lead handed to you: {lead}',
               lead.requirement[:200] or lead.unit.name, lead.get_absolute_url(), skip_user=actor)
    return lead


@transaction.atomic
def hand_over(deal, employee, *, actor):
    """Give a deal and its open follow-ups to ``employee``."""
    if deal.owner_id == employee.pk:
        return deal
    deal.owner = employee
    deal.save()
    for followup in deal.followups.filter(status='open', is_trashed=False):
        followup.assignee = employee
        followup.save()
    log(deal, 'system', f'Given to {employee.get_full_name()}', actor=actor)
    notify('crm_leads', [employee], f'Deal handed to you: {deal}', deal.account.name, deal.get_absolute_url(), skip_user=actor)
    return deal


@transaction.atomic
def auto_assign(lead, *, force=False, quiet=False):
    """Assign an unowned lead. Returns the employee, or None when it has to wait. ``quiet``: the caller informs people."""
    if lead.owner_id or not (force or get_setting('crm.auto_assign', lead.tenant)):
        return lead.owner
    member = pick_member(lead.unit, lead.city, lead.branch)
    if member is None:
        return None
    UnitMember.objects.filter(pk=member.pk).update(last_assigned_at=timezone.now())
    assigned = assign(lead, member.employee, automatic=True, quiet=quiet)
    lead.refresh_from_db()
    return assigned.owner
