from django.core.management.base import BaseCommand

from apps.accounts.permissions import PermissionEngine
from apps.accounts.rbac_models import RolePermission, UserRoleAssignment


class Command(BaseCommand):
    help = (
        "Remove projects.add, projects.edit, and projects.delete permissions from "
        "staff and employee roles so staff cannot create or edit projects."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            '--dry-run',
            action='store_true',
            help='Show how many RolePermission records would be removed without deleting them.',
        )

    def handle(self, *args, **options):
        dry_run = options.get('dry_run', False)
        qs = RolePermission.objects.filter(
            role__code__in=['staff', 'employee'],
            permission__codename__in=['projects.add', 'projects.edit', 'projects.delete'],
        )
        count = qs.count()
        if dry_run:
            self.stdout.write(
                self.style.WARNING(
                    f"[DRY RUN] Would remove {count} RolePermission(s) from staff/employee roles."
                )
            )
            return

        affected_user_ids = list(
            UserRoleAssignment.objects.filter(role__code__in=['staff', 'employee'])
            .values_list('user_id', flat=True)
            .distinct()
        )
        deleted, _ = qs.delete()
        for uid in affected_user_ids:
            PermissionEngine.invalidate_user_cache(uid)
        self.stdout.write(
            self.style.SUCCESS(
                f"Removed {deleted} RolePermission record(s) from staff/employee roles."
            )
        )
