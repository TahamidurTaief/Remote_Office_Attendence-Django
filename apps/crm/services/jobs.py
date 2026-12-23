"""Work the scheduler does. Each job may run any number of times: what was done once is not done again."""
import re
from datetime import timedelta

from django.db.models import Q
from django.utils import timezone

from apps.notifications.models import Notification
from apps.tenants.app_settings import get_setting

from ..models import FollowUp, Lead, Opportunity, Quotation
from . import inbound, quotations, service_desk
from .assignment import auto_assign
from .notify import managers_of, notify
from .today import end_of_day


def open_leads(tenant):
    return Lead.objects.filter(tenant=tenant, status__in=Lead.OPEN, is_trashed=False)


def assign_unassigned(tenant):
    """Leads that arrived while nobody was available."""
    assigned = waiting = 0
    for lead in open_leads(tenant).filter(owner=None).select_related('unit', 'branch', 'source').order_by('created_at')[:500]:
        if auto_assign(lead):
            assigned += 1
        else:
            waiting += 1
    return {'assigned': assigned, 'still_waiting': waiting}


def sla_check(tenant):
    """One message to the owner and one to the manager when the first response is late."""
    now, alerted = timezone.now(), 0
    late = open_leads(tenant).filter(responded_at=None, overdue_alert_at=None, response_due_at__lt=now)
    for lead in late.select_related('owner__user', 'owner__reporting_manager__user')[:500]:
        if not Lead.objects.filter(pk=lead.pk, overdue_alert_at=None).update(overdue_alert_at=now):
            continue
        notify('crm_leads', [lead.owner], f'Call {lead} now', 'The first response is late.', lead.get_absolute_url())
        notify('crm_leads', [person for person in managers_of(lead.owner, tenant) if person != lead.owner], f'No response yet: {lead}',
               f'{lead.owner.get_full_name()} has not called.' if lead.owner else 'Nobody has this lead.', lead.get_absolute_url())
        alerted += 1
    return {'alerted': alerted}


def _due(tenant):
    """Open follow-ups whose lead, deal or customer is still there."""
    return FollowUp.objects.filter(tenant=tenant, status=FollowUp.OPEN, is_trashed=False, assignee__user__is_active=True) \
        .exclude(Q(lead__is_trashed=True) | Q(opportunity__is_trashed=True) | Q(account__is_trashed=True)) \
        .select_related('assignee__user', 'lead', 'opportunity', 'account')


def followup_digest(tenant, now=None):
    """The reminder shortly before each follow-up, and once a morning everything that is due today."""
    now = timezone.localtime(now or timezone.now())
    reminded = digests = 0
    soon = now + timedelta(minutes=get_setting('notifications.crm_followup_minutes', tenant))
    for item in _due(tenant).filter(reminded_at=None, due_at__gt=now - timedelta(hours=1), due_at__lte=soon)[:500]:
        if FollowUp.objects.filter(pk=item.pk, reminded_at=None).update(reminded_at=now):
            reminded += notify('crm_followups', [item.assignee], f'{timezone.localtime(item.due_at):%H:%M} {item.title}',
                               str(item.parent or ''), item.get_absolute_url())
    if get_setting('notifications.crm_digest', tenant) and f'{now:%H:%M}' >= get_setting('notifications.crm_digest_time', tenant):
        people = {}
        for item in _due(tenant).filter(due_at__lt=end_of_day(now.date())).order_by('due_at'):
            people.setdefault(item.assignee, []).append(item)
        midnight = now.replace(hour=0, minute=0, second=0, microsecond=0)
        told = set(Notification.objects.filter(notif_type='crm_digest', created_at__gte=midnight).values_list('recipient_id', flat=True))
        for person, items in people.items():
            if person.user_id in told:
                continue
            late = sum(1 for item in items if item.due_at < midnight)
            lines = [f'{timezone.localtime(item.due_at):%H:%M} {item.title}: {item.parent or ""}' for item in items[:5]]
            if len(items) > 5:
                lines.append(f'and {len(items) - 5} more')
            digests += notify('crm_digest', [person], f'{len(items)} follow-up(s) today' + (f', {late} late' if late else ''),
                              '\n'.join(lines), '/crm/follow-ups/?who=me')
    return {'reminded': reminded, 'digests': digests}


def expire_quotations(tenant):
    """Close quotations past their date; warn the owner once, up to three days before."""
    today, warned = timezone.localdate(), 0
    for quote in Quotation.objects.filter(tenant=tenant, status=Quotation.SENT, is_trashed=False, valid_until__gte=today,
                                          valid_until__lte=today + timedelta(days=3)).select_related('owner__user', 'account'):
        link, title = quote.get_absolute_url(), f'{quote.label} expires soon'
        if quote.owner and quote.owner.user_id and not Notification.objects.filter(recipient_id=quote.owner.user_id, link=link, title=title).exists():
            warned += notify('crm_quotes', [quote.owner], title, f'{quote.account.name}: valid until {quote.valid_until:%d %b}.', link)
    return {'expired': quotations.expire_due(tenant), 'warned': warned}


def amc_renewals(tenant):
    return service_desk.renewal_run(tenant)


def stale_leads(tenant):
    """Leads and deals nobody touched for a while. One message per owner, again only after new activity."""
    now = timezone.now()
    before = now - timedelta(days=get_setting('crm.stale_days', tenant))
    owners, count = {}, 0
    deals = Opportunity.objects.filter(tenant=tenant, closed_at=None, is_trashed=False)
    for rows in (open_leads(tenant), deals):
        stale = rows.filter(last_activity_at__lt=before, stale_alert_at=None).exclude(next_followup_at__gte=now)
        for record in stale.select_related('owner__user')[:1000]:
            if type(record).objects.filter(pk=record.pk, stale_alert_at=None).update(stale_alert_at=now):
                count += 1
                owners.setdefault(record.owner, []).append(record)
    for owner, records in owners.items():
        one = records[0] if len(records) == 1 else None
        notify('crm_leads', [owner] if owner else managers_of(None, tenant), f'No activity on {one or f"{len(records)} leads and deals"}',
               ', '.join(str(record) for record in records[:8]), one.get_absolute_url() if one else '/crm/leads/')
    return {'stale': count, 'old_requests_removed': inbound.forget_old_requests(tenant)}


# Bangladeshi mobiles, and numbers in international form. Dates and amounts must stay readable.
PHONE = re.compile(r'(?<![\w.+-])(?:(?:\+|00)?88[ -]?)?01[3-9]\d{2}[ -]?\d{3}[ -]?\d{3}(?!\d)|(?<!\w)\+\d(?:[ -]?\d){7,14}')
EMAIL = re.compile(r'[\w.+-]+@[\w-]+(?:\.[\w-]+)+')


def mask_contacts(text):
    """Emails and phone numbers replaced, for text that leaves the company."""
    return PHONE.sub('[phone]', EMAIL.sub('[email]', text))
