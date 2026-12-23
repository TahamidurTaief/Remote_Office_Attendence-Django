from apps.crm.services import jobs

from ._job import JobCommand


class Command(JobCommand):
    help = 'Renewal reminders 60, 30 and 7 days before an AMC contract ends; expire ended ones. Daily.'
    work = staticmethod(jobs.amc_renewals)
