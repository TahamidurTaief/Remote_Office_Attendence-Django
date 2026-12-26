import threading
from contextlib import contextmanager
from django.db.models.signals import post_save, post_delete
from django.dispatch import receiver
from .models import ProjectTask
from .services import notices

_local = threading.local()


def _get_deferred_set():
    s = getattr(_local, 'deferred_project_ids', None)
    if s is None:
        s = set()
        _local.deferred_project_ids = s
    return s


@contextmanager
def defer_progress_recalc(project):
    """
    Defer per-task project.recalculate_progress() signal calls inside bulk
    operations and recalculate once on clean exit.
    """
    if not project or not getattr(project, 'pk', None):
        yield
        return
    deferred = _get_deferred_set()
    already_deferred = project.pk in deferred
    deferred.add(project.pk)
    worked = False
    if not already_deferred:
        notices.start_bulk(project)
    try:
        yield
        worked = True
    finally:
        if not already_deferred:
            deferred.discard(project.pk)
            notices.end_bulk(project, worked)
            project.recalculate_progress()


@receiver(post_save, sender=ProjectTask)
def update_project_progress_on_save(sender, instance, **kwargs):
    if (
        instance.project_id
        and instance.project_id not in _get_deferred_set()
        and not getattr(instance, '_skip_recalculate', False)
    ):
        instance.project.recalculate_progress()


@receiver(post_delete, sender=ProjectTask)
def update_project_progress_on_delete(sender, instance, **kwargs):
    try:
        if (
            instance.project_id
            and instance.project_id not in _get_deferred_set()
            and not getattr(instance, '_skip_recalculate', False)
        ):
            instance.project.recalculate_progress()
    except Exception:
        pass
