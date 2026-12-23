import logging

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.tenants.models import JobRun, Tenant

logger = logging.getLogger(__name__)
KEEP_RUNS = 200


class JobCommand(BaseCommand):
    """Runs ``work(tenant) -> counts`` for every active company and records the run in Settings."""
    work = None

    def handle(self, *args, **options):
        name, failed = self.__module__.rsplit('.', 1)[-1], []
        for tenant in Tenant.objects.filter(status='active'):
            run = JobRun.objects.create(tenant=tenant, name=name)
            try:
                run.counts, run.ok = type(self).work(tenant), True
            except Exception as error:  # one company must not stop the others
                logger.exception('%s failed for tenant %s', name, tenant.pk)
                run.error = type(error).__name__
                failed.append(tenant.slug)
            run.finished_at = timezone.now()
            run.save()
            old = JobRun.objects.filter(tenant=tenant, name=name).order_by('-pk').values_list('pk', flat=True)[KEEP_RUNS:KEEP_RUNS + 500]
            JobRun.objects.filter(pk__in=list(old)).delete()
            text = ', '.join(f'{key} {value}' for key, value in run.counts.items())
            self.stdout.write(f"{name} [{tenant.slug}]: {text or 'failed'}")
            logger.info('%s tenant=%s ok=%s %s', name, tenant.pk, run.ok, text)
        if failed:
            raise CommandError(f"{name} failed for: {', '.join(failed)}")
