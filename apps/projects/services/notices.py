"""Tells people about changes to their tasks and projects. The person who made the change is never told."""
import threading
from collections import defaultdict

from django.urls import reverse

from apps.accounts.models import UserPreference
from apps.audit.context import get_current_user

_bulk = threading.local()


def tell(people, kind, title, message, actor, link=lambda person: ''):
    """``people`` are employee profiles. One row for each account that can sign in."""
    from apps.notifications.models import Notification
    told = {person.user_id: person for person in people
            if person.user_id and person.user.is_active and (actor is None or person.user_id != actor.pk)}
    for user_id in UserPreference.muted_user_ids(kind, told) if told else ():
        told.pop(user_id, None)
    Notification.objects.bulk_create([
        Notification(recipient_id=user_id, actor=actor, employee=person, notif_type=kind, title=title[:200], message=message, link=link(person)[:255])
        for user_id, person in told.items()])


def _by(actor):
    return f' by {actor.display_name}' if actor else ''


def project_changed(project, what, actor=None, message='', also=()):
    """Everybody who leads, supervises or works on the project."""
    from django.db.models import Q
    from apps.employees.models import EmployeeProfile
    managers = set(project.project_managers.values_list('pk', flat=True))
    people = EmployeeProfile.objects.filter(is_active=True).filter(
        Q(pk__in=managers) | Q(pk__in=project.site_engineers.values('pk')) | Q(pk__in=project.project_members.values('pk'))
        | Q(pk__in=[person.pk for person in also if person])).select_related('user')
    page = reverse('staff:my_project_detail', args=[project.pk])  # opens for the managers of the project only
    tell(people, 'project_activity', f'{project.name}: {what}', message or f'{what}{_by(actor)}.', actor,
         link=lambda person: page if person.pk in managers else reverse('staff:my_tasks'))


def task_commented(task, actor, text):
    text = text if len(text) <= 200 else f'{text[:199]}…'
    message = f'{actor.display_name}: {text}'
    if task.project:
        project_changed(task.project, f'Comment on "{task.activity}"', actor, message, also=[task.responsible_person])
    elif task.responsible_person:
        tell([task.responsible_person], 'task_updated', f'Comment on "{task.activity}"', message, actor)


def task_assigned(task, actor):
    if task.responsible_person:
        where = f"project '{task.project.name}'" if task.project else 'no project'
        tell([task.responsible_person], 'task_assigned', f'Task Assigned: {task.activity}', f"You have been assigned to task '{task.activity}' ({where}).", actor)


def task_saved(task, before):
    """``before`` is the stored task, or None for a new one. Assignments are announced by the pages that make them."""
    person = task.responsible_person
    if person is None:
        return
    changes = []
    if before is not None and before.responsible_person_id == person.pk:
        if before.status != task.status:
            changes.append(f'Status: {task.status}')
        if (before.planned_start, before.planned_finish) != (task.planned_start, task.planned_finish):
            changes.append(f'Planned: {_day(task.planned_start)} to {_day(task.planned_finish)}')
        if before.activity != task.activity:
            changes.append(f'New name, was "{before.activity}"')
    bulk = getattr(_bulk, 'projects', {}).get(task.project_id)
    if bulk is not None:
        if changes or before is None or before.responsible_person_id != person.pk:
            bulk[person].append(task)
    elif changes and not getattr(task, 'already_told', False):
        actor = get_current_user()
        tell([person], 'task_updated', f'Task Updated: {task.activity}', f"{'. '.join(changes)}{f' ({actor.display_name})' if actor else ''}", actor)


def _day(value):
    return value.strftime('%d/%m/%Y') if hasattr(value, 'strftime') else value or 'open'


def start_bulk(project):
    if not hasattr(_bulk, 'projects'):
        _bulk.projects = {}
    _bulk.projects[project.pk] = defaultdict(list)


def end_bulk(project, worked):
    """One message for each person, however many of their tasks changed."""
    changed = _bulk.projects.pop(project.pk, {})
    for person, tasks in changed.items() if worked else ():
        title = f'Task Updated: {tasks[0].activity}' if len(tasks) == 1 else f'{len(tasks)} of your tasks changed'
        tell([person], 'task_updated', title, f'In project {project.name}.', get_current_user())
