"""After the sale: surveys, AMC contracts with their visits, and tickets."""
import base64
import binascii
import io
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone

from apps.audit.services import AuditService

from ..models import AMCContract, AMCVisit, ServiceTicket
from .activities import log
from .notify import notify
from .numbers import next_number

RENEWAL_DAYS = (60, 30, 7)
MAX_SIGNATURE_BYTES = 200 * 1024


# --- Calendar ------------------------------------------------------------------------------------

def sync_calendar(record, *, title, day, engineer, actor, start=None):
    """Mirror a survey or visit into the shared schedule. That event sends its own reminder, so the CRM does not."""
    from apps.schedule.models import ScheduleEvent
    profile = getattr(engineer, 'legacy_profile', None) if engineer else None
    event = record.schedule_event
    if record.status == 'cancelled' or profile is None:
        if event:
            type(record).objects.filter(pk=record.pk).update(schedule_event=None)
            record.schedule_event = None
            event.delete()
        return None
    if event is None:
        event = ScheduleEvent(created_by=actor, event_type='Site Visit')
    elif event.title == title[:255] and event.date == day and event.start_time == start and \
            list(event.assigned_to.values_list('pk', flat=True)) == [profile.pk]:
        return event
    event.title, event.date, event.start_time, event.reminder_sent_at = title[:255], day, start, None
    event.save()
    event.assigned_to.set([profile])
    if record.schedule_event_id != event.pk:
        type(record).objects.filter(pk=record.pk).update(schedule_event=event)
        record.schedule_event = event
    return event


# --- Surveys -------------------------------------------------------------------------------------

@transaction.atomic
def save_survey(survey, *, actor):
    is_new = survey.pk is None
    if is_new:
        survey.created_by = actor
        survey.address = survey.address or survey.opportunity.account.address[:300]
    survey.save()
    moment = timezone.localtime(survey.scheduled_at)
    sync_calendar(survey, title=f'Site survey: {survey.opportunity.account.name}', day=moment.date(), start=moment.time(),
                  engineer=survey.engineer, actor=actor)
    if is_new:
        log(survey.opportunity, 'system', f'Site survey planned for {moment:%d %b, %H:%M}', actor=actor)
        notify('crm_service', [survey.engineer], f'Site survey: {survey.opportunity.account.name}', f'{moment:%d %b, %H:%M}',
               survey.get_absolute_url(), skip_user=actor)
    return survey


@transaction.atomic
def complete_survey(survey, *, actor, checklist, findings):
    if survey.status == 'cancelled':
        raise ValidationError('This survey was cancelled.')
    first_time = survey.status != 'done'
    allowed = survey.opportunity.unit.survey_checklist
    survey.checklist = {item: bool(checklist.get(item)) for item in allowed}
    survey.findings = findings
    survey.status, survey.completed_at = 'done', survey.completed_at or timezone.now()
    survey.save()
    if first_time:
        log(survey.opportunity, 'visit', 'Site survey done', actor=actor, body=findings)
        notify('crm_service', [survey.opportunity.owner], f'Survey done: {survey.opportunity.name}', findings[:200],
               survey.opportunity.get_absolute_url(), skip_user=actor)
    return survey


# --- AMC -----------------------------------------------------------------------------------------

def visit_dates(start, end, per_year):
    """Evenly spread days inside the contract, never on its last day."""
    days = (end - start).days + 1
    count = round(per_year * days / 365)
    if per_year and not count:
        count = 1
    return [start + timedelta(days=round(days * (index + 1) / (count + 1))) for index in range(count)]


@transaction.atomic
def create_contract(contract, *, actor):
    contract.number = contract.number or next_number(contract.tenant, 'AMC')
    contract.created_by = actor
    contract.save()
    plan_visits(contract, actor=actor)
    log(contract.opportunity or contract.account, 'system', f'{contract.number} started, {contract.visits.count()} visits planned',
        actor=actor)
    return contract


@transaction.atomic
def plan_visits(contract, *, actor):
    """Lay out the visits again after dates or frequency changed. Finished visits stay."""
    kept = contract.visits.exclude(status='planned')
    for visit in contract.visits.filter(status='planned').select_related('schedule_event'):
        if visit.schedule_event:
            visit.schedule_event.delete()
        visit.delete(hard=True)
    sequence = max(kept.values_list('sequence', flat=True), default=0)
    done = kept.filter(status='done').count()
    for due in visit_dates(contract.start_date, contract.end_date, contract.visits_per_year)[done:]:
        sequence += 1
        visit = AMCVisit.objects.create(tenant=contract.tenant, contract=contract, sequence=sequence, due_date=due,
                                        engineer=contract.engineer, created_by=actor)
        sync_calendar(visit, title=f'AMC visit: {contract.account.name}', day=due, engineer=contract.engineer, actor=actor)


@transaction.atomic
def save_visit(visit, *, actor):
    visit.save()
    sync_calendar(visit, title=f'AMC visit: {visit.contract.account.name}', day=visit.due_date, engineer=visit.engineer, actor=actor)
    return visit


def read_signature(data_url):
    """PNG drawn on the page -> file. Anything that is not a small real PNG is refused."""
    from PIL import Image
    prefix = 'data:image/png;base64,'
    if not data_url.startswith(prefix) or len(data_url) > MAX_SIGNATURE_BYTES * 4 // 3 + 100:
        raise ValidationError('The signature could not be read. Sign again.')
    try:
        raw = base64.b64decode(data_url[len(prefix):], validate=True)
        with Image.open(io.BytesIO(raw), formats=['PNG']) as image:
            if image.width > 2000 or image.height > 2000:
                raise ValueError
            clean = io.BytesIO()
            image.convert('RGBA').save(clean, 'PNG')  # re-encoded, so nothing but pixels is kept
    except (binascii.Error, ValueError, OSError):
        raise ValidationError('The signature could not be read. Sign again.')
    return ContentFile(clean.getvalue(), name='signature.png')


@transaction.atomic
def complete_visit(visit, *, actor, report, signed_by='', signature=''):
    if visit.status != 'planned':
        raise ValidationError('This visit is already closed.')
    if not report.strip():
        raise ValidationError('Write what was done.')
    if signature and not signed_by.strip():
        raise ValidationError('Write the name of the person who signed.')
    visit.report, visit.signed_by = report, signed_by.strip()[:120]
    visit.status, visit.completed_at = 'done', timezone.now()
    if signature:
        visit.signature = read_signature(signature)
    visit.save()
    log(visit.contract.account, 'visit', f'{visit} done', actor=actor, body=report)
    notify('crm_service', [visit.contract.owner], f'Visit done: {visit.contract.account.name}', report[:200],
           visit.get_absolute_url(), skip_user=actor)
    return visit


@transaction.atomic
def renew_contract(contract, *, actor):
    """Follow-on contract of the same length, starting the next day. Asking twice returns the same one."""
    contract = AMCContract.objects.select_for_update(of=('self',)).select_related('account', 'unit').get(pk=contract.pk)
    existing = AMCContract.objects.filter(renewed_from=contract).first()
    if existing:
        return existing
    if contract.status not in (AMCContract.ACTIVE, AMCContract.EXPIRED):
        raise ValidationError('Only an active or expired contract can be renewed.')
    start = contract.end_date + timedelta(days=1)
    renewed = AMCContract(
        tenant=contract.tenant, start_date=start, end_date=start + (contract.end_date - contract.start_date), renewed_from=contract,
        **{name: getattr(contract, name) for name in ('unit', 'account', 'contact', 'opportunity', 'title', 'equipment', 'value',
                                                      'visits_per_year', 'sla_hours', 'owner', 'engineer')})
    create_contract(renewed, actor=actor)
    contract.status = AMCContract.RENEWED
    contract.save()
    return renewed


def renewal_run(tenant, today=None):
    """60, 30 and 7 days before the end tell the owner once each; past the end the contract expires."""
    today = today or timezone.localdate()
    alerted = expired = 0
    for contract in AMCContract.objects.filter(tenant=tenant, status=AMCContract.ACTIVE, is_trashed=False,
                                               end_date__lte=today + timedelta(days=max(RENEWAL_DAYS))) \
            .select_related('owner__user', 'owner__reporting_manager__user', 'account'):
        left = (contract.end_date - today).days
        if left < 0:
            expired += AMCContract.objects.filter(pk=contract.pk, status=AMCContract.ACTIVE).update(status=AMCContract.EXPIRED)
            AuditService.log_event(action='expired', instance=contract, before={'status': 'active'}, after={'status': 'expired'})
            notify('crm_service', [contract.owner], f'{contract.number} has ended', contract.account.name, contract.get_absolute_url())
            continue
        due = [days for days in RENEWAL_DAYS if left <= days and days not in contract.renewal_alerts]
        if due:  # a late first run sends one message, not three
            AMCContract.objects.filter(pk=contract.pk).update(renewal_alerts=sorted({*contract.renewal_alerts, *due}))
            notify('crm_service', [contract.owner], f'{contract.number} ends in {left} days',
                   f'{contract.account.name}: offer the renewal.', contract.get_absolute_url())
            alerted += 1
    return {'alerted': alerted, 'expired': expired}


# --- Tickets -------------------------------------------------------------------------------------

@transaction.atomic
def open_ticket(ticket, *, actor):
    from apps.tenants.app_settings import get_setting
    hours = ticket.contract.sla_hours if ticket.contract else get_setting('crm.ticket_sla_hours', ticket.tenant)
    ticket.number = next_number(ticket.tenant, 'TK')
    ticket.created_by = actor
    ticket.engineer = ticket.engineer or (ticket.contract.engineer if ticket.contract else None)
    ticket.due_at = timezone.now() + timedelta(hours=hours)
    ticket.save()
    log(ticket.account, 'system', f'{ticket.number} opened: {ticket.title}', actor=actor, body=ticket.description)
    notify('crm_service', [ticket.engineer], f'{ticket.number}: {ticket.title}', ticket.account.name, ticket.get_absolute_url(),
           skip_user=actor)
    return ticket


@transaction.atomic
def update_ticket(ticket, *, actor, status, resolution=''):
    before = ServiceTicket.objects.select_for_update().get(pk=ticket.pk)
    if status not in dict(ServiceTicket.STATUSES):
        raise ValidationError('Choose a status from the list.')
    if status in ('resolved', 'closed') and not (resolution.strip() or before.resolution):
        raise ValidationError('Write how it was solved.')
    ticket.status = status
    ticket.resolution = resolution.strip() or before.resolution
    ticket.resolved_at = (before.resolved_at or timezone.now()) if status in ('resolved', 'closed') else None
    ticket.save()
    if before.status != status:
        log(ticket.account, 'system', f'{ticket.number}: {ticket.get_status_display().lower()}', actor=actor, body=resolution)
    return ticket
