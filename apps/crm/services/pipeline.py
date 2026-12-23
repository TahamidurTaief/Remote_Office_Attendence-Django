"""Moving deals. The rules live here, so the board, the detail page and imports all obey them."""
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import transaction
from django.utils import timezone

from ..models import Opportunity, Quotation
from ..scoping import can
from .activities import close_open, log
from .notify import notify

SENT_STATES = (Quotation.SENT, Quotation.ACCEPTED, Quotation.REJECTED, Quotation.EXPIRED)


def missing_for(deal, stage):
    """What still has to be filled in before ``deal`` may enter ``stage``. Readable names."""
    checks = {
        'amount': lambda: deal.amount and deal.amount > 0,
        'expected_close': lambda: deal.expected_close,
        'contact': lambda: deal.contact_id,
        'next_step': lambda: deal.next_step.strip(),
        'survey': lambda: deal.surveys.filter(status='done', is_trashed=False).exists(),
        'quotation': lambda: deal.quotations.filter(status__in=SENT_STATES, is_trashed=False).exists(),
    }
    labels = dict(stage.REQUIRABLE)
    missing = [labels[name] for name in stage.required_fields if name in checks and not checks[name]()]
    if stage.is_won:
        if not checks['amount']() and labels['amount'] not in missing:
            missing.append(labels['amount'])
        if deal.unit.won_needs_quote and not deal.quotations.filter(status=Quotation.ACCEPTED, is_trashed=False).exists():
            missing.append('Accepted quotation')
    return missing


@transaction.atomic
def move(deal, stage, *, actor, lost_reason=None, lost_note=''):
    """Put ``deal`` into ``stage`` or raise ValidationError saying what is missing."""
    deal = Opportunity.objects.select_for_update(of=('self',)).select_related('stage', 'unit', 'owner').get(pk=deal.pk)
    if stage.unit_id != deal.unit_id:
        raise ValidationError('That stage belongs to another business unit.')
    if stage.pk == deal.stage_id:
        return deal
    before = deal.stage
    if before.is_closed and not can(actor, 'crm.approve'):
        raise PermissionDenied('Only a manager can reopen a closed deal.')
    if stage.is_lost and lost_reason is None:
        raise ValidationError('Choose why the deal was lost.')
    if not stage.is_lost:
        missing = missing_for(deal, stage)
        if missing:
            raise ValidationError(f'"{stage.name}" needs: {", ".join(missing).lower()}.')
    now = timezone.now()
    deal.stage, deal.probability, deal.stage_changed_at = stage, stage.probability, now
    deal.closed_at = now if stage.is_closed else None
    deal.lost_reason = lost_reason if stage.is_lost else None
    deal.lost_note = lost_note[:300] if stage.is_lost else ''
    deal.last_activity_at, deal.stale_alert_at = now, None
    deal.save()
    if stage.is_closed:
        close_open(deal)
    text = f'{before.name} \u2192 {stage.name}'
    if before.is_closed:
        text = f'Reopened: {text}'
    elif stage.is_lost:
        text = f'{text} ({lost_reason.name})'
    log(deal, 'system', text, actor=actor, body=lost_note if stage.is_lost else '')
    if stage.is_won:
        notify('crm_leads', [deal.owner], f'Won: {deal.name}', deal.account.name, deal.get_absolute_url(), skip_user=actor)
    return deal


@transaction.atomic
def create_project(deal, *, actor, project_type, start_date, location=''):
    """Hand a won deal to Projects. Asking twice returns the same project."""
    from apps.projects.models import Project
    deal = Opportunity.objects.select_for_update(of=('self',)).select_related('stage', 'unit', 'account', 'contact').get(pk=deal.pk)
    if deal.project_id:
        return deal.project
    if not deal.stage.is_won:
        raise ValidationError('Only a won deal becomes a project.')
    project = Project.objects.create(
        name=deal.name, client_name=deal.account.name, client_email=(deal.contact.email if deal.contact else '') or deal.account.email or None,
        location=(location or deal.account.address or deal.account.city or 'To be confirmed')[:255], project_type=project_type,
        start_date=start_date)
    deal.project = project
    deal.save()
    log(deal, 'system', f'Project created: {project.name}', actor=actor)
    return project
