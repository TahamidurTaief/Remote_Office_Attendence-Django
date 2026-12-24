"""The timeline and follow-ups, and what they mean for the lead or deal they belong to."""
from datetime import datetime, time, timedelta

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from apps.tenants.app_settings import get_setting

from ..models import Account, Activity, Contact, FollowUp, Lead, Opportunity

PARENT_FIELD = {Lead: 'lead', Opportunity: 'opportunity', Account: 'account', Contact: 'contact'}


def parent_kwargs(parent):
    field = PARENT_FIELD[type(parent)]
    links = {field: parent}
    # A deal's history is also the customer's history.
    if field in ('opportunity', 'contact') and parent.account_id:
        links['account_id'] = parent.account_id
    return links


@transaction.atomic
def log(parent, kind, summary, *, actor=None, outcome='', body='', happened_at=None):
    """Add one timeline entry and update the bookkeeping of its lead or deal."""
    now = timezone.now()
    happened_at = min(happened_at or now, now)
    activity = Activity.objects.create(
        tenant_id=parent.tenant_id, kind=kind, outcome=outcome if kind == 'call' else '', summary=summary[:300], body=body,
        happened_at=happened_at, actor=actor if getattr(actor, 'is_authenticated', False) else None, **parent_kwargs(parent))
    if kind == 'system' or not isinstance(parent, (Lead, Opportunity)):
        return activity

    changes = {'last_activity_at': happened_at, 'stale_alert_at': None}
    if isinstance(parent, Lead) and kind in Activity.CONTACTING:
        if parent.responded_at is None:
            changes['responded_at'] = happened_at
        if kind == 'call' and outcome in ('no_answer', 'busy'):
            changes['no_answer_count'] = parent.no_answer_count + 1
        else:
            changes['no_answer_count'] = 0
            if parent.status == Lead.NEW and outcome != 'wrong_number':
                changes['status'] = Lead.CONTACTED
    # update(): bookkeeping needs no audit entry, the timeline itself is the record.
    type(parent).objects.filter(pk=parent.pk).update(**changes)
    for name, value in changes.items():
        setattr(parent, name, value)
    return activity


@transaction.atomic
def log_call(parent, outcome, *, actor, employee, note='', followup_at=None):
    """Log a call. An unanswered one plans the next attempt by itself.

    Returns ``(activity, suggest_lost)``.
    """
    label = dict(Activity.OUTCOMES).get(outcome)
    if label is None:
        raise ValidationError('Choose how the call went.')
    activity = log(parent, 'call', f'Call: {label.lower()}', actor=actor, outcome=outcome, body=note)
    suggest_lost = isinstance(parent, Lead) and parent.is_open and \
        parent.no_answer_count >= get_setting('crm.no_answer_limit', parent.tenant)
    if followup_at is None and outcome in ('no_answer', 'busy') and not suggest_lost:
        days = 1 if outcome == 'busy' else get_setting('crm.no_answer_days', parent.tenant)
        followup_at = timezone.localtime() + timedelta(days=days)
    if followup_at:
        plan(parent, 'Call again', followup_at, assignee=parent.owner or employee, actor=actor, replace=True)
    else:
        close_open(parent)
    return activity, suggest_lost


def sync_next(parent):
    """Keep ``next_followup_at`` on the lead or deal equal to its earliest open follow-up."""
    if isinstance(parent, (Lead, Opportunity)):
        due = parent.followups.filter(status=FollowUp.OPEN, is_trashed=False).order_by('due_at').values_list('due_at', flat=True).first()
        type(parent).objects.filter(pk=parent.pk).update(next_followup_at=due)
        parent.next_followup_at = due


@transaction.atomic
def plan(parent, title, due_at, *, assignee, actor=None, replace=False):
    if replace:
        close_open(parent, sync=False)
    followup = FollowUp.objects.create(
        tenant_id=parent.tenant_id, title=title[:200], due_at=due_at, assignee=assignee,
        created_by=actor if getattr(actor, 'is_authenticated', False) else None, **{PARENT_FIELD[type(parent)]: parent})
    sync_next(parent)
    return followup


@transaction.atomic
def set_next(parent, day, *, employee, actor):
    """The next step happens on ``day``: move the earliest open follow-up there, or plan one. The hour is kept."""
    following = parent.followups.filter(status=FollowUp.OPEN, is_trashed=False).order_by('due_at').first()
    hour = timezone.localtime(following.due_at).time() if following else time(10)
    moment = timezone.make_aware(datetime.combine(day, hour))
    if following:
        return postpone(following, moment)
    return plan(parent, getattr(parent, 'next_step', '')[:200] or 'Follow up', moment, assignee=parent.owner or employee, actor=actor)


def close_open(parent, sync=True):
    for followup in parent.followups.filter(status=FollowUp.OPEN, is_trashed=False):
        followup.status, followup.done_at = FollowUp.DONE, timezone.now()
        followup.save()
    if sync:
        sync_next(parent)


@transaction.atomic
def finish(followup, *, actor, note='', cancelled=False):
    followup = FollowUp.objects.select_for_update().get(pk=followup.pk)
    if followup.status != FollowUp.OPEN:
        return followup
    followup.status = FollowUp.CANCELLED if cancelled else FollowUp.DONE
    followup.done_at = timezone.now()
    followup.save()
    if followup.parent and not cancelled:
        log(followup.parent, 'note', f'Done: {followup.title}', actor=actor, body=note)
    if followup.parent:
        sync_next(followup.parent)
    return followup


@transaction.atomic
def reopen(followup):
    """Undo of ``finish``."""
    followup.status, followup.done_at = FollowUp.OPEN, None
    followup.save()
    if followup.parent:
        sync_next(followup.parent)
    return followup


@transaction.atomic
def postpone(followup, due_at):
    followup.due_at, followup.reminded_at = due_at, None
    followup.save()
    if followup.parent:
        sync_next(followup.parent)
    return followup
