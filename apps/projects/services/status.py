from django.db.models import Case, CharField, Count, F, Q, Value, When
from django.utils import timezone


def task_effective_status(task):
    """
    Returns the canonical display/reporting status for a ProjectTask.
    Any incomplete task (excluding Under Review) whose planned_finish is in the past is 'Delayed'.
    """
    if task.status in ('Completed', 'Under Review'):
        return task.status
    if task.planned_finish and task.planned_finish < timezone.localdate():
        return 'Delayed'
    return task.status


def effective_status_expression(today=None):
    """Database-level Case/When expression computing effective_status."""
    if today is None:
        today = timezone.localdate()
    return Case(
        When(status='Completed', then=Value('Completed')),
        When(status='Under Review', then=Value('Under Review')),
        When(planned_finish__lt=today, then=Value('Delayed')),
        default=F('status'),
        output_field=CharField(),
    )


def aggregate_task_counts(queryset):
    """
    Compute effective task status counts at the database level without Python loops.
    Overdue incomplete tasks (planned_finish < today and status not in Completed/Under Review)
    are counted under delayed_count.
    """
    today = timezone.localdate()
    overdue_q = Q(planned_finish__lt=today) & ~Q(status__in=['Completed', 'Under Review'])
    return queryset.aggregate(
        all_count=Count('id'),
        not_started_count=Count('id', filter=Q(status='Not Started') & ~overdue_q),
        in_progress_count=Count('id', filter=Q(status='In Progress') & ~overdue_q),
        under_review_count=Count('id', filter=Q(status='Under Review')),
        delayed_count=Count('id', filter=Q(status='Delayed') | overdue_q),
        completed_count=Count('id', filter=Q(status='Completed')),
    )
