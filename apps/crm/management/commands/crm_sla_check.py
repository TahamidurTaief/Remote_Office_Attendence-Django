from apps.crm.services import jobs

from ._job import JobCommand


class Command(JobCommand):
    help = 'Tell owner and manager once when the first response to a lead is late. Every 5 minutes.'
    work = staticmethod(jobs.sla_check)
