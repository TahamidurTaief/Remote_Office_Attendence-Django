"""Life of a lead: arrives, may repeat, gets scored, becomes a customer or is closed."""
from datetime import timedelta
from decimal import Decimal

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.tenants.app_settings import get_setting
from apps.tenants.query import for_tenant, locked

from ..models import Account, BusinessUnit, Contact, ContactPhone, Lead, Opportunity
from ..phones import normalize_phone
from .activities import close_open, log, sync_next
from .assignment import assign, auto_assign
from .notify import managers_of, notify


def score_parts(lead):
    """[(reason, points)] - shown to people, so the number is never a mystery."""
    parts = []
    if lead.budget:
        parts.append(('Budget known', 25 if lead.budget >= 500000 else 15))
    if lead.phone:
        parts.append(('Phone number', 10))
    if lead.email:
        parts.append(('Email', 5))
    if lead.company:
        parts.append(('Company named', 10))
    questions = lead.unit.lead_fields
    if questions:
        answered = sum(1 for field in questions if lead.details.get(field['key']) not in (None, ''))
        if answered:
            parts.append(('Requirement answered', round(20 * answered / len(questions))))
    if lead.source and lead.source.code in ('referral', 'tender', 'showroom'):
        parts.append((f'Came through {lead.source.name.lower()}', 10))
    if lead.repeat_count:
        parts.append(('Asked again', 10))
    if lead.status == Lead.QUALIFIED:
        parts.append(('Qualified', 10))
    if lead.priority == 'high':
        parts.append(('High priority', 10))
    return parts


def score(lead):
    return min(100, sum(points for _, points in score_parts(lead)))


def repeats(tenant):
    """Leads that a new enquiry could belong to."""
    since = timezone.now() - timedelta(days=get_setting('crm.duplicate_days', tenant))
    return for_tenant(Lead, tenant).filter(status__in=Lead.OPEN, is_trashed=False, last_enquiry_at__gte=since)


def find_repeat(tenant, unit, phone, email):
    """Open lead of the same person for the same unit inside the merge period."""
    same = Q()
    if phone:
        same |= Q(phone=phone)
    if email:
        same |= Q(email__iexact=email)
    if not same:
        return None
    return (repeats(tenant).filter(same, unit=unit)
            .select_for_update().order_by('-last_enquiry_at').first())


def clean_details(unit, raw):
    """Only the questions of this unit, as short text."""
    raw = raw if isinstance(raw, dict) else {}
    details = {}
    for field in unit.lead_fields:
        value = str(raw.get(field['key'], '') or '').strip()[:300]
        if not value:
            continue
        if field['type'] == 'choice' and value not in field.get('choices', []):
            raise ValidationError({field['key']: f"{field['label']}: choose from the list."})
        if field['type'] == 'number':
            try:
                number = Decimal(value.replace(',', ''))
            except ArithmeticError:
                raise ValidationError({field['key']: f"{field['label']} must be a number."})
            if not number.is_finite() or number < 0:
                raise ValidationError({field['key']: f"{field['label']} must be a positive number."})
            value = f'{number:f}'
        details[field['key']] = value
    return details


@transaction.atomic
def capture(tenant, unit, *, actor=None, owner=None, merge_repeats=True, assign_now=True, **data):
    """Create a lead, or add a repeat enquiry to the open one. Returns ``(lead, created)``."""
    data['phone'] = normalize_phone(data.get('phone')) if data.get('phone') else ''
    data['email'] = (data.get('email') or '').strip().lower()
    if not data['phone'] and not data['email']:
        raise ValidationError('A phone number or an email address is needed.')
    data['details'] = clean_details(unit, data.get('details'))
    tags = data.pop('tags', None)

    # Locking the unit makes two identical enquiries at the same moment queue up instead of both being "new".
    BusinessUnit.objects.select_for_update(no_key=True).get(pk=unit.pk)
    existing = find_repeat(tenant, unit, data['phone'], data['email']) if merge_repeats else None
    if existing:
        return _add_repeat(existing, data, actor), False

    lead = Lead(tenant=tenant, unit=unit, created_by=actor if getattr(actor, 'is_authenticated', False) else None, **data)
    lead.score = score(lead)
    lead.save()
    if tags:
        lead.tags.set(tags)
    log(lead, 'system', f'Lead created from {lead.source.name}' if lead.source else 'Lead created', actor=actor,
        body=lead.requirement)
    if owner:
        lead = assign(lead, owner, actor=actor)
    elif assign_now and auto_assign(lead) is None:
        notify('crm_leads', managers_of(None, tenant), f'Unassigned lead: {lead}', 'Nobody was available to take it.',
               lead.get_absolute_url(), skip_user=actor)
    return lead, True


def _add_repeat(lead, data, actor):
    lead.repeat_count = lead.repeat_count + 1
    lead.last_enquiry_at = timezone.now()
    for name in ('name', 'company', 'phone', 'email', 'city', 'address', 'budget', 'source'):
        if data.get(name) and not getattr(lead, name):
            setattr(lead, name, data[name])
    lead.details = {**data['details'], **lead.details}
    if not lead.requirement:
        lead.requirement = data.get('requirement', '')
    lead.score = score(lead)
    lead.save()
    log(lead, 'system', f'Repeat enquiry \u00d7{lead.repeat_count + 1}', actor=actor, body=data.get('requirement', ''))
    notify('crm_leads', [lead.owner] if lead.owner else managers_of(None, lead.tenant), f'{lead} asked again',
           data.get('requirement', '')[:200], lead.get_absolute_url(), skip_user=actor)
    return lead


@transaction.atomic
def set_status(lead, status, *, actor):
    """Move an open lead between new, contacted and qualified. Closing and converting need more than a choice."""
    lead = Lead.objects.select_for_update(of=('self',)).get(pk=lead.pk)
    if not lead.is_open:
        raise ValidationError('This lead is closed.')
    if status not in Lead.OPEN:
        raise ValidationError('Open the lead to close it or to turn it into a deal.')
    if status == lead.status:
        return lead
    lead.status = status
    if status != Lead.NEW and lead.responded_at is None:
        lead.responded_at = timezone.now()  # somebody spoke to them, even if the call was not logged
    lead.score = score(lead)
    lead.save()
    log(lead, 'system', lead.get_status_display(), actor=actor)
    return lead


@transaction.atomic
def close_lost(lead, reason, *, actor, note=''):
    if reason is None:
        raise ValidationError('Choose why the lead was lost.')
    if not lead.is_open:
        raise ValidationError('This lead is already closed.')
    lead.status, lead.lost_reason = Lead.LOST, reason
    lead.save()
    close_open(lead)
    log(lead, 'system', f'Closed as lost: {reason.name}', actor=actor, body=note)
    return lead


@transaction.atomic
def reopen(lead, *, actor):
    if lead.status != Lead.LOST:
        raise ValidationError('Only a lost lead can be reopened.')
    lead.status, lead.lost_reason, lead.no_answer_count = Lead.CONTACTED, None, 0
    lead.last_activity_at = timezone.now()
    lead.save()
    log(lead, 'system', 'Reopened', actor=actor)
    return lead


def matches(lead):
    """Existing customers this lead may belong to: ``(accounts, contacts)``."""
    same = Q()
    if lead.phone:
        same |= Q(phones__number=lead.phone)
    if lead.email:
        same |= Q(email__iexact=lead.email)
    contacts = list(for_tenant(Contact, lead.tenant).filter(same, is_trashed=False).select_related('account').distinct()[:5]) \
        if same else []
    wanted = Q(pk__in=[contact.account_id for contact in contacts if contact.account_id])
    if lead.company:
        wanted |= Q(name__iexact=lead.company.strip())
    if lead.phone:
        wanted |= Q(phone=lead.phone)
    if lead.email:
        wanted |= Q(email__iexact=lead.email)
    accounts = list(for_tenant(Account, lead.tenant).filter(wanted, is_trashed=False).distinct()[:5])
    return accounts, contacts


@transaction.atomic
def convert(lead, *, actor, account=None, contact=None, deal_name='', amount=None, stage=None):
    """Lead -> customer, contact and deal, all or nothing. A second call returns the first deal."""
    lead = locked(lead)
    if lead.status == Lead.CONVERTED:
        return lead.opportunity
    if not lead.is_open:
        raise ValidationError('Reopen the lead before converting it.')
    for record in (account, contact):
        if record is not None and record.tenant_id != lead.tenant_id:
            raise ValidationError('That customer belongs to another company.')
    user = actor if getattr(actor, 'is_authenticated', False) else None

    if account is None:
        account = contact.account if contact and contact.account else Account.objects.create(
            tenant=lead.tenant, name=lead.company or lead.name, account_type='corporate' if lead.company else 'individual',
            phone=lead.phone, email=lead.email, city=lead.city, address=lead.address, owner=lead.owner, created_by=user)
    if contact is None:
        contact = Contact.objects.create(tenant=lead.tenant, account=account, name=lead.name, email=lead.email, created_by=user,
                                         preferred_channel='whatsapp' if lead.has_whatsapp else 'phone')
    if lead.phone:
        ContactPhone.objects.get_or_create(contact=contact, number=lead.phone, defaults={
            'tenant': lead.tenant, 'is_whatsapp': lead.has_whatsapp, 'is_primary': not contact.phones.exists()})

    stage = stage or lead.unit.stages.filter(is_won=False, is_lost=False).order_by('sort_order').first()
    if stage is None or stage.unit_id != lead.unit_id or stage.is_closed:
        raise ValidationError('Choose an open stage of this business unit.')
    deal = Opportunity.objects.create(
        tenant=lead.tenant, name=(deal_name or f'{account.name} - {lead.unit.name}')[:200], unit=lead.unit, stage=stage,
        probability=stage.probability, account=account, contact=contact, lead=lead, source=lead.source, owner=lead.owner,
        branch=lead.branch, amount=amount if amount is not None else (lead.budget or 0), requirement=lead.requirement,
        details=lead.details, created_by=user)
    deal.tags.set(lead.tags.all())
    lead.followups.filter(status='open').update(lead=None, opportunity=deal)
    lead.attachments.update(opportunity=deal)
    lead.status, lead.converted_at, lead.account, lead.contact = Lead.CONVERTED, timezone.now(), account, contact
    lead.next_followup_at = None
    lead.save()
    log(lead, 'system', f'Converted to deal: {deal.name}', actor=actor)
    log(deal, 'system', 'Created from lead', actor=actor, body=lead.requirement)
    sync_next(deal)
    return deal

