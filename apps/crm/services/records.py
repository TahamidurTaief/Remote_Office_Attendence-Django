"""Deleting and restoring. Everything goes through the shared trash."""
from datetime import timedelta

from django.core.exceptions import ValidationError
from django.utils import timezone

from apps.audit.models import TrashEntry
from apps.audit.services import TrashService

from ..models import AMCContract, Account, AMCVisit, Opportunity, Quotation, SiteSurvey


def blocked_by(record):
    """Why ``record`` cannot be deleted now, or ''."""
    if isinstance(record, Account):
        deals = record.opportunities.filter(is_trashed=False, stage__is_won=False, stage__is_lost=False).count()
        contracts = record.contracts.filter(is_trashed=False, status=AMCContract.ACTIVE).count()
        if deals or contracts:
            return f'{record} still has {deals} open deal(s) and {contracts} active contract(s).'
    if isinstance(record, Opportunity) and record.project_id:
        return f'{record} already became a project.'
    if isinstance(record, Quotation) and record.status in (Quotation.SENT, Quotation.ACCEPTED):
        return f'{record} was sent to a customer. Let it expire or mark it rejected.'
    return ''


def trash(record, *, actor, reason='', request=None):
    problem = blocked_by(record)
    if problem:
        raise ValidationError(problem)
    if isinstance(record, (SiteSurvey, AMCVisit)) and record.schedule_event:
        event, record.schedule_event = record.schedule_event, None
        record.save()
        event.delete()
    entry, _ = TrashService.soft_delete(record, actor=actor, reason=reason, request=request)
    return entry


UNDO_MINUTES = 10


def undo(user, tenant, entry_id):
    """Take back a deletion the same person made just now. Older ones need an administrator."""
    entry = TrashEntry.objects.filter(
        pk=entry_id, module='crm', deleted_by=user, status=TrashEntry.STATUS_ACTIVE,
        deleted_at__gte=timezone.now() - timedelta(minutes=UNDO_MINUTES)).first()
    if entry is None or getattr(entry.content_object, 'tenant_id', None) != tenant.pk:
        raise ValidationError('This can no longer be undone here. An administrator can restore it from the trash.')
    return entry


def restore(entry, *, actor, request=None):
    return TrashService.restore(entry, actor=actor, request=request)
