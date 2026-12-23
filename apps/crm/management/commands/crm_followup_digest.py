from apps.crm.services import jobs

from ._job import JobCommand


class Command(JobCommand):
    help = 'Remind before each follow-up, and send the morning summary. Every 5 minutes.'
    work = staticmethod(jobs.followup_digest)
