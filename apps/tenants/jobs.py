"""Scheduled commands leave a trace, so that Settings can show a scheduler that stopped."""
from django.utils import timezone

KEEP_RUNS = 200


def trim_runs(tenant, name):
    from .models import JobRun
    old = JobRun.objects.filter(tenant=tenant, name=name).order_by('-pk').values_list('pk', flat=True)[KEEP_RUNS:KEEP_RUNS + 500]
    JobRun.objects.filter(pk__in=list(old)).delete()


class RecordedJob:
    """For a command that works for all companies at once: ``class Command(RecordedJob, BaseCommand)``. A dry run is not recorded."""

    def execute(self, *args, **options):
        from .models import JobRun, Tenant
        if options.get('dry_run'):
            return super().execute(*args, **options)
        name = self.__module__.rsplit('.', 1)[-1]
        runs = [JobRun.objects.create(tenant=tenant, name=name) for tenant in Tenant.objects.filter(status='active')]
        ok, error = False, ''
        try:
            result = super().execute(*args, **options)
            ok = True
            return result
        except Exception as problem:
            error = type(problem).__name__
            raise
        finally:
            JobRun.objects.filter(pk__in=[run.pk for run in runs]).update(ok=ok, error=error, finished_at=timezone.now())
            for run in runs:
                trim_runs(run.tenant, name)
