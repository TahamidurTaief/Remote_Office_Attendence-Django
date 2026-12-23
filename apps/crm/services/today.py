"""The few numbers that say whether CRM work is waiting. Sidebar, dashboards, digest and assistant share them."""
from datetime import datetime, time, timedelta

from django.db.models import Sum
from django.utils import timezone

from ..models import AMCVisit, FollowUp, Lead, Opportunity, Quotation, ServiceTicket
from ..scoping import can, current_employee, visible


def end_of_day(day=None):
    return timezone.make_aware(datetime.combine((day or timezone.localdate()) + timedelta(days=1), time.min))


def my_followups(user, tenant):
    """Open follow-ups due today or earlier; of this person, or of everybody for users without an employee record."""
    rows = visible(FollowUp, user, tenant).filter(status=FollowUp.OPEN, due_at__lt=end_of_day())
    employee = current_employee(user)
    return rows.filter(assignee=employee) if employee else rows


def waiting_leads(user, tenant):
    return visible(Lead, user, tenant).filter(status__in=Lead.OPEN, responded_at=None)


def summary(user, tenant):
    """None for people without CRM work."""
    data = {}
    if can(user, 'crm.view'):
        waiting = waiting_leads(user, tenant)
        deals = visible(Opportunity, user, tenant).filter(closed_at=None)
        data.update(waiting=waiting.count(), late=waiting.filter(response_due_at__lt=timezone.now()).count(),
                    followups=my_followups(user, tenant).count(), deals=deals.count(), amount=deals.aggregate(total=Sum('amount'))['total'] or 0)
        if can(user, 'crm_crm_quotations.approve'):
            data['approvals'] = visible(Quotation, user, tenant).filter(status=Quotation.PENDING).count()
    if can(user, 'crm_crm_service.view'):
        data.update(visits=visible(AMCVisit, user, tenant).filter(status='planned', due_date__lte=timezone.localdate() + timedelta(days=7)).count(),
                    tickets=visible(ServiceTicket, user, tenant).filter(status__in=ServiceTicket.OPEN_STATES).count())
    return data or None
