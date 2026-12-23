from apps.crm.services import jobs

from ._job import JobCommand


class Command(JobCommand):
    help = 'Warn about and expire quotations by their validity date. Daily.'
    work = staticmethod(jobs.expire_quotations)
