from django.core.management.base import BaseCommand
from django.db.models import Q

from apps.accounts.rbac_models import UserRoleAssignment
from apps.employees.models import EmployeeProfile


class Command(BaseCommand):
    help = (
        "Set is_project_manager=True for EmployeeProfiles whose user holds the "
        "project_manager role or who are already assigned to any Project.project_managers."
    )

    def handle(self, *args, **options):
        pm_user_ids = list(
            UserRoleAssignment.objects.filter(role__code='project_manager')
            .values_list('user_id', flat=True)
        )
        pm_profile_ids = list(
            EmployeeProfile.objects.filter(is_project_manager=False)
            .filter(
                Q(user_id__in=pm_user_ids)
                | Q(user__role='project_manager')
                | Q(managed_projects__isnull=False)
            )
            .values_list('pk', flat=True)
            .distinct()
        )
        updated = (
            EmployeeProfile.objects.filter(pk__in=pm_profile_ids).update(is_project_manager=True)
            if pm_profile_ids
            else 0
        )

        self.stdout.write(
            self.style.SUCCESS(f"Updated {updated} EmployeeProfile(s) with is_project_manager=True.")
        )
