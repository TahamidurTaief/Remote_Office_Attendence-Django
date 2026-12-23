from apps.crm.services import jobs

from ._job import JobCommand


class Command(JobCommand):
    help = 'Point owners to leads and deals without activity. Daily.'
    work = staticmethod(jobs.stale_leads)
