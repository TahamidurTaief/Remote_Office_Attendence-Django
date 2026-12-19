from django.utils import timezone


def apply_task_status(task, status, actor=None, *, save=True, skip_recalculate=False):
    """
    Canonical transition helper for ProjectTask status changes.
    Keeps progress_percent, pending submission fields, and completed_at consistent,
    and delegates persistence to task.save() so model-level notifications run.
    """
    task.status = status

    if status == 'Completed':
        task.progress_percent = 100
        task.pending_progress_percent = None
        task.pending_employee_note = ''
        if not task.completed_at:
            task.completed_at = timezone.now()
    else:
        task.completed_at = None
        if status == 'Not Started':
            task.progress_percent = 0
            task.pending_progress_percent = None
            task.pending_employee_note = ''
        elif status in ('In Progress', 'Delayed') and (task.progress_percent or 0) >= 100:
            task.progress_percent = 50

    if skip_recalculate:
        task._skip_recalculate = True

    if save:
        task.save()

    return task
