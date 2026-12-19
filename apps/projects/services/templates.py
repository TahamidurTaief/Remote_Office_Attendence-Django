from datetime import timedelta

from django.db import transaction
from django.db.models import Max, Q
from django.utils import timezone

from apps.branches.models import Holiday, OfficeSchedule
from apps.projects.models import ProjectTask


def _is_non_working_day(day, working_days_set, holiday_dates):
    if day in holiday_dates:
        return True
    if working_days_set:
        return day.strftime('%A').lower() not in working_days_set
    return False


def _next_working_day(day, working_days_set, holiday_dates):
    for _ in range(30):
        if not _is_non_working_day(day, working_days_set, holiday_dates):
            return day
        day += timedelta(days=1)
    return day


def _add_working_days(start_day, working_days_needed, working_days_set, holiday_dates):
    """Advance `working_days_needed` working days from `start_day`."""
    cur = start_day
    remaining = max(0, working_days_needed)
    steps = 0
    while remaining > 0 and steps < 365:
        cur += timedelta(days=1)
        steps += 1
        if not _is_non_working_day(cur, working_days_set, holiday_dates):
            remaining -= 1
    return cur


def apply_task_template(project, template, *, force=False):
    """
    Append tasks from `template` to `project` inside a single atomic block:
    - Detects duplicate activity names unless force=True.
    - Schedules starting after the last existing task's planned_finish (or project.start_date).
    - Skips branch weekly holidays (OfficeSchedule.working_days) and Holiday dates.
    - Uses bulk_create and calls project.recalculate_progress() once.
    Returns (applied: bool, duplicates: list[str], created_count: int).
    """
    items = list(template.items.all().order_by('order'))
    if not items:
        return True, [], 0

    with transaction.atomic():
        existing_qs = ProjectTask.objects.filter(project=project).select_for_update()
        existing_activities = {
            (a or '').strip().lower()
            for a in existing_qs.values_list('activity', flat=True)
        }
        duplicates = [
            item.activity for item in items
            if (item.activity or '').strip().lower() in existing_activities
        ]
        if duplicates and not force:
            return False, duplicates, 0

        agg = existing_qs.aggregate(
            max_order=Max('order'),
            last_finish=Max('planned_finish'),
        )
        current_order = (agg['max_order'] or 0) + 1
        last_finish = agg['last_finish']

        if last_finish:
            current_start = last_finish + timedelta(days=1)
        else:
            current_start = project.start_date or timezone.localdate()

        working_days_set = None
        holiday_dates = set()
        if project.branch_id:
            schedule = OfficeSchedule.objects.filter(branch_id=project.branch_id).first()
            if schedule and schedule.working_days:
                working_days_set = {w.lower() for w in schedule.working_days}
            holiday_dates = set(
                Holiday.objects.filter(
                    Q(branch_id=project.branch_id) | Q(branch__isnull=True),
                    date__gte=current_start,
                ).values_list('date', flat=True)
            )

        to_create = []
        for item in items:
            current_start = _next_working_day(current_start, working_days_set, holiday_dates)
            duration = item.default_duration_days or 1
            planned_finish = _add_working_days(
                current_start, duration - 1, working_days_set, holiday_dates
            )
            to_create.append(
                ProjectTask(
                    project=project,
                    order=current_order,
                    activity=item.activity,
                    responsible_person=None,
                    planned_start=current_start,
                    planned_finish=planned_finish,
                    duration_days=duration,
                    status='Not Started',
                )
            )
            current_start = planned_finish + timedelta(days=1)
            current_order += 1

        from apps.projects.signals import defer_progress_recalc
        with defer_progress_recalc(project):
            ProjectTask.objects.bulk_create(to_create)
        return True, [], len(to_create)
