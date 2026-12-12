from dataclasses import dataclass, field
from datetime import date
from typing import Iterable, List, Optional

from django.db.models import Q
from django.utils import timezone

from apps.employees.models import (
    Employee,
    EmployeeBankAccount,
    EmployeeProfile,
    EmployeeStatus,
    EmploymentHistory,
)
from apps.payroll.models import (
    EmployeeSalaryAssignment,
    PaymentMode,
    PayrollPaymentDestination,
)


EXITED_OR_ARCHIVED_STATUSES = {
    EmployeeStatus.RESIGNED,
    EmployeeStatus.TERMINATED,
    EmployeeStatus.RETIRED,
    EmployeeStatus.ARCHIVED,
}

EXITED_STATUS_LABELS = {
    'resigned',
    'terminated',
    'retired',
    'archived',
}


@dataclass
class PayrollReadinessResult:
    employee: Employee
    is_employed_for_period: bool
    is_payroll_ready: bool
    status_label: str
    missing_prerequisites: List[str] = field(default_factory=list)
    reasons: List[str] = field(default_factory=list)


def _resolve_exit_dates_bulk(exited_emp_ids: List[int]) -> dict:
    """
    Bulk-load latest exit/archived effective_date from EmploymentHistory
    for employees in exited/archived statuses.
    """
    if not exited_emp_ids:
        return {}
    exit_dates = {}
    hist_qs = (
        EmploymentHistory.objects.filter(
            employee_id__in=exited_emp_ids,
            field_changed='status',
        )
        .order_by('employee_id', '-effective_date', '-id')
    )
    for h in hist_qs:
        if h.employee_id in exit_dates:
            continue
        new_val = (h.new_value or '').strip().lower()
        if any(lbl in new_val for lbl in EXITED_STATUS_LABELS):
            exit_dates[h.employee_id] = h.effective_date
    return exit_dates


def evaluate_payroll_readiness(
    employees: Iterable[Employee],
    period_start: Optional[date] = None,
    period_end: Optional[date] = None,
    include_draft: bool = False,
) -> List[PayrollReadinessResult]:
    """
    Evaluate payroll readiness for a collection of Employee records in bounded bulk queries.
    - Detects eligible master-only employees (missing EmployeeProfile).
    - Preserves historical employees employed during [period_start, period_end].
    - Distinguishes employment activation from payroll readiness.
    - Never copies or falls back to Employee.basic_salary.
    """
    today = timezone.localdate()
    p_start = period_start or today
    p_end = period_end or today

    emp_list = [e for e in employees if not getattr(e, 'is_trashed', False)]
    if not emp_list:
        return []

    emp_ids = [e.pk for e in emp_list]

    profiles_by_emp = {
        p.master_employee_id: p
        for p in EmployeeProfile.objects.filter(master_employee_id__in=emp_ids)
    }

    assignments_by_emp = {}
    assign_qs = (
        EmployeeSalaryAssignment.objects.filter(
            employee_id__in=emp_ids,
            effective_from__lte=p_end,
        )
        .filter(Q(effective_to__isnull=True) | Q(effective_to__gte=p_start))
        .select_related('salary_structure')
        .order_by('employee_id', '-effective_from', '-id')
    )
    for assign in assign_qs:
        assignments_by_emp.setdefault(assign.employee_id, assign)

    dest_by_emp = {
        d.employee_id: d
        for d in PayrollPaymentDestination.objects.filter(employee_id__in=emp_ids)
    }
    active_bank_emp_ids = set(
        EmployeeBankAccount.objects.filter(
            employee_id__in=emp_ids,
            is_active=True,
        ).values_list('employee_id', flat=True)
    )

    exited_ids = [e.pk for e in emp_list if e.status in EXITED_OR_ARCHIVED_STATUSES]
    exit_dates = _resolve_exit_dates_bulk(exited_ids)

    results = []
    for emp in emp_list:
        profile = profiles_by_emp.get(emp.pk)
        joined_date = emp.joined_date or (profile.joined_date if profile else None)

        missing_prereqs = []
        reasons = []

        # 1. Determine period employment eligibility (preserving historical employees)
        if joined_date is None:
            is_employed = True
            missing_prereqs.append('missing_joining_date')
            reasons.append("Missing joining date (joined_date) on Employee or EmploymentHistory.")
        elif joined_date > p_end:
            results.append(
                PayrollReadinessResult(
                    employee=emp,
                    is_employed_for_period=False,
                    is_payroll_ready=False,
                    status_label='Not employed in period',
                    missing_prerequisites=[],
                    reasons=[f"Joined on {joined_date}, after period end {p_end}."],
                )
            )
            continue
        elif emp.status == EmployeeStatus.DRAFT and not include_draft:
            results.append(
                PayrollReadinessResult(
                    employee=emp,
                    is_employed_for_period=False,
                    is_payroll_ready=False,
                    status_label='Not employed in period',
                    missing_prerequisites=[],
                    reasons=["Employee record is still in Draft status."],
                )
            )
            continue
        elif emp.status in EXITED_OR_ARCHIVED_STATUSES:
            exit_date = exit_dates.get(emp.pk)
            if exit_date is None:
                is_employed = True
                missing_prereqs.append('unresolved_exit_date')
                reasons.append(
                    f"Missing exit effective date in EmploymentHistory for status '{emp.status}'."
                )
            elif exit_date < p_start:
                results.append(
                    PayrollReadinessResult(
                        employee=emp,
                        is_employed_for_period=False,
                        is_payroll_ready=False,
                        status_label='Not employed in period',
                        missing_prerequisites=[],
                        reasons=[f"Exited on {exit_date}, before period start {p_start}."],
                    )
                )
                continue
            else:
                is_employed = True
        else:
            is_employed = True

        # 2. Master/Profile linkage check (detects master-only employees)
        if profile is None:
            missing_prereqs.append('missing_profile')
            reasons.append("Missing linked EmployeeProfile for attendance/leave synchronization.")

        # 3. Effective salary assignment check (never copies Employee.basic_salary)
        assignment = assignments_by_emp.get(emp.pk)
        if assignment is None:
            missing_prereqs.append('missing_salary_assignment')
            reasons.append(
                f"Payroll setup required: no effective EmployeeSalaryAssignment for {p_start} to {p_end}."
            )
        else:
            # 4. Payment destination check for Bank / Split payout modes
            if assignment.payment_mode in (PaymentMode.BANK, PaymentMode.SPLIT):
                has_dest = (
                    emp.pk in dest_by_emp
                    or emp.pk in active_bank_emp_ids
                    or bool((emp.bank_account or '').strip())
                )
                if not has_dest:
                    missing_prereqs.append('missing_payment_destination')
                    reasons.append(
                        f"Missing payment destination for '{assignment.payment_mode}' payout mode."
                    )

        is_ready = is_employed and len(missing_prereqs) == 0
        status_label = 'Ready for payroll' if is_ready else 'Payroll setup required'
        results.append(
            PayrollReadinessResult(
                employee=emp,
                is_employed_for_period=is_employed,
                is_payroll_ready=is_ready,
                status_label=status_label,
                missing_prerequisites=missing_prereqs,
                reasons=reasons,
            )
        )

    return results


def evaluate_employee_payroll_readiness(
    employee: Employee,
    period_start: Optional[date] = None,
    period_end: Optional[date] = None,
    include_draft: bool = False,
) -> Optional[PayrollReadinessResult]:
    if not employee:
        return None
    res = evaluate_payroll_readiness(
        [employee],
        period_start=period_start,
        period_end=period_end,
        include_draft=include_draft,
    )
    return res[0] if res else None
