from django.utils import timezone


def parse_optional_progress(raw_value):
    """Parse an optional 0-99 progress_percent value; return None if absent or invalid."""
    if raw_value is None or raw_value == '':
        return None
    try:
        val = int(raw_value)
    except (ValueError, TypeError):
        return None
    if 0 <= val <= 99:
        return val
    return None


def apply_task_status(task, status, actor=None, *, progress_percent=None, save=True, skip_recalculate=False):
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
            task.progress_percent = progress_percent if (progress_percent is not None and 0 <= progress_percent <= 99) else 0
            task.pending_progress_percent = None
            task.pending_employee_note = ''
        elif progress_percent is not None and 0 <= progress_percent <= 99:
            task.progress_percent = progress_percent
        elif status in ('In Progress', 'Delayed') and (task.progress_percent or 0) >= 100:
            task.progress_percent = 99

    if skip_recalculate:
        task._skip_recalculate = True

    if save:
        task.save()

    return task
