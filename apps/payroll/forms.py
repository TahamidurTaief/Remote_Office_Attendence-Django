from django import forms
from decimal import Decimal
from apps.payroll.models import (
    PayrollConfiguration,
    PayFrequency,
    PayrollPeriodType,
    AbsenceDivisorMode,
    ProrationMethod,
    RoundingRule,
    NegativeNetPayPolicy,
)


class PayrollConfigurationForm(forms.ModelForm):
    """
    Form for configuring tenant-scoped payroll rules and policies.
    """
    class Meta:
        model = PayrollConfiguration
        fields = [
            'currency',
            'pay_frequency',
            'payroll_period_type',
            'cutoff_day',
            'payment_day',
            'working_day_basis',
            'attendance_source',
            'leave_source',
            'overtime_source',
            'overtime_multiplier',
            'late_deduction_enabled',
            'late_days_per_deduction',
            'late_deduction_days',
            'proration_method',
            'rounding_rule',
            'negative_net_pay_policy',
            'approval_workflow_steps',
            'payslip_prefix',
            'notes',
        ]
        widgets = {
            'currency': forms.TextInput(attrs={'placeholder': 'e.g. BDT, USD'}),
            'pay_frequency': forms.Select(),
            'payroll_period_type': forms.Select(),
            'cutoff_day': forms.NumberInput(attrs={'min': 1, 'max': 31}),
            'payment_day': forms.NumberInput(attrs={'min': 1, 'max': 31}),
            'working_day_basis': forms.Select(),
            'attendance_source': forms.TextInput(),
            'leave_source': forms.TextInput(),
            'overtime_source': forms.TextInput(),
            'overtime_multiplier': forms.NumberInput(attrs={'step': '0.05', 'min': '1.00', 'max': '5.00'}),
            'late_deduction_enabled': forms.CheckboxInput(),
            'late_days_per_deduction': forms.NumberInput(attrs={'min': '1'}),
            'late_deduction_days': forms.NumberInput(attrs={'step': '0.5', 'min': '0'}),
            'proration_method': forms.Select(),
            'rounding_rule': forms.Select(),
            'negative_net_pay_policy': forms.Select(),
            'approval_workflow_steps': forms.Select(choices=[(1, '1-Step (Direct Admin Approval)'), (2, '2-Step (Review then Final Approval)')]),
            'payslip_prefix': forms.TextInput(attrs={'placeholder': 'e.g. PSL-'}),
            'notes': forms.Textarea(attrs={'rows': 3, 'placeholder': 'Optional notes for this configuration version...'}),
        }

    def clean_cutoff_day(self):
        val = self.cleaned_data.get('cutoff_day')
        if val is not None and (val < 1 or val > 31):
            raise forms.ValidationError("Cutoff day must be between 1 and 31.")
        return val

    def clean_payment_day(self):
        val = self.cleaned_data.get('payment_day')
        if val is not None and (val < 1 or val > 31):
            raise forms.ValidationError("Payment day must be between 1 and 31.")
        return val

    def clean_overtime_multiplier(self):
        val = self.cleaned_data.get('overtime_multiplier')
        if val is not None and val < Decimal('1.00'):
            raise forms.ValidationError("Overtime multiplier must be at least 1.00.")
        return val

    def clean_late_days_per_deduction(self):
        val = self.cleaned_data.get('late_days_per_deduction')
        if val is not None and val < 1:
            raise forms.ValidationError("Late days per deduction must be at least 1.")
        return val

    def clean_late_deduction_days(self):
        val = self.cleaned_data.get('late_deduction_days')
        if val is not None and val < Decimal('0.00'):
            raise forms.ValidationError("Late deduction days cannot be negative.")
        return val


from apps.employees.models import Bank, BankBranch, Employee
from apps.employees.bank_registry import BANGLADESH_BANK_CHOICES, BANGLADESH_BANK_GROUPS, resolve_canonical_bank_name
from apps.payroll.models import PayrollPaymentDestination, PaymentType, MFSProvider
from apps.payroll.payment_destination_service import PayrollPaymentDestinationService


class PayrollPaymentDestinationForm(forms.Form):
    """
    Form for configuring and updating tenant-scoped employee payment destination.
    """
    payment_type = forms.ChoiceField(
        choices=PaymentType.choices,
        widget=forms.Select()
    )
    bank_name = forms.ChoiceField(
        choices=BANGLADESH_BANK_CHOICES,
        required=False,
        widget=forms.Select()
    )
    branch_name = forms.CharField(
        max_length=150,
        required=False,
        widget=forms.TextInput(attrs={'placeholder': 'Branch name'})
    )
    account_holder_name = forms.CharField(
        max_length=255,
        required=False,
        widget=forms.TextInput(attrs={'placeholder': 'Account Holder Name'})
    )
    account_number = forms.CharField(
        max_length=30,
        required=False,
        widget=forms.TextInput(attrs={'placeholder': 'Bank Account Number'})
    )
    routing_number = forms.CharField(
        max_length=9,
        required=False,
        widget=forms.TextInput(attrs={'placeholder': '9-digit routing number (optional)'})
    )

    mfs_provider = forms.ChoiceField(
        choices=[('', '-- Choose Provider --')] + MFSProvider.choices,
        required=False,
        widget=forms.Select()
    )
    wallet_number = forms.CharField(
        max_length=20,
        required=False,
        widget=forms.TextInput(attrs={'placeholder': 'e.g. 017XXXXXXXX'})
    )

    notes = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={'rows': 2, 'placeholder': 'Optional destination notes...'})
    )

    def __init__(self, *args, employee=None, **kwargs):
        self.employee = employee
        super().__init__(*args, **kwargs)
        if employee:
            dest = getattr(employee, 'payment_destination', None)
            if dest:
                self.fields['payment_type'].initial = dest.payment_type
                if dest.payment_type == PaymentType.BANK:
                    self.fields['bank_name'].initial = resolve_canonical_bank_name(dest.bank_name)
                    self.fields['branch_name'].initial = dest.branch_name
                    self.fields['account_holder_name'].initial = dest.account_holder_name
                    self.fields['account_number'].initial = dest.get_account_number()
                    self.fields['routing_number'].initial = dest.routing_number
                elif dest.payment_type == PaymentType.MFS:
                    self.fields['mfs_provider'].initial = dest.mfs_provider
                    self.fields['wallet_number'].initial = dest.get_wallet_number()
                self.fields['notes'].initial = dest.notes
            else:
                pm = getattr(employee, 'payment_method', 'bank') or 'bank'
                if pm == 'bank':
                    self.fields['payment_type'].initial = PaymentType.BANK
                    self.fields['bank_name'].initial = resolve_canonical_bank_name(employee.bank_name)
                    self.fields['account_number'].initial = employee.bank_account
                    self.fields['account_holder_name'].initial = employee.get_full_name()
                elif pm in ('mfs', 'mobile'):
                    self.fields['payment_type'].initial = PaymentType.MFS
                    self.fields['wallet_number'].initial = employee.bank_account
                else:
                    self.fields['payment_type'].initial = PaymentType.CASH

    def clean(self):
        cleaned_data = super().clean()
        ptype = cleaned_data.get('payment_type')
        if ptype == PaymentType.BANK:
            b_name = cleaned_data.get('bank_name')
            acc_num = cleaned_data.get('account_number')
            holder = cleaned_data.get('account_holder_name')
            branch = cleaned_data.get('branch_name')
            if not b_name:
                self.add_error('bank_name', 'Bank selection is required for bank transfer.')
            if not acc_num:
                self.add_error('account_number', 'Account number is required for bank transfer.')
            if not holder:
                self.add_error('account_holder_name', 'Account holder name is required.')
            if not branch:
                self.add_error('branch_name', 'Branch name is required.')
        elif ptype == PaymentType.MFS:
            mfs_prov = cleaned_data.get('mfs_provider')
            wallet = cleaned_data.get('wallet_number')
            if not mfs_prov:
                self.add_error('mfs_provider', 'MFS Provider is required.')
            if not wallet:
                self.add_error('wallet_number', 'Wallet number is required.')
            else:
                try:
                    cleaned_data['wallet_number'] = PayrollPaymentDestinationService.validate_wallet_number(wallet)
                except forms.ValidationError as e:
                    if hasattr(e, 'message_dict') and 'wallet_number' in e.message_dict:
                        self.add_error('wallet_number', e.message_dict['wallet_number'][0])
                    elif hasattr(e, 'messages'):
                        self.add_error('wallet_number', e.messages[0])
                    else:
                        self.add_error('wallet_number', str(e))
        return cleaned_data


from datetime import timedelta
from django.db import transaction
from django.db.models import Q
from apps.payroll.models import (
    EmployeePayrollCalculation,
    EmployeeSalaryAssignment,
    PaymentMode,
    PayrollAdjustment,
    PayrollRun,
    PayrollRunStatus,
    SalaryComponent,
    SalaryComponentType,
    SalaryComponentValueType,
    SalaryStructure,
    SalaryStructureComponent,
)


class EmployeeSalaryAssignmentForm(forms.Form):
    """Validates creation and update of an EmployeeSalaryAssignment."""
    salary_structure_id = forms.ModelChoiceField(
        queryset=SalaryStructure.objects.filter(is_active=True),
        error_messages={'required': 'Salary structure is required.', 'invalid_choice': 'Select an active salary structure.'},
    )
    gross_salary = forms.DecimalField(
        max_digits=12,
        decimal_places=2,
        error_messages={'required': 'Gross salary is required.', 'invalid': 'Enter a valid gross salary.'},
    )
    effective_from = forms.DateField(
        error_messages={'required': 'Effective from date is required.', 'invalid': 'Enter a valid date.'},
    )
    effective_to = forms.DateField(
        required=False,
        error_messages={'invalid': 'Enter a valid effective to date.'},
    )
    payment_mode = forms.ChoiceField(
        choices=PaymentMode.choices,
        error_messages={'required': 'Payment mode is required.', 'invalid_choice': 'Select a valid payment mode.'},
    )
    bank_limit = forms.DecimalField(
        max_digits=12,
        decimal_places=2,
        required=False,
        initial=Decimal('0.00'),
        error_messages={'invalid': 'Enter a valid bank limit.'},
    )

    def __init__(self, *args, employee=None, instance=None, **kwargs):
        self.employee = employee
        self.instance = instance
        super().__init__(*args, **kwargs)

    def clean_gross_salary(self):
        gross = self.cleaned_data.get('gross_salary')
        if gross is None or not gross.is_finite() or gross <= Decimal('0.00'):
            raise forms.ValidationError("Gross must be more than 0.")
        return gross

    def clean_bank_limit(self):
        limit = self.cleaned_data.get('bank_limit')
        if limit is None:
            return Decimal('0.00')
        if not limit.is_finite() or limit < Decimal('0.00'):
            raise forms.ValidationError("Bank limit must be 0 or greater.")
        return limit

    def clean(self):
        cleaned = super().clean()
        effective_from = cleaned.get('effective_from')
        effective_to = cleaned.get('effective_to')

        if effective_from and effective_to and effective_to < effective_from:
            self.add_error('effective_to', "Effective to date must be on or after effective from date.")

        if self.employee and effective_from and not self.errors:
            overlap_qs = EmployeeSalaryAssignment.objects.filter(employee_id=self.employee.pk)
            if self.instance and self.instance.pk:
                overlap_qs = overlap_qs.exclude(pk=self.instance.pk)
            overlap_qs = overlap_qs.filter(
                Q(effective_to__isnull=True) | Q(effective_to__gte=effective_from)
            )
            if effective_to is not None:
                overlap_qs = overlap_qs.filter(effective_from__lte=effective_to)
            if overlap_qs.exists():
                raise forms.ValidationError(
                    "Overlapping salary assignment exists for this employee during the specified period."
                )
        return cleaned


class EmployeeSalaryIncrementForm(forms.Form):
    """Validates a salary increment: closes prior assignment the day before and starts a new one."""
    new_gross = forms.DecimalField(
        max_digits=12,
        decimal_places=2,
        error_messages={'required': 'New gross salary is required.', 'invalid': 'Enter a valid gross salary.'},
    )
    effective_from = forms.DateField(
        error_messages={'required': 'Effective from date is required.', 'invalid': 'Enter a valid date.'},
    )

    def __init__(self, *args, assignment=None, **kwargs):
        self.assignment = assignment
        super().__init__(*args, **kwargs)

    def clean_new_gross(self):
        gross = self.cleaned_data.get('new_gross')
        if gross is None or not gross.is_finite() or gross <= Decimal('0.00'):
            raise forms.ValidationError("Gross must be more than 0.")
        return gross

    def clean_effective_from(self):
        eff = self.cleaned_data.get('effective_from')
        if self.assignment and eff and eff <= self.assignment.effective_from:
            raise forms.ValidationError(
                f"Increment date must be after current effective_from ({self.assignment.effective_from})."
            )
        return eff

    def save(self):
        new_gross = self.cleaned_data['new_gross']
        effective_from = self.cleaned_data['effective_from']
        with transaction.atomic():
            locked = EmployeeSalaryAssignment.objects.select_for_update().get(pk=self.assignment.pk)
            locked.effective_to = effective_from - timedelta(days=1)
            locked.save(update_fields=['effective_to', 'updated_at'])

            new_assign = EmployeeSalaryAssignment(
                employee=locked.employee,
                salary_structure=locked.salary_structure,
                gross_salary=new_gross,
                effective_from=effective_from,
                effective_to=None,
                payment_mode=locked.payment_mode,
                bank_limit=locked.bank_limit,
            )
            new_assign.full_clean()
            new_assign.save()
            return new_assign


class PayrollAdjustmentForm(forms.Form):
    """Validates manual payroll adjustments against run status, employee membership, component type, and amount."""
    employee_id = forms.ModelChoiceField(
        queryset=Employee.objects.all(),
        error_messages={'required': 'Employee is required.', 'invalid_choice': 'Invalid employee.'},
    )
    component_id = forms.ModelChoiceField(
        queryset=SalaryComponent.objects.all(),
        error_messages={'required': 'Salary component is required.', 'invalid_choice': 'Invalid salary component.'},
    )
    type = forms.ChoiceField(
        choices=SalaryComponentType.choices,
        error_messages={'required': 'Adjustment type is required.', 'invalid_choice': 'Type must be earning or deduction.'},
    )
    amount = forms.DecimalField(
        max_digits=12,
        decimal_places=2,
        error_messages={'required': 'Amount is required.', 'invalid': 'Enter a valid amount.'},
    )
    reason = forms.CharField(required=False, max_length=500)

    def __init__(self, *args, payroll_run=None, **kwargs):
        self.payroll_run = payroll_run
        super().__init__(*args, **kwargs)

    def clean_amount(self):
        amt = self.cleaned_data.get('amount')
        if amt is None or not amt.is_finite() or amt <= Decimal('0.00'):
            raise forms.ValidationError("Amount must be more than 0.")
        return amt

    def clean(self):
        cleaned = super().clean()
        if self.payroll_run and self.payroll_run.status in (PayrollRunStatus.APPROVED_LOCKED, PayrollRunStatus.DISBURSED):
            raise forms.ValidationError("Cannot add adjustments to locked or disbursed payroll runs.")

        employee = cleaned.get('employee_id')
        component = cleaned.get('component_id')
        adj_type = cleaned.get('type')

        if component and adj_type and adj_type != component.type:
            self.add_error(
                'type',
                f"Adjustment type '{adj_type}' must match component type '{component.type}'."
            )

        if self.payroll_run and employee:
            in_run = EmployeePayrollCalculation.objects.filter(
                payroll_run=self.payroll_run,
                employee=employee,
            ).exists()
            if not in_run:
                self.add_error('employee_id', "Employee is not included in this payroll run.")

        return cleaned


class SalaryStructureForm(forms.Form):
    """Validates SalaryStructure creation/editing including component rows, duplicates, and percentage bounds."""
    name = forms.CharField(
        max_length=100,
        error_messages={'required': 'Structure name is required.'},
    )
    is_active = forms.BooleanField(required=False, initial=True)

    def __init__(self, *args, component_ids=None, component_values=None, component_value_types=None, sample_gross=None, **kwargs):
        self._component_ids = component_ids or []
        self._component_values = component_values or []
        self._component_value_types = component_value_types or []
        self._sample_gross = sample_gross
        self.warnings = []
        self.parsed_components = []
        super().__init__(*args, **kwargs)

    def clean_name(self):
        name = (self.cleaned_data.get('name') or '').strip()
        if not name:
            raise forms.ValidationError("Structure name is required.")
        return name

    def clean(self):
        cleaned = super().clean()
        seen_ids = set()
        pct_earnings_total = Decimal('0.00')
        fixed_earnings_total = Decimal('0.00')
        has_pct_earnings = False
        parsed = []

        for cid, val_str, vt in zip(self._component_ids, self._component_values, self._component_value_types):
            if not cid:
                continue
            try:
                comp = SalaryComponent.objects.get(pk=cid)
            except (SalaryComponent.DoesNotExist, ValueError, TypeError):
                raise forms.ValidationError("Invalid salary component selected.")

            if comp.pk in seen_ids:
                raise forms.ValidationError(f"Duplicate component '{comp.name}' is not allowed in one structure.")
            seen_ids.add(comp.pk)

            try:
                val = Decimal(str(val_str))
            except Exception:
                raise forms.ValidationError(f"Invalid value for component '{comp.code}'.")

            if not val.is_finite() or val < Decimal('0.00'):
                raise forms.ValidationError(f"Value for component '{comp.code}' must be 0 or greater.")

            if vt not in SalaryComponentValueType.values:
                raise forms.ValidationError(f"Invalid value type for component '{comp.code}'.")

            if vt == SalaryComponentValueType.PERCENTAGE and val > Decimal('100.00'):
                raise forms.ValidationError(f"Percentage for component '{comp.code}' cannot exceed 100%.")

            if comp.type == SalaryComponentType.EARNING:
                if vt == SalaryComponentValueType.PERCENTAGE:
                    pct_earnings_total += val
                    has_pct_earnings = True
                else:
                    fixed_earnings_total += val

            parsed.append({
                'component': comp,
                'value': val,
                'value_type': vt,
            })

        if has_pct_earnings and pct_earnings_total != Decimal('100.00'):
            raise forms.ValidationError(
                f"Validation failed: Earning percentage components must sum to exactly 100%. Current sum: {pct_earnings_total}%."
            )

        # Non-blocking warning if fixed earnings + 100% percentage go above gross
        if has_pct_earnings and pct_earnings_total == Decimal('100.00') and fixed_earnings_total > Decimal('0.00'):
            self.warnings.append(
                f"Warning: Fixed earnings ({fixed_earnings_total}) plus 100% percentage earnings will exceed gross salary."
            )
        elif self._sample_gross is not None:
            try:
                gross = Decimal(str(self._sample_gross))
                if gross > 0 and (fixed_earnings_total + (gross * pct_earnings_total / Decimal('100.00'))) > gross:
                    self.warnings.append("Warning: Total earnings exceed the sample gross salary.")
            except Exception:
                pass

        self.parsed_components = parsed
        return cleaned
