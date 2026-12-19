from django.core.management.base import BaseCommand

from apps.branches.models import OfficeSchedule
from apps.employees.models import Employee

TARGET_POLICY = "Friday, Saturday"


def _branch_works_saturday(working_days):
    return any(str(day).strip().lower() == "saturday" for day in (working_days or []))


class Command(BaseCommand):
    help = (
        "Read-only dry-run listing Employee records whose weekly_holiday_policy is "
        "exactly 'Friday, Saturday' and whose branch OfficeSchedule includes Saturday "
        "as a working day."
    )

    def handle(self, *args, **options):
        sat_branch_ids = [
            sched.branch_id
            for sched in OfficeSchedule.objects.all().only("branch_id", "working_days")
            if _branch_works_saturday(sched.working_days)
        ]

        candidates = list(
            Employee.objects.filter(
                weekly_holiday_policy=TARGET_POLICY,
                branch_id__in=sat_branch_ids,
            )
            .select_related("branch", "branch__schedule")
            .order_by("employee_number", "id")
        )
        skipped_count = (
            Employee.objects.filter(weekly_holiday_policy=TARGET_POLICY)
            .exclude(branch_id__in=sat_branch_ids)
            .count()
        )

        self.stdout.write("[DRY RUN - READ ONLY] No database changes performed.")
        if not candidates:
            self.stdout.write(
                f"No employees found with weekly_holiday_policy={TARGET_POLICY!r} "
                "on a Saturday-working branch."
            )
        else:
            for emp in candidates:
                branch_name = emp.branch.name if emp.branch else "-"
                working_days = emp.branch.schedule.working_days if emp.branch else []
                self.stdout.write(
                    f"Employee#{emp.id} | {emp.employee_number} | {emp.get_full_name()} | "
                    f"branch={branch_name} | working_days={working_days} | "
                    f"weekly_holiday_policy={emp.weekly_holiday_policy!r} -> ''"
                )

        self.stdout.write(
            f"Summary: {len(candidates)} employee(s) would be updated; "
            f"{skipped_count} employee(s) with {TARGET_POLICY!r} skipped "
            "(no Saturday-working branch schedule)."
        )
