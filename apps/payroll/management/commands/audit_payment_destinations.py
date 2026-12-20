from django.core.management.base import BaseCommand
from django.db.models import Q
from django.utils import timezone

from apps.payroll.models import EmployeeSalaryAssignment, PayrollPaymentDestination


def find_destination_assignment_mismatches(employees=None, period_start=None, period_end=None):
    """
    Return list of dicts for employees whose PayrollPaymentDestination.payment_type
    differs from their active EmployeeSalaryAssignment.payment_mode.
    Employees without a destination are not considered mismatches.
    """
    today = timezone.localdate()
    p_start = period_start or today
    p_end = period_end or today

    dest_qs = PayrollPaymentDestination.objects.select_related('employee').filter(
        employee__is_trashed=False,
    )
    if employees is not None:
        dest_qs = dest_qs.filter(employee__in=employees)

    destinations = {d.employee_id: d for d in dest_qs}
    if not destinations:
        return []

    assign_qs = (
        EmployeeSalaryAssignment.objects.filter(
            employee_id__in=list(destinations.keys()),
            effective_from__lte=p_end,
        )
        .filter(Q(effective_to__isnull=True) | Q(effective_to__gte=p_start))
        .select_related('employee')
        .order_by('employee_id', '-effective_from', '-id')
    )

    seen_emp = set()
    mismatches = []
    for assign in assign_qs:
        if assign.employee_id in seen_emp:
            continue
        seen_emp.add(assign.employee_id)
        dest = destinations.get(assign.employee_id)
        if not dest:
            continue
        if (assign.payment_mode or '') != (dest.payment_type or ''):
            mismatches.append({
                'employee': assign.employee,
                'employee_number': assign.employee.employee_number,
                'employee_name': assign.employee.get_full_name(),
                'assignment_mode': assign.payment_mode,
                'destination_type': dest.payment_type,
            })
    mismatches.sort(key=lambda x: x['employee_number'])
    return mismatches


class Command(BaseCommand):
    help = "List employees whose PayrollPaymentDestination payment_type differs from their active salary assignment payment_mode (read-only)."

    def handle(self, *args, **options):
        mismatches = find_destination_assignment_mismatches()
        if not mismatches:
            self.stdout.write("No payment destination/assignment mismatches found.")
            return
        for m in mismatches:
            self.stdout.write(
                f"{m['employee_number']} | {m['employee_name']} | "
                f"assignment={m['assignment_mode']} | destination={m['destination_type']}"
            )
