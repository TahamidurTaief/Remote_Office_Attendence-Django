from apps.crm.services import jobs

from ._job import JobCommand


class Command(JobCommand):
    help = 'Give leads without an owner to an available sales person. Every 10 minutes.'
    work = staticmethod(jobs.assign_unassigned)
