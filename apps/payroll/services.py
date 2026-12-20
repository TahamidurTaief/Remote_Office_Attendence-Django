import logging
import math
from datetime import date as date_type
from decimal import Decimal, ROUND_HALF_UP, ROUND_CEILING, ROUND_FLOOR
from django.core.exceptions import ValidationError
from django.db import models, transaction
from django.utils import timezone
from apps.payroll.models import (
    SalaryComponentType,
    SalaryComponentValueType,
    EmployeeSalaryAssignment,
    PayrollRun,
    EmployeePayrollCalculation,
    PayrollRunStatus,
    PaymentMode,
    SalaryStructureComponent,
    ProrationMethod,
    RoundingRule,
    NegativeNetPayPolicy,
)
from apps.employees.models import Employee

logger = logging.getLogger(__name__)

class PayrollCalculationEngine:
    """
    Pure deterministic calculation engine for payroll computations.
    """

    @staticmethod
    def calculate_employee_payroll(
        gross_salary: Decimal,
        structure_components_list: list,  # List of dicts representing structure component options
        unpaid_absent_days: Decimal = Decimal('0.00'),
        other_deduction: Decimal = Decimal('0.00'),
        ot_hours: Decimal = Decimal('0.00'),
        ot_policy_callback=None,
        payment_mode: str = PaymentMode.BANK,
        bank_limit: Decimal = Decimal('0.00'),
        absence_divisor: int = 30,
        manual_adjustments: list = None,  # List of dicts representing manual adjustments
        proration_factor: Decimal = Decimal('1'),
        rounding_rule: str = RoundingRule.NEAREST_INTEGER,
        negative_net_pay_policy: str = NegativeNetPayPolicy.ZERO_OUT,
        has_mfs_wallet: bool = False,
        late_deduction_days: Decimal = Decimal('0.00'),
    ) -> dict:
        """
        Calculates all payroll values deterministically.
        `structure_components_list` should contain dicts with keys:
            - 'code': str
            - 'name': str
            - 'type': 'earning' | 'deduction'
            - 'value_type': 'percentage' | 'fixed'
            - 'value': Decimal
            - 'is_pf': bool
        """
        # Ensure Decimal input types
        gross_salary = Decimal(str(gross_salary))
        unpaid_absent_days = Decimal(str(unpaid_absent_days))
        other_deduction = Decimal(str(other_deduction))
        ot_hours = Decimal(str(ot_hours))
        bank_limit = Decimal(str(bank_limit))
        proration_factor = Decimal(str(proration_factor))
        if manual_adjustments is None:
            manual_adjustments = []

        if rounding_rule not in (
            RoundingRule.NEAREST_INTEGER,
            RoundingRule.ROUND_UP,
            RoundingRule.ROUND_DOWN,
            RoundingRule.TWO_DECIMAL,
        ):
            raise ValidationError(f"Unsupported rounding_rule '{rounding_rule}'.")

        if negative_net_pay_policy not in (
            NegativeNetPayPolicy.ZERO_OUT,
            NegativeNetPayPolicy.PREVENT_FINALIZE,
            NegativeNetPayPolicy.ALLOW_NEGATIVE,
        ):
            raise ValidationError(f"Unsupported negative_net_pay_policy '{negative_net_pay_policy}'.")

        if proration_factor < Decimal('1'):
            effective_gross = (gross_salary * proration_factor).quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP)
        else:
            effective_gross = gross_salary

        # Find Basic component amount first if it exists
        basic_amount = Decimal('0.00')
        for comp in structure_components_list:
            if comp['code'].upper() == 'BASIC':
                comp_value = Decimal(str(comp['value']))
                if comp['value_type'] == SalaryComponentValueType.PERCENTAGE:
                    basic_amount = (comp_value / Decimal('100.00')) * effective_gross
                else:
                    basic_amount = (comp_value * proration_factor) if proration_factor < Decimal('1') else comp_value
                basic_amount = basic_amount.quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP)
                break

        components_breakdown = []
        total_earnings = Decimal('0.00')
        total_deductions = Decimal('0.00')

        # 1. Process structured components (Earnings and Deductions)
        for comp in structure_components_list:
            comp_value = Decimal(str(comp['value']))
            if comp.get('is_pf', False):
                if comp['value_type'] == SalaryComponentValueType.PERCENTAGE:
                    amount = (comp_value / Decimal('100.00')) * basic_amount
                else:
                    amount = (comp_value * proration_factor) if proration_factor < Decimal('1') else comp_value
            elif comp['value_type'] == SalaryComponentValueType.PERCENTAGE:
                amount = (comp_value / Decimal('100.00')) * effective_gross
            else:
                amount = (comp_value * proration_factor) if proration_factor < Decimal('1') else comp_value
            
            # Keep precision high for intermediate calculations, round to 4 decimal places
            amount = amount.quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP)
            
            comp_snapshot = {
                'code': comp['code'],
                'name': comp['name'],
                'type': comp['type'],
                'value_type': comp['value_type'],
                'value': str(comp_value),
                'amount': str(amount),
                'is_pf': comp.get('is_pf', False),
                'is_adjustment': False
            }
            components_breakdown.append(comp_snapshot)

            if comp['type'] == SalaryComponentType.EARNING:
                total_earnings += amount
            elif comp['type'] == SalaryComponentType.DEDUCTION:
                total_deductions += amount

        # 1b. Process manual adjustments (Earnings and Deductions) exactly once
        for adj in manual_adjustments:
            adj_amount = Decimal(str(adj['amount'])).quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP)
            adj_snapshot = {
                'code': adj['component_code'],
                'name': adj['component_name'],
                'type': adj['type'],
                'value_type': 'fixed',
                'value': str(adj_amount),
                'amount': str(adj_amount),
                'is_pf': False,
                'is_adjustment': True,
                'reason': adj.get('reason', '')
            }
            components_breakdown.append(adj_snapshot)
            if adj['type'] == SalaryComponentType.EARNING:
                total_earnings += adj_amount
            elif adj['type'] == SalaryComponentType.DEDUCTION:
                total_deductions += adj_amount

        return PayrollCalculationEngine._finalize_payroll_totals(
            gross_salary=gross_salary,
            components_breakdown=components_breakdown,
            total_earnings=total_earnings,
            total_deductions=total_deductions,
            unpaid_absent_days=unpaid_absent_days,
            other_deduction=other_deduction,
            ot_hours=ot_hours,
            ot_policy_callback=ot_policy_callback,
            payment_mode=payment_mode,
            bank_limit=bank_limit,
            absence_divisor=absence_divisor,
            rounding_rule=rounding_rule,
            negative_net_pay_policy=negative_net_pay_policy,
            has_mfs_wallet=has_mfs_wallet,
            late_deduction_days=late_deduction_days,
        )

    @staticmethod
    def _finalize_payroll_totals(
        gross_salary: Decimal,
        components_breakdown: list,
        total_earnings: Decimal,
        total_deductions: Decimal,
        unpaid_absent_days: Decimal,
        other_deduction: Decimal,
        ot_hours: Decimal,
        ot_policy_callback,
        payment_mode: str,
        bank_limit: Decimal,
        absence_divisor: int,
        rounding_rule: str,
        negative_net_pay_policy: str,
        has_mfs_wallet: bool = False,
        late_deduction_days: Decimal = Decimal('0.00'),
    ) -> dict:
        # 2. Absence Deduction: Gross / Divisor * unpaid_absent_days
        absence_divisor_val = max(int(absence_divisor or 30), 1)
        absence_divisor_dec = Decimal(str(absence_divisor_val))
        if unpaid_absent_days > Decimal('0.00'):
            absence_deduction = (gross_salary / absence_divisor_dec) * unpaid_absent_days
            absence_deduction = absence_deduction.quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP)
        else:
            absence_deduction = Decimal('0.0000')

        # 2b. Late Arrival Deduction: Gross / Divisor * late_deduction_days
        late_deduction_days_dec = Decimal(str(late_deduction_days or Decimal('0.00'))).quantize(
            Decimal('0.01'), rounding=ROUND_HALF_UP
        )
        if late_deduction_days_dec > Decimal('0.00'):
            late_deduction = (gross_salary / absence_divisor_dec) * late_deduction_days_dec
            late_deduction = late_deduction.quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP)
        else:
            late_deduction = Decimal('0.0000')

        # 3. OT Amount using the callback, if provided
        if ot_policy_callback and ot_hours > Decimal('0.00'):
            ot_amount = Decimal(str(ot_policy_callback(gross_salary, ot_hours)))
            ot_amount = ot_amount.quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP)
        else:
            ot_amount = Decimal('0.0000')

        # 4. Total calculation
        total_earnings += ot_amount
        total_deductions += absence_deduction + late_deduction + other_deduction

        net_payable_raw = total_earnings - total_deductions
        if rounding_rule == RoundingRule.TWO_DECIMAL:
            net_payable = net_payable_raw.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        elif rounding_rule == RoundingRule.ROUND_UP:
            net_payable = net_payable_raw.quantize(Decimal('1'), rounding=ROUND_CEILING)
        elif rounding_rule == RoundingRule.ROUND_DOWN:
            net_payable = net_payable_raw.quantize(Decimal('1'), rounding=ROUND_FLOOR)
        else:
            net_payable = net_payable_raw.quantize(Decimal('1'), rounding=ROUND_HALF_UP)

        carry_forward_amount = Decimal('0.00')
        if net_payable < Decimal('0.00') and negative_net_pay_policy == NegativeNetPayPolicy.ZERO_OUT:
            carry_forward_amount = abs(net_payable)
            net_payable = Decimal('0.00')

        # 5. Disbursement payment mode split (bank / mfs / cash)
        bank_payable = Decimal('0.00')
        mfs_payable = Decimal('0.00')
        cash_payable = Decimal('0.00')

        if net_payable <= Decimal('0.00'):
            pass
        elif payment_mode == 'mfs':
            mfs_payable = net_payable
        elif payment_mode == PaymentMode.BANK:
            bank_payable = net_payable
        elif payment_mode == PaymentMode.CASH:
            cash_payable = net_payable
        elif payment_mode == PaymentMode.SPLIT:
            bank_payable = min(net_payable, bank_limit)
            remainder = net_payable - bank_payable
            if has_mfs_wallet:
                mfs_payable = remainder
            else:
                cash_payable = remainder
        else:
            cash_payable = net_payable

        return {
            'gross_salary': gross_salary,
            'payment_mode': payment_mode,
            'bank_limit': bank_limit,
            'unpaid_absent_days': unpaid_absent_days,
            'absence_deduction': absence_deduction.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP),
            'late_deduction_days': late_deduction_days_dec,
            'late_deduction': late_deduction.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP),
            'other_deduction': other_deduction.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP),
            'ot_hours': ot_hours,
            'ot_amount': ot_amount.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP),
            'total_earnings': total_earnings.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP),
            'total_deductions': total_deductions.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP),
            'net_payable': net_payable,
            'carry_forward_amount': carry_forward_amount.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP),
            'bank_payable': bank_payable,
            'mfs_payable': mfs_payable,
            'cash_payable': cash_payable,
            'components': components_breakdown
        }

    @staticmethod
    def calculate_segmented_payroll(
        segment_inputs: list,  # List of dicts: {'gross': Decimal, 'days': int, 'components': list}
        total_period_days: int,
        unpaid_absent_days: Decimal = Decimal('0.00'),
        other_deduction: Decimal = Decimal('0.00'),
        ot_hours: Decimal = Decimal('0.00'),
        ot_policy_callback=None,
        payment_mode: str = PaymentMode.BANK,
        bank_limit: Decimal = Decimal('0.00'),
        absence_divisor: int = 30,
        manual_adjustments: list = None,
        rounding_rule: str = RoundingRule.NEAREST_INTEGER,
        negative_net_pay_policy: str = NegativeNetPayPolicy.ZERO_OUT,
        has_mfs_wallet: bool = False,
        late_deduction_days: Decimal = Decimal('0.00'),
    ) -> dict:
        """
        Calculates payroll across multiple salary assignment segments in a single period.
        Each segment contributes (segment_gross * segment_days / total_period_days) using
        that segment's own salary structure components.
        """
        if manual_adjustments is None:
            manual_adjustments = []
        period_days_dec = Decimal(str(max(int(total_period_days or 1), 1)))
        total_covered_days = sum(int(s['days']) for s in segment_inputs) or 1

        # Simple version chosen: weighted average gross across covered segment days
        # is used for absence deduction and OT rate.
        weighted_avg_gross = (
            sum(Decimal(str(s['gross'])) * Decimal(str(s['days'])) for s in segment_inputs)
            / Decimal(str(total_covered_days))
        ).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

        aggregated = {}
        total_earnings = Decimal('0.00')
        total_deductions = Decimal('0.00')

        for seg in segment_inputs:
            seg_gross = Decimal(str(seg['gross']))
            seg_factor = Decimal(str(seg['days'])) / period_days_dec
            seg_res = PayrollCalculationEngine.calculate_employee_payroll(
                gross_salary=seg_gross,
                structure_components_list=seg['components'],
                unpaid_absent_days=Decimal('0.00'),
                other_deduction=Decimal('0.00'),
                ot_hours=Decimal('0.00'),
                ot_policy_callback=None,
                payment_mode=payment_mode,
                bank_limit=bank_limit,
                absence_divisor=absence_divisor,
                manual_adjustments=[],
                proration_factor=seg_factor,
                rounding_rule=RoundingRule.TWO_DECIMAL,
                negative_net_pay_policy=NegativeNetPayPolicy.ALLOW_NEGATIVE,
            )
            for comp in seg_res['components']:
                comp_amt = Decimal(str(comp['amount']))
                if comp['type'] == SalaryComponentType.EARNING:
                    total_earnings += comp_amt
                elif comp['type'] == SalaryComponentType.DEDUCTION:
                    total_deductions += comp_amt
                agg_key = (comp['code'], comp['name'], comp['type'])
                if agg_key not in aggregated:
                    aggregated[agg_key] = dict(comp)
                else:
                    prev_amt = Decimal(str(aggregated[agg_key]['amount']))
                    aggregated[agg_key]['amount'] = str((prev_amt + comp_amt).quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP))

        components_breakdown = list(aggregated.values())

        for adj in manual_adjustments:
            adj_amount = Decimal(str(adj['amount'])).quantize(Decimal('0.0001'), rounding=ROUND_HALF_UP)
            components_breakdown.append({
                'code': adj['component_code'],
                'name': adj['component_name'],
                'type': adj['type'],
                'value_type': 'fixed',
                'value': str(adj_amount),
                'amount': str(adj_amount),
                'is_pf': False,
                'is_adjustment': True,
                'reason': adj.get('reason', '')
            })
            if adj['type'] == SalaryComponentType.EARNING:
                total_earnings += adj_amount
            elif adj['type'] == SalaryComponentType.DEDUCTION:
                total_deductions += adj_amount

        return PayrollCalculationEngine._finalize_payroll_totals(
            gross_salary=weighted_avg_gross,
            components_breakdown=components_breakdown,
            total_earnings=total_earnings,
            total_deductions=total_deductions,
            unpaid_absent_days=Decimal(str(unpaid_absent_days)),
            other_deduction=Decimal(str(other_deduction)),
            ot_hours=Decimal(str(ot_hours)),
            ot_policy_callback=ot_policy_callback,
            payment_mode=payment_mode,
            bank_limit=Decimal(str(bank_limit)),
            absence_divisor=absence_divisor,
            rounding_rule=rounding_rule,
            negative_net_pay_policy=negative_net_pay_policy,
            has_mfs_wallet=has_mfs_wallet,
            late_deduction_days=late_deduction_days,
        )

class PayrollService:
    """
    Service Layer to manage PayrollRuns, salary structure snapshotting, and calculation persistence.
    """

    @classmethod
    def get_active_assignment(cls, employee: Employee, date_val) -> EmployeeSalaryAssignment:
        """
        Gets the active salary assignment for an employee on a given date.
        """
        assignment = EmployeeSalaryAssignment.objects.filter(
            employee=employee,
            effective_from__lte=date_val
        ).filter(
            models.Q(effective_to__isnull=True) | models.Q(effective_to__gte=date_val)
        ).order_by('-effective_from', '-id').first()
        return assignment

    @classmethod
    def get_overlapping_assignments(cls, employee: Employee, period_start, period_end) -> list:
        """
        Returns all salary assignments overlapping [period_start, period_end], ordered chronologically.
        Raises ValidationError if any two assignments overlap each other.
        """
        assignments = list(
            EmployeeSalaryAssignment.objects.filter(
                employee=employee,
                effective_from__lte=period_end,
            )
            .filter(models.Q(effective_to__isnull=True) | models.Q(effective_to__gte=period_start))
            .select_related('salary_structure')
            .order_by('effective_from', 'id')
        )
        for idx in range(1, len(assignments)):
            prev = assignments[idx - 1]
            curr = assignments[idx]
            prev_end = prev.effective_to or period_end
            if curr.effective_from <= prev_end:
                raise ValidationError(
                    f"Overlapping salary assignments detected for employee {employee.employee_number}."
                )
        return assignments

    @classmethod
    @transaction.atomic
    def save_salary_assignment(
        cls,
        employee: Employee,
        salary_structure,
        gross_salary,
        effective_from,
        effective_to=None,
        payment_mode: str = PaymentMode.BANK,
        bank_limit=Decimal('0.00'),
        instance: EmployeeSalaryAssignment = None,
    ) -> EmployeeSalaryAssignment:
        """
        Validate and persist an EmployeeSalaryAssignment while serializing
        competing writes for the same employee via SELECT FOR UPDATE on Employee.
        """
        locked_employee = Employee.objects.select_for_update().get(pk=employee.pk)

        if instance is None:
            assign = EmployeeSalaryAssignment(
                employee=locked_employee,
                salary_structure=salary_structure,
                gross_salary=gross_salary,
                effective_from=effective_from,
                effective_to=effective_to,
                payment_mode=payment_mode,
                bank_limit=bank_limit,
            )
        else:
            assign = EmployeeSalaryAssignment.objects.select_for_update().get(pk=instance.pk)
            assign.employee = locked_employee
            assign.salary_structure = salary_structure
            assign.gross_salary = gross_salary
            assign.effective_from = effective_from
            assign.effective_to = effective_to
            assign.payment_mode = payment_mode
            assign.bank_limit = bank_limit

        assign.full_clean()
        assign.save()
        return assign

    @classmethod
    def resolve_policy_from_snapshot(cls, payroll_run: PayrollRun, calc: EmployeePayrollCalculation):
        """
        Resolve (absence_divisor, ot_multiplier) strictly from stored calculation/run snapshots.
        Never reads current live configuration when a historical snapshot is expected.
        Raises ValidationError if required policy evidence is unavailable.
        """
        calc_snap = calc.structure_snapshot if isinstance(calc.structure_snapshot, dict) else {}
        policy_snap = calc_snap.get('policy_snapshot') if isinstance(calc_snap.get('policy_snapshot'), dict) else None
        run_snap = payroll_run.configuration_snapshot if isinstance(payroll_run.configuration_snapshot, dict) else {}

        absence_divisor = None
        ot_multiplier = None

        if policy_snap:
            if policy_snap.get('absence_divisor') is not None:
                absence_divisor = int(policy_snap['absence_divisor'])
            if policy_snap.get('ot_multiplier') is not None:
                ot_multiplier = Decimal(str(policy_snap['ot_multiplier']))

        if absence_divisor is None and run_snap:
            basis = run_snap.get('working_day_basis')
            if basis == 'fixed_30':
                absence_divisor = 30
            elif basis == 'calendar_days' and payroll_run.period_start and payroll_run.period_end:
                absence_divisor = (payroll_run.period_end - payroll_run.period_start).days + 1

        if ot_multiplier is None and run_snap and run_snap.get('overtime_multiplier') is not None:
            ot_multiplier = Decimal(str(run_snap['overtime_multiplier']))

        if absence_divisor is None or ot_multiplier is None:
            raise ValidationError(
                "Original payroll policy snapshot is unavailable; cannot safely recalculate adjustment."
            )

        return absence_divisor, ot_multiplier

    @classmethod
    def resolve_run_policies(cls, payroll_run: PayrollRun) -> dict:
        """
        Resolve proration_method, rounding_rule, and negative_net_pay_policy from
        the run's configuration_snapshot (or attached configuration), preserving
        documented defaults only when configuration is absent.
        Fails clearly on unsupported policy values.
        """
        run_snap = payroll_run.configuration_snapshot if isinstance(payroll_run.configuration_snapshot, dict) else {}
        cfg = getattr(payroll_run, 'configuration', None)

        proration_method = run_snap.get('proration_method') or (cfg.proration_method if cfg else None) or ProrationMethod.CALENDAR_DAYS
        rounding_rule = run_snap.get('rounding_rule') or (cfg.rounding_rule if cfg else None) or RoundingRule.NEAREST_INTEGER
        negative_net_pay_policy = (
            run_snap.get('negative_net_pay_policy')
            or (cfg.negative_net_pay_policy if cfg else None)
            or NegativeNetPayPolicy.ZERO_OUT
        )

        if proration_method not in ProrationMethod.values:
            raise ValidationError(f"Unsupported proration_method '{proration_method}'.")
        if rounding_rule not in RoundingRule.values:
            raise ValidationError(f"Unsupported rounding_rule '{rounding_rule}'.")
        if negative_net_pay_policy not in NegativeNetPayPolicy.values:
            raise ValidationError(f"Unsupported negative_net_pay_policy '{negative_net_pay_policy}'.")

        if 'late_deduction_enabled' in run_snap:
            late_deduction_enabled = bool(run_snap.get('late_deduction_enabled'))
        elif cfg is not None:
            late_deduction_enabled = bool(cfg.late_deduction_enabled)
        else:
            late_deduction_enabled = False

        raw_per = (
            run_snap.get('late_days_per_deduction')
            if 'late_days_per_deduction' in run_snap
            else (cfg.late_days_per_deduction if cfg is not None else 3)
        )
        late_days_per_deduction = max(int(raw_per or 3), 1)

        raw_unit = (
            run_snap.get('late_deduction_days')
            if 'late_deduction_days' in run_snap
            else (cfg.late_deduction_days if cfg is not None else Decimal('1.00'))
        )
        late_deduction_days = max(Decimal(str(raw_unit if raw_unit is not None else '1.00')), Decimal('0.00'))

        return {
            'proration_method': proration_method,
            'rounding_rule': rounding_rule,
            'negative_net_pay_policy': negative_net_pay_policy,
            'late_deduction_enabled': late_deduction_enabled,
            'late_days_per_deduction': late_days_per_deduction,
            'late_deduction_days': late_deduction_days,
        }

    @classmethod
    def compute_proration_factor(
        cls,
        payroll_run: PayrollRun,
        employee: Employee,
        proration_method: str,
        emp_rows: list = None,
        period_dates: list = None,
        schedule=None,
        branch_holidays=None,
        global_holidays=None,
    ) -> Decimal:
        """
        Compute deterministic partial-period proration factor.
        Joining day and exit day are both INCLUSIVE (active_start <= d <= active_end).
        - NONE: always Decimal('1')
        - CALENDAR_DAYS: employed_calendar_days / total_calendar_days
        - WORKING_DAYS: employed_working_days / total_working_days
        """
        if proration_method == ProrationMethod.NONE:
            return Decimal('1')

        p_start = payroll_run.period_start
        p_end = payroll_run.period_end
        if not p_start or not p_end or p_end < p_start:
            raise ValidationError("Invalid payroll period dates for proration calculation.")

        total_calendar_days = (p_end - p_start).days + 1

        if emp_rows is not None:
            employed_dates = [r['date'] for r in emp_rows if r.get('status') != 'not_employed']
            if not employed_dates:
                return Decimal('0')
            if len(employed_dates) >= total_calendar_days:
                return Decimal('1')

            if proration_method == ProrationMethod.CALENDAR_DAYS:
                return Decimal(len(employed_dates)) / Decimal(total_calendar_days)

            if proration_method == ProrationMethod.WORKING_DAYS:
                if schedule is None or period_dates is None:
                    raise ValidationError(
                        "Working-days proration requires attendance schedule and holiday calendar evidence."
                    )
                from apps.admin_panel.analytics_service import is_employee_holiday_optimized
                profile = getattr(employee, 'legacy_profile', None)
                if not profile:
                    raise ValidationError(
                        f"Working-days proration requires employee profile schedule context for {employee.employee_number}."
                    )
                employed_set = set(employed_dates)
                total_working = 0
                employed_working = 0
                for d in period_dates:
                    if not is_employee_holiday_optimized(profile, d, schedule, branch_holidays or {}, global_holidays or set()):
                        total_working += 1
                        if d in employed_set:
                            employed_working += 1
                if total_working <= 0:
                    raise ValidationError("Cannot prorate by working days when the period has zero working days.")
                return Decimal(employed_working) / Decimal(total_working)

            raise ValidationError(f"Unsupported proration_method '{proration_method}'.")

        # Direct run_payroll_for_employee path: use employee.joined_date and EmploymentHistory exit date (inclusive)
        active_start = max(p_start, employee.joined_date) if employee.joined_date else p_start
        active_end = p_end
        if active_start <= p_start and active_end >= p_end:
            return Decimal('1')
        if active_end < active_start:
            return Decimal('0')

        if proration_method == ProrationMethod.CALENDAR_DAYS:
            employed_days = (active_end - active_start).days + 1
            return Decimal(employed_days) / Decimal(total_calendar_days)

        if proration_method == ProrationMethod.WORKING_DAYS:
            raise ValidationError(
                "Working-days proration requires full period attendance/holiday calendar sync; "
                "run sync_payroll_inputs or provide proration_factor explicitly."
            )

        raise ValidationError(f"Unsupported proration_method '{proration_method}'.")

    @classmethod
    def resolve_calculation_basis_from_snapshot(
        cls, payroll_run: PayrollRun, calc: EmployeePayrollCalculation
    ) -> dict:
        """
        Resolve the full historical calculation basis strictly from stored
        calculation/run snapshots. Never reads live employee settings,
        salary assignments, salary structures, or bank destinations.
        Raises ValidationError if any required evidence is missing or ambiguous.
        """
        from decimal import InvalidOperation

        absence_divisor, ot_multiplier = cls.resolve_policy_from_snapshot(payroll_run, calc)

        calc_snap = calc.structure_snapshot
        if not isinstance(calc_snap, dict):
            raise ValidationError(
                "Original structure snapshot is unavailable; cannot safely recalculate adjustment."
            )

        policy_snap = calc_snap.get('policy_snapshot')
        if not isinstance(policy_snap, dict) or 'ot_policy_name' not in policy_snap:
            raise ValidationError(
                "Original overtime policy snapshot is unavailable; cannot safely recalculate adjustment."
            )

        raw_components = calc_snap.get('components')
        if not isinstance(raw_components, list):
            raise ValidationError(
                "Original salary components snapshot is unavailable; cannot safely recalculate adjustment."
            )

        structure_list = []
        for comp in raw_components:
            if not isinstance(comp, dict):
                raise ValidationError("Malformed component entry in calculation snapshot.")
            if comp.get('is_adjustment'):
                continue
            for req_key in ('code', 'name', 'type', 'value_type', 'value'):
                if req_key not in comp:
                    raise ValidationError(
                        f"Incomplete component definition ('{req_key}') in calculation snapshot."
                    )
            try:
                comp_val = Decimal(str(comp['value']))
            except (InvalidOperation, TypeError, ValueError):
                raise ValidationError("Invalid component value in calculation snapshot.")
            structure_list.append({
                'code': comp['code'],
                'name': comp['name'],
                'type': comp['type'],
                'value_type': comp['value_type'],
                'value': comp_val,
                'is_pf': bool(comp.get('is_pf', False)),
            })

        if calc.gross_salary is None:
            raise ValidationError("Original gross salary is unavailable; cannot safely recalculate adjustment.")
        gross_salary = Decimal(str(calc.gross_salary))
        if calc_snap.get('gross_salary') is not None:
            try:
                snap_gross = Decimal(str(calc_snap['gross_salary']))
            except (InvalidOperation, TypeError, ValueError):
                raise ValidationError("Invalid gross salary in calculation snapshot.")
            if snap_gross != gross_salary:
                raise ValidationError("Ambiguous gross salary between calculation record and snapshot.")

        payment_mode = calc.payment_mode
        if payment_mode not in (PaymentMode.BANK, PaymentMode.CASH, PaymentMode.SPLIT):
            raise ValidationError("Invalid payment mode on calculation record.")
        if calc_snap.get('payment_mode') is not None and calc_snap['payment_mode'] != payment_mode:
            raise ValidationError("Ambiguous payment mode between calculation record and snapshot.")

        if calc.bank_limit is None:
            raise ValidationError("Original bank limit is unavailable; cannot safely recalculate adjustment.")
        bank_limit = Decimal(str(calc.bank_limit))
        if calc_snap.get('bank_limit') is not None:
            try:
                snap_bank_limit = Decimal(str(calc_snap['bank_limit']))
            except (InvalidOperation, TypeError, ValueError):
                raise ValidationError("Invalid bank limit in calculation snapshot.")
            if snap_bank_limit != bank_limit:
                raise ValidationError("Ambiguous bank limit between calculation record and snapshot.")

        payment_snapshot = calc.payment_snapshot
        if not isinstance(payment_snapshot, dict) or not payment_snapshot:
            raise ValidationError(
                "Original payment destination snapshot is unavailable; cannot safely recalculate adjustment."
            )

        run_policies = cls.resolve_run_policies(payroll_run)
        proration_method = policy_snap.get('proration_method') or run_policies['proration_method']
        rounding_rule = policy_snap.get('rounding_rule') or run_policies['rounding_rule']
        negative_net_pay_policy = policy_snap.get('negative_net_pay_policy') or run_policies['negative_net_pay_policy']
        try:
            proration_factor = Decimal(str(policy_snap.get('proration_factor', '1')))
        except (InvalidOperation, TypeError, ValueError):
            raise ValidationError("Invalid proration_factor in calculation snapshot.")

        return {
            'absence_divisor': absence_divisor,
            'ot_multiplier': ot_multiplier,
            'ot_policy_name': policy_snap.get('ot_policy_name') or '',
            'gross_salary': gross_salary,
            'structure_list': structure_list,
            'payment_mode': payment_mode,
            'bank_limit': bank_limit,
            'payment_snapshot': dict(payment_snapshot),
            'proration_method': proration_method,
            'proration_factor': proration_factor,
            'employed_days': policy_snap.get('employed_days', calc_snap.get('employed_days')),
            'total_period_days': policy_snap.get('total_period_days', calc_snap.get('total_period_days')),
            'leave_covered_absent_days': calc.leave_covered_absent_days,
            'total_absent_days': calc.total_absent_days,
            'segments': calc.salary_segments,
            'rounding_rule': rounding_rule,
            'negative_net_pay_policy': negative_net_pay_policy,
            'late_deduction_days': calc.late_deduction_days,
            'source_total_late_days': calc.source_total_late_days,
        }

    @classmethod
    @transaction.atomic
    def recalculate_employee_for_adjustment(
        cls,
        payroll_run: PayrollRun,
        employee: Employee,
        calc: EmployeePayrollCalculation,
    ) -> EmployeePayrollCalculation:
        """
        Recalculate a single employee's payroll snapshot after an adjustment change,
        preserving the original gross, components, payment split, destination snapshot,
        overtime policy, proration, rounding, negative-net-pay policy, and synced inputs.
        """
        payroll_run = PayrollRun.objects.select_for_update().get(pk=payroll_run.pk)
        if payroll_run.status in [PayrollRunStatus.APPROVED_LOCKED, PayrollRunStatus.DISBURSED]:
            raise ValidationError("Cannot run or modify payroll calculations for locked or disbursed payroll runs.")
        calc = EmployeePayrollCalculation.objects.select_for_update().get(pk=calc.pk, payroll_run=payroll_run)
        basis = cls.resolve_calculation_basis_from_snapshot(payroll_run, calc)
        return cls.run_payroll_for_employee(
            payroll_run=payroll_run,
            employee=employee,
            unpaid_absent_days=calc.unpaid_absent_days,
            other_deduction=calc.other_deduction,
            ot_hours=calc.ot_hours,
            absence_divisor=basis['absence_divisor'],
            ot_multiplier=basis['ot_multiplier'],
            synced_at=calc.synced_at,
            source_total_present_days=calc.source_total_present_days,
            source_total_approved_leave_days=calc.source_total_approved_leave_days,
            source_total_approved_ot_hours=calc.source_total_approved_ot_hours,
            snapshot_basis=basis,
            proration_factor=basis['proration_factor'],
            proration_method=basis['proration_method'],
            rounding_rule=basis['rounding_rule'],
            negative_net_pay_policy=basis['negative_net_pay_policy'],
            employed_days=basis.get('employed_days'),
            total_period_days=basis.get('total_period_days'),
            leave_covered_absent_days=basis.get('leave_covered_absent_days', Decimal('0.00')),
            total_absent_days=basis.get('total_absent_days'),
            late_deduction_days=basis.get('late_deduction_days', Decimal('0.00')),
            source_total_late_days=basis.get('source_total_late_days', 0),
        )

    @staticmethod
    def _resolve_shift_hours(employee) -> tuple[Decimal, str | None]:
        """
        Return (shift_hours_per_day, warning_or_none) from employee shift or branch schedule.
        Handles overnight shifts (e.g. 22:00-06:00 -> 8.00 hours) and falls back to 8.00
        with a warning when no shift/schedule times are configured.
        """
        from apps.attendance.schedule_utils import parse_shift_times, parse_time_from_string

        s_time = None
        e_time = None
        if getattr(employee, 'shift', None):
            s_time, e_time = parse_shift_times(employee.shift)

        if s_time is None or e_time is None:
            branch = getattr(employee, 'branch', None)
            branch_schedule = None
            if branch is not None:
                try:
                    branch_schedule = branch.schedule
                except Exception:
                    branch_schedule = None
            if branch_schedule is not None:
                bs_start = branch_schedule.office_start_time
                bs_end = branch_schedule.office_end_time
                if isinstance(bs_start, str):
                    bs_start = parse_time_from_string(bs_start)
                if isinstance(bs_end, str):
                    bs_end = parse_time_from_string(bs_end)
                if s_time is None:
                    s_time = bs_start
                if e_time is None:
                    e_time = bs_end

        if s_time is None or e_time is None:
            emp_num = getattr(employee, 'employee_number', str(employee.pk))
            return (
                Decimal('8.00'),
                f"{emp_num}: shift has no times set; falling back to 8.00 hours/day for OT",
            )

        start_mins = s_time.hour * 60 + s_time.minute
        end_mins = e_time.hour * 60 + e_time.minute
        diff_mins = end_mins - start_mins
        if diff_mins <= 0:
            diff_mins += 24 * 60

        shift_hours = (Decimal(str(diff_mins)) / Decimal('60')).quantize(
            Decimal('0.01'), rounding=ROUND_HALF_UP
        )
        return shift_hours, None

    @classmethod
    @transaction.atomic
    def run_payroll_for_employee(
        cls,
        payroll_run: PayrollRun,
        employee: Employee,
        unpaid_absent_days: Decimal = Decimal('0.00'),
        other_deduction: Decimal = Decimal('0.00'),
        ot_hours: Decimal = Decimal('0.00'),
        ot_policy_callback=None,
        absence_divisor: int = 30,
        ot_multiplier: Decimal = None,
        synced_at=None,
        source_total_present_days=Decimal('0.00'),
        source_total_approved_leave_days=Decimal('0.00'),
        source_total_approved_ot_hours=Decimal('0.00'),
        snapshot_basis: dict = None,
        proration_factor: Decimal = None,
        proration_method: str = None,
        rounding_rule: str = None,
        negative_net_pay_policy: str = None,
        employed_days: int = None,
        total_period_days: int = None,
        leave_covered_absent_days: Decimal = Decimal('0.00'),
        total_absent_days: Decimal = None,
        late_deduction_days: Decimal = Decimal('0.00'),
        source_total_late_days: int = 0,
    ) -> EmployeePayrollCalculation:
        """
        Runs payroll for a single employee, snapshots their salary structures, and saves the calculations.
        If payroll run is locked, raises ValidationError.
        If same employee/payroll run is calculated twice, replaces/updates the previous calculation record.
        When snapshot_basis is provided (e.g. adjustment recalculation), preserves the original
        gross salary, component definitions, payment split, destination snapshot, and overtime policy
        without reading live employee settings.
        """
        payroll_run = PayrollRun.objects.select_for_update().get(pk=payroll_run.pk)
        if payroll_run.status in [PayrollRunStatus.APPROVED_LOCKED, PayrollRunStatus.DISBURSED]:
            raise ValidationError("Cannot run or modify payroll calculations for locked or disbursed payroll runs.")

        # Maintain consistent lock order: PayrollRun -> EmployeePayrollCalculation
        EmployeePayrollCalculation.objects.select_for_update().filter(
            payroll_run=payroll_run, employee=employee
        ).first()

        segments_snapshot = []
        segment_inputs = []
        if snapshot_basis is not None:
            gross_salary = snapshot_basis['gross_salary']
            structure_list = snapshot_basis['structure_list']
            payment_mode = snapshot_basis['payment_mode']
            bank_limit = snapshot_basis['bank_limit']
            ot_policy_name = snapshot_basis['ot_policy_name']
            dest_snapshot = snapshot_basis['payment_snapshot']
            segments_snapshot = snapshot_basis.get('segments') or []
            if isinstance(dest_snapshot, dict) and dest_snapshot.get('payment_type'):
                payment_mode = dest_snapshot['payment_type']
            has_mfs_wallet = bool(
                isinstance(dest_snapshot, dict)
                and (dest_snapshot.get('mfs_provider') or dest_snapshot.get('wallet_number_last4'))
            )
            payment_mode_warning = None
        else:
            # Find all salary assignments overlapping [period_start, period_end]
            assignments = cls.get_overlapping_assignments(employee, payroll_run.period_start, payroll_run.period_end)
            if not assignments:
                raise ValidationError(f"No active salary assignment found for employee {employee.employee_number} on {payroll_run.period_end}")

            # Ensure canonical tenant configuration is snapshot onto payroll run (only if no snapshot exists)
            if not payroll_run.configuration_id and not payroll_run.configuration_snapshot:
                try:
                    from apps.payroll.configuration_service import PayrollConfigurationService
                    from apps.tenants.context import get_current_tenant
                    tenant = getattr(employee, 'tenant', None) or getattr(payroll_run, 'tenant', None) or get_current_tenant()
                    if tenant:
                        cfg = PayrollConfigurationService.get_active_config(tenant, create_if_missing=False)
                        if cfg:
                            PayrollConfigurationService.attach_to_payroll_run(payroll_run, config=cfg)
                except Exception:
                    pass

            p_start = payroll_run.period_start
            p_end = payroll_run.period_end
            for assign in assignments:
                seg_start = max(assign.effective_from, p_start)
                seg_end = min(assign.effective_to, p_end) if assign.effective_to else p_end
                if seg_end < seg_start:
                    continue
                seg_days = (seg_end - seg_start).days + 1
                sc_qs = SalaryStructureComponent.objects.filter(
                    salary_structure=assign.salary_structure
                ).select_related('salary_component')
                seg_comps = [
                    {
                        'code': sc.salary_component.code,
                        'name': sc.salary_component.name,
                        'type': sc.salary_component.type,
                        'value_type': sc.value_type,
                        'value': sc.value,
                        'is_pf': sc.salary_component.is_pf,
                    }
                    for sc in sc_qs
                ]
                segment_inputs.append({
                    'gross': assign.gross_salary,
                    'days': seg_days,
                    'components': seg_comps,
                    'assignment': assign,
                })
                segments_snapshot.append({
                    'from': seg_start.isoformat(),
                    'to': seg_end.isoformat(),
                    'days': seg_days,
                    'gross': str(Decimal(str(assign.gross_salary)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)),
                    'structure': assign.salary_structure.name,
                })

            if not segment_inputs:
                raise ValidationError(f"No active salary assignment found for employee {employee.employee_number} on {payroll_run.period_end}")

            last_assign = segment_inputs[-1]['assignment']
            structure_list = segment_inputs[-1]['components']
            gross_salary = last_assign.gross_salary
            bank_limit = last_assign.bank_limit
            ot_policy_name = employee.overtime_policy

            from apps.payroll.payment_destination_service import PayrollPaymentDestinationService
            dest = PayrollPaymentDestinationService.get_destination(employee)
            dest_snapshot = PayrollPaymentDestinationService.snapshot_destination_for_calculation(employee)

            # Primary source: PayrollPaymentDestination.payment_type;
            # fallback to EmployeeSalaryAssignment.payment_mode only when no destination exists.
            payment_mode_warning = None
            if dest and dest.payment_type:
                payment_mode = dest.payment_type
                has_mfs_wallet = bool(
                    dest.mfs_provider
                    or dest_snapshot.get('mfs_provider')
                    or dest_snapshot.get('wallet_number_last4')
                )
            elif last_assign.payment_mode:
                payment_mode = last_assign.payment_mode
                has_mfs_wallet = bool(
                    dest_snapshot.get('mfs_provider')
                    or dest_snapshot.get('wallet_number_last4')
                )
            else:
                payment_mode = PaymentMode.CASH
                has_mfs_wallet = False
                payment_mode_warning = (
                    f"{employee.employee_number}: no payment destination or assignment payment mode; defaulted to cash"
                )

        run_policies = cls.resolve_run_policies(payroll_run)
        effective_proration_method = proration_method or run_policies['proration_method']
        effective_rounding_rule = rounding_rule or run_policies['rounding_rule']
        effective_negative_policy = negative_net_pay_policy or run_policies['negative_net_pay_policy']

        if proration_factor is not None:
            effective_proration_factor = Decimal(str(proration_factor))
        elif snapshot_basis is not None:
            effective_proration_factor = snapshot_basis['proration_factor']
        else:
            effective_proration_factor = cls.compute_proration_factor(
                payroll_run=payroll_run,
                employee=employee,
                proration_method=effective_proration_method,
            )

        # Fetch manual adjustments for this employee in this payroll run
        from apps.payroll.models import PayrollAdjustment
        adjustments_qs = PayrollAdjustment.objects.filter(
            payroll_run=payroll_run, employee=employee
        ).select_related('component')
        manual_adjustments = []
        for adj in adjustments_qs:
            manual_adjustments.append({
                'component_code': adj.component.code,
                'component_name': adj.component.name,
                'amount': adj.amount,
                'type': adj.type,
                'reason': adj.reason
            })

        # Resolve earlier carry-forward from latest APPROVED_LOCKED or DISBURSED run
        # (never from DRAFT, and only count a carry as consumed when the consuming run is APPROVED_LOCKED or DISBURSED)
        carry_forward_source = None
        if payroll_run.period_start:
            consumed_run_ids = set()
            other_calcs = EmployeePayrollCalculation.objects.filter(
                employee=employee,
                payroll_run__status__in=[PayrollRunStatus.APPROVED_LOCKED, PayrollRunStatus.DISBURSED],
            ).exclude(payroll_run=payroll_run).only('structure_snapshot')
            for oc in other_calcs:
                cf_id = (oc.structure_snapshot or {}).get('carry_forward_from_run_id')
                if cf_id is not None:
                    consumed_run_ids.add(cf_id)

            prev_carry_calc = (
                EmployeePayrollCalculation.objects.filter(
                    employee=employee,
                    payroll_run__period_end__lt=payroll_run.period_start,
                    payroll_run__status__in=[PayrollRunStatus.APPROVED_LOCKED, PayrollRunStatus.DISBURSED],
                    carry_forward_amount__gt=Decimal('0.00'),
                )
                .exclude(payroll_run_id__in=consumed_run_ids)
                .select_related('payroll_run')
                .order_by('-payroll_run__period_end', '-id')
                .first()
            )
            if prev_carry_calc is not None:
                carry_month_label = prev_carry_calc.payroll_run.period_start.strftime('%b %Y')
                carry_amt = Decimal(str(prev_carry_calc.carry_forward_amount))
                carry_forward_source = {
                    'run_id': prev_carry_calc.payroll_run_id,
                    'month': carry_month_label,
                    'amount': carry_amt,
                }
                manual_adjustments.append({
                    'component_code': 'CARRY_FORWARD',
                    'component_name': f"Carry forward from {carry_month_label}",
                    'amount': carry_amt,
                    'type': SalaryComponentType.DEDUCTION,
                    'reason': f"Carry forward from {carry_month_label}",
                })

        # Resolve OT policy callback if None and employee/snapshot has a configured policy
        effective_ot_multiplier = Decimal(str(ot_multiplier)) if ot_multiplier is not None else Decimal('1.50')
        if ot_policy_callback is None:
            ot_policy_norm = (ot_policy_name or '').strip().lower()
            if ot_policy_norm != 'no_ot':
                if ot_policy_norm == 'fixed_300':
                    ot_policy_callback = lambda gross, hours: Decimal('300.00') * hours
                else:
                    shift_hours, _ = cls._resolve_shift_hours(employee)
                    ot_policy_callback = (
                        lambda gross, hours, div=absence_divisor, sh=shift_hours, mult=effective_ot_multiplier:
                        (gross / (Decimal(str(div)) * sh)) * mult * hours
                    )

        period_len = (
            (payroll_run.period_end - payroll_run.period_start).days + 1
            if (payroll_run.period_start and payroll_run.period_end)
            else (total_period_days or 30)
        )
        single_seg_assign = segment_inputs[0]['assignment'] if len(segment_inputs) == 1 else None
        single_seg_explicit_bounds = bool(
            single_seg_assign is not None
            and (
                (single_seg_assign.effective_to is not None and single_seg_assign.effective_to < payroll_run.period_end)
                or (
                    employee.joined_date is not None
                    and single_seg_assign.effective_from > max(payroll_run.period_start, employee.joined_date)
                )
            )
        )
        use_segmented = bool(
            snapshot_basis is None
            and segment_inputs
            and (len(segment_inputs) > 1 or single_seg_explicit_bounds)
        )

        # Calculate using engine
        if use_segmented:
            calc_result = PayrollCalculationEngine.calculate_segmented_payroll(
                segment_inputs=segment_inputs,
                total_period_days=period_len,
                unpaid_absent_days=unpaid_absent_days,
                other_deduction=other_deduction,
                ot_hours=ot_hours,
                ot_policy_callback=ot_policy_callback,
                payment_mode=payment_mode,
                bank_limit=bank_limit,
                absence_divisor=absence_divisor,
                manual_adjustments=manual_adjustments,
                rounding_rule=effective_rounding_rule,
                negative_net_pay_policy=effective_negative_policy,
                has_mfs_wallet=has_mfs_wallet,
                late_deduction_days=late_deduction_days,
            )
        else:
            calc_result = PayrollCalculationEngine.calculate_employee_payroll(
                gross_salary=gross_salary,
                structure_components_list=structure_list,
                unpaid_absent_days=unpaid_absent_days,
                other_deduction=other_deduction,
                ot_hours=ot_hours,
                ot_policy_callback=ot_policy_callback,
                payment_mode=payment_mode,
                bank_limit=bank_limit,
                absence_divisor=absence_divisor,
                manual_adjustments=manual_adjustments,
                proration_factor=effective_proration_factor,
                rounding_rule=effective_rounding_rule,
                negative_net_pay_policy=effective_negative_policy,
                has_mfs_wallet=has_mfs_wallet,
                late_deduction_days=late_deduction_days,
            )

        # Serialize the Decimal values to string to ensure JSON serialization succeeds.
        def serialize_decimals(obj):
            if isinstance(obj, Decimal):
                return str(obj)
            if isinstance(obj, dict):
                return {k: serialize_decimals(v) for k, v in obj.items()}
            if isinstance(obj, list):
                return [serialize_decimals(i) for i in obj]
            return obj

        if total_period_days is None and payroll_run.period_start and payroll_run.period_end:
            total_period_days = (payroll_run.period_end - payroll_run.period_start).days + 1

        if employed_days is None and payroll_run.period_start and payroll_run.period_end:
            active_start = max(payroll_run.period_start, employee.joined_date) if employee.joined_date else payroll_run.period_start
            employed_days = max(0, (payroll_run.period_end - active_start).days + 1)

        serialized_snapshot = serialize_decimals(calc_result)
        leave_covered_dec = Decimal(str(leave_covered_absent_days or Decimal('0.00'))).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        if total_absent_days is None:
            total_absent_dec = (Decimal(str(unpaid_absent_days)) + leave_covered_dec).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        else:
            total_absent_dec = Decimal(str(total_absent_days)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
        serialized_snapshot['leave_covered_absent_days'] = str(leave_covered_dec)
        serialized_snapshot['total_absent_days'] = str(total_absent_dec)
        serialized_snapshot['segments'] = segments_snapshot
        if payment_mode_warning:
            serialized_snapshot['payment_mode_warning'] = payment_mode_warning
        if carry_forward_source is not None:
            serialized_snapshot['carry_forward_from_run_id'] = carry_forward_source['run_id']
            serialized_snapshot['carry_forward_from_month'] = carry_forward_source['month']
            serialized_snapshot['carry_forward_applied_amount'] = str(carry_forward_source['amount'])
        serialized_snapshot['employed_days'] = employed_days
        serialized_snapshot['total_period_days'] = total_period_days
        serialized_snapshot['proration_factor'] = str(effective_proration_factor)
        run_policies_for_snap = cls.resolve_run_policies(payroll_run)
        serialized_snapshot['policy_snapshot'] = {
            'absence_divisor': int(absence_divisor),
            'ot_multiplier': str(effective_ot_multiplier),
            'ot_policy_name': ot_policy_name or '',
            'proration_method': effective_proration_method,
            'proration_factor': str(effective_proration_factor),
            'employed_days': employed_days,
            'total_period_days': total_period_days,
            'rounding_rule': effective_rounding_rule,
            'negative_net_pay_policy': effective_negative_policy,
            'late_deduction_enabled': run_policies_for_snap['late_deduction_enabled'],
            'late_days_per_deduction': run_policies_for_snap['late_days_per_deduction'],
            'late_deduction_days_unit': str(run_policies_for_snap['late_deduction_days']),
        }

        # Save / Update calculation record
        calculation, created = EmployeePayrollCalculation.objects.update_or_create(
            payroll_run=payroll_run,
            employee=employee,
            defaults={
                'gross_salary': calc_result['gross_salary'],
                'payment_mode': calc_result['payment_mode'],
                'bank_limit': calc_result['bank_limit'],
                'unpaid_absent_days': calc_result['unpaid_absent_days'],
                'absence_deduction': calc_result['absence_deduction'],
                'late_deduction_days': calc_result['late_deduction_days'],
                'late_deduction': calc_result['late_deduction'],
                'other_deduction': calc_result['other_deduction'],
                'ot_hours': calc_result['ot_hours'],
                'ot_amount': calc_result['ot_amount'],
                'total_earnings': calc_result['total_earnings'],
                'total_deductions': calc_result['total_deductions'],
                'net_payable': calc_result['net_payable'],
                'carry_forward_amount': calc_result['carry_forward_amount'],
                'bank_payable': calc_result['bank_payable'],
                'mfs_payable': calc_result['mfs_payable'],
                'cash_payable': calc_result['cash_payable'],
                'structure_snapshot': serialized_snapshot,
                'payment_snapshot': dest_snapshot,
                'synced_at': synced_at,
                'source_total_present_days': source_total_present_days,
                'source_total_approved_leave_days': source_total_approved_leave_days,
                'source_total_approved_ot_hours': source_total_approved_ot_hours,
                'source_total_late_days': int(source_total_late_days or 0),
            }
        )

        return calculation

    @classmethod
    @transaction.atomic
    def sync_payroll_inputs(cls, payroll_run: PayrollRun, user=None) -> list:
        """
        Pulls a deterministic snapshot of Attendance, Leave and approved OT
        for the exact inclusive [payroll_run.period_start, payroll_run.period_end] period,
        using bulk queries and authoritative employee-day calculations.
        """
        if user is None:
            raise ValueError("sync requires the acting user")

        payroll_run = PayrollRun.objects.select_for_update().get(pk=payroll_run.pk)
        if payroll_run.status in [PayrollRunStatus.APPROVED_LOCKED, PayrollRunStatus.DISBURSED]:
            raise ValidationError("Cannot run or modify payroll calculations for locked or disbursed payroll runs.")

        if not payroll_run.period_start or not payroll_run.period_end or payroll_run.period_end < payroll_run.period_start:
            raise ValidationError("Invalid payroll run period: period_start and period_end must form a valid inclusive range.")

        from collections import defaultdict
        from datetime import timedelta
        from apps.attendance.models import AttendancePolicy, OvertimeRequest
        from apps.attendance.reporting_service import (
            OptimizedSchedule,
            get_daily_report_data,
            is_employee_holiday_optimized,
        )
        from apps.branches.models import Holiday
        from apps.leave.models import LeaveRequest
        from apps.payroll.models import PayrollPolicy
        from apps.payroll.configuration_service import PayrollConfigurationService
        from apps.tenants.context import get_current_tenant

        p_start = payroll_run.period_start
        p_end = payroll_run.period_end

        # Preflight payroll readiness across all non-trashed employees (including master-only records).
        # Block sync on hard calculation blockers (missing profile, missing/unresolved dates, missing salary assignment);
        # missing_payment_destination is surfaced in readiness warnings without breaking non-destination syncs.
        readiness_summary = cls.check_run_readiness(payroll_run)
        blocking_codes = {
            'missing_profile',
            'missing_joining_date',
            'unresolved_exit_date',
        }
        blocking_incomplete = [
            r for r in readiness_summary['incomplete_employees']
            if set(r.missing_prerequisites) & blocking_codes
        ]
        if blocking_incomplete:
            sample_msgs = [
                f"{r.employee.get_full_name()} ({r.employee.employee_number}): {'; '.join(r.reasons)}"
                for r in blocking_incomplete[:5]
            ]
            extra = (
                f" (+{len(blocking_incomplete) - 5} more)"
                if len(blocking_incomplete) > 5
                else ""
            )
            raise ValidationError(
                "Cannot sync payroll: incomplete payroll prerequisites — "
                + " | ".join(sample_msgs)
                + extra
            )

        # Single authoritative period-scoped attendance/eligibility calculation
        report = get_daily_report_data(start_date=p_start, end_date=p_end)

        rows_by_emp = defaultdict(list)
        for r in report['rows']:
            rows_by_emp[r['employee'].id].append(r)

        profile_ids = [p.id for p in report['employees']]
        if not profile_ids:
            return []

        # Bulk-load approved leaves overlapping [p_start, p_end]
        leave_by_emp_date = {}
        overlapping_leave_keys = set()
        leave_qs = (
            LeaveRequest.objects.filter(
                employee_id__in=profile_ids,
                status='approved',
                start_date__lte=p_end,
                end_date__gte=p_start,
            )
            .select_related('leave_type')
            .order_by('id')
        )
        for lr in leave_qs:
            s_d = max(lr.start_date, p_start)
            e_d = min(lr.end_date, p_end)
            total_req_days = (lr.end_date - lr.start_date).days + 1
            if lr.number_of_days is not None and total_req_days > 0:
                day_weight = Decimal(str(lr.number_of_days)) / Decimal(str(total_req_days))
            else:
                day_weight = Decimal('1.0')
            ded_pct = lr.leave_type.deduction_percent or Decimal('0.00')
            curr_d = s_d
            while curr_d <= e_d:
                key = (lr.employee_id, curr_d)
                if key in leave_by_emp_date:
                    overlapping_leave_keys.add(key)
                else:
                    leave_by_emp_date[key] = (day_weight, ded_pct)
                curr_d += timedelta(days=1)

        # Preflight per-employee: collect employees with bad attendance/leave/eligibility data
        # into `skipped` instead of blocking the entire payroll run.
        from apps.attendance.models import AttendanceAbsentLog, AttendanceCoverageRecord

        yesterday = timezone.localdate() - timedelta(days=1)
        if not AttendanceCoverageRecord.objects.filter(date=yesterday).exists():
            logger.warning(
                "No AttendanceCoverageRecord found for yesterday (%s); reconcile_coverage cron may not be running.",
                yesterday,
            )

        skipped = []
        skipped_master_ids = set()
        for profile in report['employees']:
            if not profile.master_employee:
                continue
            emp_rows = rows_by_emp.get(profile.id, [])
            reason = None
            first_bad_date = None

            for r in emp_rows:
                if r.get('eligibility_unresolved') or r.get('status') == 'eligibility_unresolved':
                    reason = "eligibility unresolved"
                    first_bad_date = r.get('date')
                    break
                if r.get('history_unavailable') or r.get('status') == 'history_unavailable':
                    reason = "history unavailable"
                    first_bad_date = r.get('date')
                    break
                if r.get('checkout_needs_review') or (
                    r.get('needs_review')
                    and not r.get('eligibility_unresolved')
                    and not r.get('history_unavailable')
                    and r.get('status') not in ('eligibility_unresolved', 'history_unavailable')
                ):
                    reason = "checkout needs review"
                    first_bad_date = r.get('date')
                    break
                if r['status'] == 'on_leave' and (profile.id, r['date']) in overlapping_leave_keys:
                    reason = "overlapping leave"
                    first_bad_date = r.get('date')
                    break

            if reason is not None:
                skipped_master_ids.add(profile.master_employee.id)
                date_display = f"{first_bad_date.day} {first_bad_date.strftime('%b')}" if first_bad_date else ""
                summary = f"{reason} – {date_display}" if date_display else reason
                skipped.append({
                    'employee_id': profile.master_employee.id,
                    'employee_number': profile.master_employee.employee_number,
                    'name': profile.full_name,
                    'reason': reason,
                    'first_bad_date': first_bad_date.isoformat() if first_bad_date else None,
                    'first_bad_date_display': date_display,
                    'summary': summary,
                })

        if skipped_master_ids:
            EmployeePayrollCalculation.objects.filter(
                payroll_run=payroll_run,
                employee_id__in=skipped_master_ids,
            ).delete()

        # Surface late-offline reconciliation discrepancies without auto-reversing financial/leave records
        payroll_emp_ids = [
            p.id for p in report['employees']
            if p.master_employee and p.master_employee.id not in skipped_master_ids
        ]
        late_reconciled = set(
            AttendanceCoverageRecord.objects.filter(
                employee_id__in=payroll_emp_ids,
                date__gte=p_start,
                date__lte=p_end,
                coverage_state='reconciled_late_offline',
            ).values_list('employee_id', 'date')
        )
        if late_reconciled:
            absent_logs = set(
                AttendanceAbsentLog.objects.filter(
                    employee_id__in=payroll_emp_ids,
                    date__gte=p_start,
                    date__lte=p_end,
                ).values_list('employee_id', 'date')
            )
            discrepancy_keys = late_reconciled & absent_logs
            if discrepancy_keys:
                raise ValidationError(
                    "Cannot sync payroll: late offline attendance arrived after prior absence deduction "
                    f"for {len(discrepancy_keys)} employee-day(s). Manual reconciliation is required before finalizing payroll."
                )

        # Bulk-load AttendanceAbsentLog entries where leave was deducted so we never double-penalize
        leave_covered_absent_keys = set(
            AttendanceAbsentLog.objects.filter(
                employee_id__in=payroll_emp_ids,
                date__gte=p_start,
                date__lte=p_end,
                leave_type_deducted__isnull=False,
            ).values_list('employee_id', 'date')
        )

        # Bulk-load approved OT minutes in [p_start, p_end]
        ot_by_emp = {
            row['employee_id']: (row['total'] or 0)
            for row in OvertimeRequest.objects.filter(
                employee_id__in=profile_ids,
                status='approved',
                date__gte=p_start,
                date__lte=p_end,
            )
            .values('employee_id')
            .annotate(total=models.Sum('ot_minutes'))
        }

        # Bulk-load policies, attendance policies & holidays for working_days divisor
        all_payroll_policies = list(PayrollPolicy.objects.all())
        payroll_policy_by_branch = {p.branch_id: p for p in all_payroll_policies if p.branch_id is not None}
        global_payroll_policy = next((p for p in all_payroll_policies if p.branch_id is None), None)

        att_policies = list(AttendancePolicy.objects.all())
        att_policies_by_branch = {p.branch_id: p for p in att_policies if p.branch_id is not None}
        global_att_policy = next((p for p in att_policies if p.branch_id is None), None)

        holidays = list(Holiday.objects.filter(date__gte=p_start, date__lte=p_end))
        branch_holidays = defaultdict(set)
        global_holidays = set()
        for h in holidays:
            if h.branch_id:
                branch_holidays[h.branch_id].add(h.date)
            else:
                global_holidays.add(h.date)

        # Resolve PayrollConfiguration once for run/tenant (never overwrite an existing run snapshot)
        default_tenant = getattr(payroll_run, 'tenant', None) or get_current_tenant()
        cfg = payroll_run.configuration
        if not cfg and not payroll_run.configuration_snapshot and default_tenant:
            try:
                cfg = PayrollConfigurationService.get_active_config(default_tenant, create_if_missing=False)
                if cfg and not payroll_run.configuration_id:
                    PayrollConfigurationService.attach_to_payroll_run(payroll_run, config=cfg)
            except Exception:
                cfg = None
        run_snap = payroll_run.configuration_snapshot if isinstance(payroll_run.configuration_snapshot, dict) else {}
        run_policies = cls.resolve_run_policies(payroll_run)

        calculations = []
        gap_warnings = []
        synced_at_now = timezone.now()
        period_dates = []
        curr_d = p_start
        while curr_d <= p_end:
            period_dates.append(curr_d)
            curr_d += timedelta(days=1)

        for profile in report['employees']:
            master_employee = profile.master_employee
            if not master_employee or master_employee.id in skipped_master_ids:
                continue

            emp_rows = rows_by_emp.get(profile.id, [])
            eligible_days = sum(1 for r in emp_rows if r['status'] != 'not_employed')
            if eligible_days == 0:
                continue

            present_days = Decimal(str(sum(1 for r in emp_rows if r['is_present'])))

            total_absent_days = Decimal('0.00')
            leave_covered_absent_days = Decimal('0.00')
            unpaid_absent_only_days = Decimal('0.00')
            for r in emp_rows:
                if r['is_absent']:
                    raw_weight = r.get('absent_weight')
                    if raw_weight is None and isinstance(r.get('day_calc'), dict):
                        raw_weight = r['day_calc'].get('absent_count')
                    day_absent_weight = Decimal(str(raw_weight)) if raw_weight is not None else Decimal('1.00')
                    total_absent_days += day_absent_weight
                    if (profile.id, r['date']) in leave_covered_absent_keys:
                        leave_covered_absent_days += day_absent_weight
                    else:
                        unpaid_absent_only_days += day_absent_weight

            total_absent_days = total_absent_days.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            leave_covered_absent_days = leave_covered_absent_days.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            unpaid_absent_only_days = unpaid_absent_only_days.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

            approved_ot_minutes = ot_by_emp.get(profile.id, 0)
            approved_ot_hours = Decimal(str(approved_ot_minutes)) / Decimal('60.00')

            approved_leave_days = Decimal('0.00')
            leave_deduction_days = Decimal('0.00')
            for r in emp_rows:
                if r['status'] == 'on_leave':
                    info = leave_by_emp_date.get((profile.id, r['date']))
                    day_weight, ded_pct = info if info else (Decimal('1.0'), Decimal('0.00'))
                    approved_leave_days += day_weight
                    leave_deduction_days += (day_weight * ded_pct) / Decimal('100.00')

            approved_leave_days = approved_leave_days.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            deduction_days = (unpaid_absent_only_days + leave_deduction_days).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
            total_absent_with_unpaid_leave = (total_absent_days + leave_deduction_days).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)

            # Count late days from the exact employee-day rows used by attendance reports,
            # excluding holidays and approved-leave days (and corrected sessions already cleared).
            late_days = sum(
                1 for r in emp_rows
                if r.get('is_late')
                and not r.get('has_leave_conflict')
                and not (r.get('day_calc') or {}).get('is_holiday')
                and (profile.id, r['date']) not in leave_by_emp_date
            )
            if run_policies['late_deduction_enabled'] and late_days >= run_policies['late_days_per_deduction']:
                late_units = late_days // run_policies['late_days_per_deduction']
                emp_late_deduction_days = (Decimal(str(late_units)) * run_policies['late_deduction_days']).quantize(
                    Decimal('0.01'), rounding=ROUND_HALF_UP
                )
            else:
                emp_late_deduction_days = Decimal('0.00')

            branch = master_employee.branch if master_employee else profile.branch
            policy = payroll_policy_by_branch.get(branch.id if branch else None, global_payroll_policy)

            if run_snap.get('working_day_basis'):
                divisor_mode = run_snap['working_day_basis']
            elif cfg:
                divisor_mode = cfg.working_day_basis
            else:
                divisor_mode = policy.absence_divisor_mode if policy else 'fixed_30'

            if divisor_mode == 'calendar_days':
                absence_divisor = (p_end - p_start).days + 1
            elif divisor_mode == 'working_days':
                schedule = OptimizedSchedule(profile, att_policies_by_branch, global_att_policy)
                w_days = sum(
                    1 for d in period_dates
                    if not is_employee_holiday_optimized(profile, d, schedule, branch_holidays, global_holidays)
                )
                absence_divisor = max(w_days, 1)
            else:
                absence_divisor = 30

            proration_method = run_policies['proration_method']
            proration_schedule = None
            if proration_method == ProrationMethod.WORKING_DAYS:
                proration_schedule = OptimizedSchedule(profile, att_policies_by_branch, global_att_policy)
            proration_factor = cls.compute_proration_factor(
                payroll_run=payroll_run,
                employee=master_employee,
                proration_method=proration_method,
                emp_rows=emp_rows,
                period_dates=period_dates,
                schedule=proration_schedule,
                branch_holidays=branch_holidays,
                global_holidays=global_holidays,
            )

            if run_snap.get('overtime_multiplier') is not None:
                ot_multiplier = Decimal(str(run_snap['overtime_multiplier']))
            elif cfg:
                ot_multiplier = cfg.overtime_multiplier
            else:
                ot_multiplier = policy.default_ot_multiplier if policy else Decimal('1.50')

            ot_policy_name = master_employee.overtime_policy
            ot_policy_norm = (ot_policy_name or '').strip().lower()
            ot_policy_callback = None
            if ot_policy_norm != 'no_ot':
                if approved_ot_hours > 0 and ot_policy_norm in ('', 'none'):
                    gap_warnings.append(
                        f"{master_employee.employee_number}: approved OT ({approved_ot_hours}h) paid at {ot_multiplier}x because overtime_policy is '{ot_policy_name or 'blank'}'"
                    )
                if ot_policy_norm == 'fixed_300':
                    ot_policy_callback = lambda gross, hours: Decimal('300.00') * hours
                else:
                    shift_hours, shift_warning = cls._resolve_shift_hours(master_employee)
                    if approved_ot_hours > 0 and shift_warning:
                        gap_warnings.append(shift_warning)
                    def default_ot_callback(gross, hours, div=absence_divisor, sh=shift_hours, mult=ot_multiplier):
                        return (gross / (Decimal(str(div)) * sh)) * mult * hours
                    ot_policy_callback = default_ot_callback

            try:
                calc = cls.run_payroll_for_employee(
                    payroll_run=payroll_run,
                    employee=master_employee,
                    unpaid_absent_days=deduction_days,
                    other_deduction=Decimal('0.00'),
                    ot_hours=approved_ot_hours,
                    ot_policy_callback=ot_policy_callback,
                    absence_divisor=absence_divisor,
                    ot_multiplier=ot_multiplier,
                    synced_at=synced_at_now,
                    source_total_present_days=present_days,
                    source_total_approved_leave_days=approved_leave_days,
                    source_total_approved_ot_hours=approved_ot_hours,
                    proration_factor=proration_factor,
                    proration_method=proration_method,
                    rounding_rule=run_policies['rounding_rule'],
                    negative_net_pay_policy=run_policies['negative_net_pay_policy'],
                    employed_days=eligible_days,
                    total_period_days=len(period_dates),
                    leave_covered_absent_days=leave_covered_absent_days,
                    total_absent_days=total_absent_with_unpaid_leave,
                    late_deduction_days=emp_late_deduction_days,
                    source_total_late_days=late_days,
                )
            except ValidationError as exc:
                msg = str(exc.message if hasattr(exc, 'message') else exc)
                if "No active salary assignment" in msg or "Overlapping salary assignments" in msg:
                    reason_text = (
                        "overlapping salary assignments"
                        if "Overlapping salary assignments" in msg
                        else "no salary assignment"
                    )
                    skipped.append({
                        'employee_id': master_employee.id,
                        'employee_number': master_employee.employee_number,
                        'name': profile.full_name,
                        'reason': reason_text,
                        'first_bad_date': None,
                        'first_bad_date_display': "",
                        'summary': reason_text,
                    })
                    EmployeePayrollCalculation.objects.filter(
                        payroll_run=payroll_run,
                        employee_id=master_employee.id,
                    ).delete()
                    continue
                raise
            segs = (calc.structure_snapshot or {}).get('segments') or []
            for idx in range(1, len(segs)):
                prev_to = date_type.fromisoformat(segs[idx - 1]['to']) if isinstance(segs[idx - 1]['to'], str) else segs[idx - 1]['to']
                curr_from = date_type.fromisoformat(segs[idx]['from']) if isinstance(segs[idx]['from'], str) else segs[idx]['from']
                gap_start = prev_to + timedelta(days=1)
                gap_end = curr_from - timedelta(days=1)
                if gap_start <= gap_end:
                    gap_days = (gap_end - gap_start).days + 1
                    gap_warnings.append(
                        f"{master_employee.employee_number}: salary assignment gap {gap_start.strftime('%d %b')}–{gap_end.strftime('%d %b')} ({gap_days} day(s) unpaid)"
                    )
            pm_warning = (calc.structure_snapshot or {}).get('payment_mode_warning')
            if pm_warning:
                gap_warnings.append(pm_warning)
            calculations.append(calc)

        # Remove stale calculations for employees no longer eligible/calculated (DRAFT/REVIEW only)
        calculated_emp_ids = [c.employee_id for c in calculations]
        stale_calcs = list(
            EmployeePayrollCalculation.objects.filter(payroll_run=payroll_run)
            .exclude(employee_id__in=calculated_emp_ids)
            .select_related('employee')
            .order_by('employee__employee_number')
        )
        removed_emp_numbers = [c.employee.employee_number for c in stale_calcs]
        adjustments_for_removed = []
        if stale_calcs:
            from apps.payroll.models import PayrollAdjustment, PayrollWorkflowAudit
            removed_emp_ids = [c.employee_id for c in stale_calcs]
            for adj in (
                PayrollAdjustment.objects.filter(
                    payroll_run=payroll_run,
                    employee_id__in=removed_emp_ids,
                )
                .select_related('employee', 'component')
                .order_by('id')
            ):
                adjustments_for_removed.append(
                    f"{adj.employee.employee_number} ({adj.component.code}: {adj.amount})"
                )

            EmployeePayrollCalculation.objects.filter(pk__in=[c.pk for c in stale_calcs]).delete()

            PayrollWorkflowAudit.objects.create(
                payroll_run=payroll_run,
                from_status=payroll_run.status,
                to_status=payroll_run.status,
                action_by=user,
                note=f"Removed {len(stale_calcs)} stale calculations: {', '.join(removed_emp_numbers)}",
                snapshot_data={
                    'removed_employees': removed_emp_numbers,
                    'adjustments_for_removed_employees': adjustments_for_removed,
                },
            )

        payroll_run.sync_summary = {
            'skipped_employees': skipped,
            'removed_stale_employees': removed_emp_numbers,
            'adjustments_for_removed_employees': adjustments_for_removed,
            'warnings': gap_warnings,
            'last_synced_at': timezone.now().isoformat(),
            'synced_by': user.pk,
        }
        payroll_run.save(update_fields=['sync_summary'])
        payroll_run.skipped_employees = skipped

        return calculations

    @classmethod
    def check_run_readiness(cls, payroll_run: PayrollRun, employees=None) -> dict:
        """
        Evaluate payroll readiness for all eligible/historical employees in a PayrollRun.
        Returns categorized readiness results with actionable reasons.
        """
        from apps.payroll.readiness import evaluate_payroll_readiness

        if employees is None:
            employees = Employee.objects.filter(is_trashed=False).select_related(
                'branch', 'department', 'designation'
            )

        results = evaluate_payroll_readiness(
            employees,
            period_start=payroll_run.period_start,
            period_end=payroll_run.period_end,
        )
        ready = [r for r in results if r.is_payroll_ready]
        incomplete = [r for r in results if r.is_employed_for_period and not r.is_payroll_ready]
        not_employed = [r for r in results if not r.is_employed_for_period]
        return {
            'results': results,
            'ready_employees': ready,
            'incomplete_employees': incomplete,
            'not_employed_employees': not_employed,
        }

    @classmethod
    def get_pending_carry_forwards(cls, payroll_run: PayrollRun) -> list:
        """
        Returns unconsumed carry-forward balances from finalized (APPROVED_LOCKED/DISBURSED)
        runs on or before payroll_run.period_end (e.g. for resigned employees with no next run).
        """
        if not payroll_run.period_end:
            return []

        carry_calcs = list(
            EmployeePayrollCalculation.objects.filter(
                payroll_run__period_end__lte=payroll_run.period_end,
                payroll_run__status__in=[PayrollRunStatus.APPROVED_LOCKED, PayrollRunStatus.DISBURSED],
                carry_forward_amount__gt=Decimal('0.00'),
            )
            .select_related('employee', 'payroll_run')
            .order_by('employee__employee_number', '-payroll_run__period_end', '-id')
        )
        if not carry_calcs:
            return []

        emp_ids = {c.employee_id for c in carry_calcs}
        consumed_by_emp = {}
        for c in EmployeePayrollCalculation.objects.filter(
            employee_id__in=emp_ids,
            payroll_run__status__in=[PayrollRunStatus.APPROVED_LOCKED, PayrollRunStatus.DISBURSED],
        ).only('employee_id', 'structure_snapshot'):
            cf_id = (c.structure_snapshot or {}).get('carry_forward_from_run_id')
            if cf_id is not None:
                consumed_by_emp.setdefault(c.employee_id, set()).add(cf_id)

        pending = []
        seen_emp_run = set()
        for c in carry_calcs:
            if c.payroll_run_id in consumed_by_emp.get(c.employee_id, set()):
                continue
            key = (c.employee_id, c.payroll_run_id)
            if key in seen_emp_run:
                continue
            seen_emp_run.add(key)
            pending.append({
                'employee': c.employee,
                'amount': c.carry_forward_amount,
                'from_run': c.payroll_run,
                'from_month': c.payroll_run.period_start.strftime('%b %Y'),
            })
        return pending

    @staticmethod
    def _build_audit_calculations_snapshot(calcs) -> list:
        return [
            {
                'employee_id': calc.employee_id,
                'employee_number': calc.employee.employee_number,
                'gross_salary': str(calc.gross_salary),
                'net_payable': str(calc.net_payable),
                'total_earnings': str(calc.total_earnings),
                'total_deductions': str(calc.total_deductions),
                'bank_payable': str(calc.bank_payable),
                'cash_payable': str(calc.cash_payable),
                'ot_hours': str(calc.ot_hours),
                'ot_amount': str(calc.ot_amount),
                'unpaid_absent_days': str(calc.unpaid_absent_days),
                'absence_deduction': str(calc.absence_deduction),
                'structure_snapshot': calc.structure_snapshot,
            }
            for calc in calcs
        ]

    @staticmethod
    def _lock_run_calculations(locked_run: PayrollRun) -> list:
        return list(
            EmployeePayrollCalculation.objects.select_for_update()
            .filter(payroll_run=locked_run)
            .select_related('employee')
            .only(
                'id',
                'employee_id',
                'employee__id',
                'employee__employee_number',
                'employee__first_name',
                'employee__last_name',
                'gross_salary',
                'net_payable',
                'total_earnings',
                'total_deductions',
                'bank_payable',
                'cash_payable',
                'ot_hours',
                'ot_amount',
                'unpaid_absent_days',
                'absence_deduction',
                'structure_snapshot',
            )
            .order_by('id')
        )

    @classmethod
    @transaction.atomic
    def transition_payroll_status(cls, payroll_run: PayrollRun, target_status: PayrollRunStatus, user, note: str = '') -> PayrollRun:
        """
        Validates transition and updates status.
        Transitions flow: Draft -> Review <-> Approved/Locked -> Disbursed (Review -> Draft send-back with note).
        """
        locked_run = PayrollRun.objects.select_for_update().get(pk=payroll_run.pk)
        old_status = locked_run.status
        if old_status == target_status:
            if target_status == PayrollRunStatus.APPROVED_LOCKED:
                raise ValidationError("Payroll run is already approved.")
            raise ValidationError(f"Payroll run is already in {locked_run.get_status_display()} status.")

        # Validation logic for allowed flows
        allowed = False
        if old_status == PayrollRunStatus.DRAFT and target_status == PayrollRunStatus.REVIEW:
            allowed = True
        elif old_status == PayrollRunStatus.REVIEW and target_status == PayrollRunStatus.DRAFT:
            if not (note or '').strip():
                raise ValidationError("A note is required when sending a payroll run back to Draft.")
            allowed = True
        elif old_status == PayrollRunStatus.REVIEW and target_status == PayrollRunStatus.APPROVED_LOCKED:
            skipped_employees = (locked_run.sync_summary or {}).get('skipped_employees', [])
            if skipped_employees and not (note or '').strip():
                raise ValidationError(
                    f"Cannot approve payroll run: {len(skipped_employees)} employee(s) were skipped during sync. "
                    "Write an approval note to proceed."
                )
            allowed = True
        elif old_status == PayrollRunStatus.APPROVED_LOCKED and target_status == PayrollRunStatus.DISBURSED:
            allowed = True

        if not allowed:
            raise ValidationError(f"Invalid payroll transition from {old_status} to {target_status}.")

        # Lock calculations in deterministic order before checking policies and capturing audit snapshot
        calcs = cls._lock_run_calculations(locked_run)

        if old_status == PayrollRunStatus.REVIEW and target_status == PayrollRunStatus.APPROVED_LOCKED:
            if not calcs:
                raise ValidationError("Cannot approve payroll run with 0 calculations. Sync first.")

            calc_emp_ids = {c.employee_id for c in calcs}
            skipped_emp_ids = {
                s.get('employee_id')
                for s in ((locked_run.sync_summary or {}).get('skipped_employees', []))
                if s.get('employee_id') is not None
            }
            covered_emp_ids = calc_emp_ids | skipped_emp_ids

            from apps.employees.models import Employee, WORKING_STATUSES
            missing_emps = list(
                Employee.objects.filter(
                    status__in=WORKING_STATUSES,
                    is_suspended=False,
                    is_trashed=False,
                    salary_assignments__effective_from__lte=locked_run.period_end,
                )
                .filter(
                    models.Q(salary_assignments__effective_to__isnull=True)
                    | models.Q(salary_assignments__effective_to__gte=locked_run.period_start)
                )
                .exclude(id__in=covered_emp_ids)
                .distinct()
                .values_list('employee_number', flat=True)[:5]
            )
            if missing_emps:
                raise ValidationError(
                    f"Cannot approve payroll run: working employee(s) with salary assignments have no calculation ({', '.join(missing_emps)}). Sync first."
                )

        if target_status in (PayrollRunStatus.APPROVED_LOCKED, PayrollRunStatus.DISBURSED):
            run_policies = cls.resolve_run_policies(locked_run)
            if run_policies['negative_net_pay_policy'] == NegativeNetPayPolicy.PREVENT_FINALIZE:
                negative_calcs = [c for c in calcs if c.net_payable < Decimal('0.00')]
                if negative_calcs:
                    names = ", ".join(
                        f"{c.employee.get_full_name()} ({c.employee.employee_number})"
                        for c in negative_calcs
                    )
                    raise ValidationError(
                        f"Cannot finalize payroll run: employee(s) have negative net pay under the 'prevent_finalize' policy: {names}."
                    )

        locked_run.status = target_status
        locked_run.save(update_fields=['status', 'updated_at'])
        payroll_run.status = target_status

        # Audit transition
        from apps.payroll.models import PayrollWorkflowAudit

        serialized_calcs = cls._build_audit_calculations_snapshot(calcs)

        PayrollWorkflowAudit.objects.create(
            payroll_run=locked_run,
            from_status=old_status,
            to_status=target_status,
            action_by=user,
            note=note,
            snapshot_data={'calculations': serialized_calcs}
        )

        return locked_run

    @classmethod
    @transaction.atomic
    def reverse_payroll_run(cls, payroll_run: PayrollRun, user, note: str = '') -> PayrollRun:
        """
        Reverses a locked or disbursed payroll run back to Draft, preserving snapshot history.
        Requires authorized admin action.
        """
        from apps.accounts.engine import PermissionEngine
        if not (user.is_superuser or (hasattr(user, 'id') and PermissionEngine.evaluate(user, 'payroll.approve', action_type='approve').allowed)):
            raise ValidationError("Only authorized administrators can reverse payroll runs.")

        locked_run = PayrollRun.objects.select_for_update().get(pk=payroll_run.pk)
        old_status = locked_run.status
        if old_status not in [PayrollRunStatus.APPROVED_LOCKED, PayrollRunStatus.DISBURSED]:
            raise ValidationError("Only Approved/Locked or Disbursed payroll runs can be reversed.")

        # Capture snapshot of calculations for historical preservation (locked in deterministic order)
        from apps.payroll.models import PayrollWorkflowAudit
        calcs = cls._lock_run_calculations(locked_run)
        serialized_calcs = cls._build_audit_calculations_snapshot(calcs)

        # Save workflow reversal record
        PayrollWorkflowAudit.objects.create(
            payroll_run=locked_run,
            from_status=old_status,
            to_status=PayrollRunStatus.DRAFT,
            action_by=user,
            note=note,
            snapshot_data={'calculations': serialized_calcs}
        )

        # Set status back to Draft
        locked_run.status = PayrollRunStatus.DRAFT
        locked_run.save(update_fields=['status', 'updated_at'])
        payroll_run.status = PayrollRunStatus.DRAFT

        return locked_run
