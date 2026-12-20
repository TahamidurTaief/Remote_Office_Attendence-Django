from django.core.management.base import BaseCommand

from apps.employees.reconciliation import reconcile_all_employee_profiles


class Command(BaseCommand):
    help = "Reconcile unlinked EmployeeProfile records with canonical Employee master records."

    def handle(self, *args, **options):
        count = reconcile_all_employee_profiles()
        self.stdout.write(
            self.style.SUCCESS(f"Reconciled {count} employee profile(s).")
        )
