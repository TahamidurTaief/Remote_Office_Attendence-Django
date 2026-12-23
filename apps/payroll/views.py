import calendar
import json
import logging
from datetime import date, datetime
from decimal import Decimal
from django.shortcuts import render, get_object_or_404, redirect
from django.views import View
from django.views.generic import ListView, DetailView, TemplateView
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.paginator import Paginator
from django.db import IntegrityError, models, transaction
from django.db.models import Sum, Count, Q
from django.http import HttpResponse, JsonResponse, HttpResponseBadRequest, HttpResponseForbidden
from django.contrib import messages

logger = logging.getLogger(__name__)

from apps.accounts.mixins import RoleRequiredMixin, AdminRequiredMixin, RBACPermissionRequiredMixin
from apps.payroll.models import (
    PayrollRun,
    PayrollRunStatus,
    EmployeePayrollCalculation,
    PayrollAdjustment,
    PayrollWorkflowAudit,
    SalaryComponent,
    SalaryComponentType,
    PaymentMode,
    SalaryStructure,
    SalaryStructureComponent,
    EmployeeSalaryAssignment,
    SalaryComponentValueType
)
from apps.payroll.services import PayrollService
from apps.payroll.reports import (
    generate_payslip_pdf,
    export_payroll_register_excel,
    export_payroll_register_csv,
    export_payroll_register_pdf,
    export_bank_report_excel,
    export_bank_report_csv,
    export_bank_report_pdf,
    export_cash_report_excel,
    export_cash_report_csv,
    export_cash_report_pdf
)
from apps.employees.models import Employee, Department
from apps.branches.models import Branch

class PayrollManagerMixin(RBACPermissionRequiredMixin):
    required_permission = 'payroll.view'
    action_type = 'view'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        return super().dispatch(request, *args, **kwargs)

    def handle_no_permission(self):
        if (
            self.request.user.is_authenticated
            and self.request.method == 'GET'
            and self.action_type == 'view'
            and not self.request.headers.get('HX-Request')
        ):
            from django.shortcuts import redirect
            return redirect('payroll:my_payslips')
        return super().handle_no_permission()


from apps.employees.scoping import get_scoped_master_employee_queryset


def _get_payroll_scope_eval(user, permission_code='payroll.view', action_type='view'):
    from apps.accounts.engine import PermissionEngine
    from apps.accounts.models import DataScope
    if not user or not user.is_authenticated:
        return False, DataScope.OWN
    if user.is_superuser:
        return True, DataScope.GLOBAL
    res = PermissionEngine.evaluate(user, permission_code, action_type=action_type)
    return res.allowed, res.data_scope


def has_full_run_authority(user, permission_code, action_type='edit'):
    from apps.accounts.models import DataScope
    allowed, scope = _get_payroll_scope_eval(user, permission_code, action_type)
    return allowed and scope in (DataScope.GLOBAL, DataScope.COMPANY)


def is_payroll_manager(user):
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    from apps.accounts.engine import PermissionEngine
    return PermissionEngine.evaluate(user, 'payroll.view').allowed


class PayrollRunListView(PayrollManagerMixin, ListView):
    model = PayrollRun
    template_name = 'payroll/payroll_run_list.html'
    context_object_name = 'runs'
    paginate_by = 25

    def get_queryset(self):
        from apps.accounts.models import DataScope
        allowed, scope = _get_payroll_scope_eval(self.request.user, 'payroll.view', 'view')
        if not allowed:
            return PayrollRun.objects.none()

        calc_filter = Q()
        if scope not in (DataScope.GLOBAL, DataScope.COMPANY):
            scoped_emps = get_scoped_master_employee_queryset(self.request.user, 'payroll.view', 'view')
            calc_filter = Q(calculations__employee__in=scoped_emps)

        qs = PayrollRun.objects.annotate(
            total_calc_count=Count('calculations', filter=calc_filter) if calc_filter else Count('calculations'),
            agg_gross=Sum('calculations__gross_salary', filter=calc_filter) if calc_filter else Sum('calculations__gross_salary'),
            agg_net=Sum('calculations__net_payable', filter=calc_filter) if calc_filter else Sum('calculations__net_payable'),
            agg_bank=Sum('calculations__bank_payable', filter=calc_filter) if calc_filter else Sum('calculations__bank_payable'),
            agg_mfs=Sum('calculations__mfs_payable', filter=calc_filter) if calc_filter else Sum('calculations__mfs_payable'),
            agg_cash=Sum('calculations__cash_payable', filter=calc_filter) if calc_filter else Sum('calculations__cash_payable'),
        ).order_by('-period_start')

        year = self.request.GET.get('year')
        status = self.request.GET.get('status')
        if year and year.isdigit():
            qs = qs.filter(period_start__year=int(year))
        if status:
            qs = qs.filter(status=status)
        return qs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        today = date.today()
        ctx['current_year'] = today.year
        ctx['current_month'] = today.month
        ctx['years'] = [today.year - 1, today.year, today.year + 1]
        ctx['months'] = [(i, calendar.month_name[i]) for i in range(1, 13)]
        ctx['selected_year'] = self.request.GET.get('year', '')
        ctx['selected_status'] = self.request.GET.get('status', '')
        ctx['statuses'] = PayrollRunStatus.choices
        ctx['duplicate_run'] = self.request.session.pop('duplicate_payroll_run', None)
        return ctx


class PayrollRunCreateView(PayrollManagerMixin, View):
    required_permission = 'payroll.add'
    action_type = 'add'

    def post(self, request):
        if not has_full_run_authority(request.user, 'payroll.add', 'add'):
            return HttpResponseForbidden("Permission Denied: Full-run authority required to create payroll runs.")
        month = request.POST.get('month')
        year = request.POST.get('year')
        name = request.POST.get('name', '').strip()

        if not month or not year or not month.isdigit() or not year.isdigit():
            messages.error(request, "Valid month and year are required.")
            return redirect('payroll:payroll_run_list')

        m_int = int(month)
        y_int = int(year)
        _, last_day = calendar.monthrange(y_int, m_int)
        period_start = date(y_int, m_int, 1)
        period_end = date(y_int, m_int, last_day)

        if not name:
            name = f"{calendar.month_name[m_int]} {y_int} Payroll"

        period_label = f"{calendar.month_name[m_int]} {y_int}"
        existing = PayrollRun.objects.filter(period_start=period_start, period_end=period_end).first()
        if existing:
            request.session['duplicate_payroll_run'] = {
                'id': existing.pk,
                'label': period_label,
                'name': existing.name,
            }
            messages.error(request, f"{period_label} payroll already exists.")
            return redirect('payroll:payroll_run_list')

        try:
            with transaction.atomic():
                payroll_run = PayrollRun.objects.create(
                    name=name,
                    period_start=period_start,
                    period_end=period_end,
                    status=PayrollRunStatus.DRAFT
                )
        except IntegrityError:
            existing = PayrollRun.objects.filter(period_start=period_start, period_end=period_end).first()
            if existing:
                request.session['duplicate_payroll_run'] = {
                    'id': existing.pk,
                    'label': period_label,
                    'name': existing.name,
                }
            messages.error(request, f"{period_label} payroll already exists.")
            return redirect('payroll:payroll_run_list')

        # Log creation audit
        PayrollWorkflowAudit.objects.create(
            payroll_run=payroll_run,
            from_status='None',
            to_status=PayrollRunStatus.DRAFT,
            action_by=request.user,
            note='Initial Payroll Run created',
            snapshot_data={}
        )

        messages.success(request, f"Payroll run '{name}' created in Draft state.")
        return redirect('payroll:payroll_run_detail', pk=payroll_run.pk)


class PayrollRunDetailView(PayrollManagerMixin, DetailView):
    model = PayrollRun
    template_name = 'payroll/payroll_run_detail.html'
    context_object_name = 'run'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        run = self.object

        # Aggregate stats (scoped to authorized employees)
        scoped_emps = get_scoped_master_employee_queryset(self.request.user, 'payroll.view', 'view')
        calcs = EmployeePayrollCalculation.objects.filter(
            payroll_run=run,
            employee__in=scoped_emps,
        ).select_related(
            'employee', 'employee__department', 'employee__designation', 'employee__branch'
        )

        totals = calcs.aggregate(
            total_count=Count('id'),
            total_gross=Sum('gross_salary'),
            total_earnings=Sum('total_earnings'),
            total_deductions=Sum('total_deductions'),
            total_net=Sum('net_payable'),
            total_bank=Sum('bank_payable'),
            total_mfs=Sum('mfs_payable'),
            total_cash=Sum('cash_payable'),
            total_ot_hours=Sum('ot_hours'),
            total_ot_amount=Sum('ot_amount'),
        )

        ctx['totals'] = {
            'count': totals['total_count'] or 0,
            'gross': totals['total_gross'] or Decimal('0.00'),
            'earnings': totals['total_earnings'] or Decimal('0.00'),
            'deductions': totals['total_deductions'] or Decimal('0.00'),
            'net': totals['total_net'] or Decimal('0.00'),
            'bank': totals['total_bank'] or Decimal('0.00'),
            'mfs': totals['total_mfs'] or Decimal('0.00'),
            'cash': totals['total_cash'] or Decimal('0.00'),
            'ot_hours': totals['total_ot_hours'] or Decimal('0.00'),
            'ot_amount': totals['total_ot_amount'] or Decimal('0.00'),
        }

        # Payroll readiness check (scoped, preserving historical employees)
        readiness = PayrollService.check_run_readiness(run, employees=scoped_emps)
        incomplete_results = readiness['incomplete_employees']
        ctx['readiness_incomplete'] = incomplete_results
        ctx['unassigned_count'] = len(incomplete_results)
        ctx['unassigned_employees'] = [r.employee for r in incomplete_results]

        ctx['departments'] = Department.objects.filter(is_active=True)
        ctx['branches'] = Branch.objects.all()
        ctx['payment_modes'] = PaymentMode.choices
        ctx['audits'] = run.workflow_audits.select_related('action_by').order_by('-action_at')[:10]
        ctx['skipped_employees'] = (run.sync_summary or {}).get('skipped_employees', [])
        ctx['pending_carry_forwards'] = PayrollService.get_pending_carry_forwards(run)
        ctx['is_locked'] = run.status in [PayrollRunStatus.APPROVED_LOCKED, PayrollRunStatus.DISBURSED]

        p_start = run.period_start or timezone.localdate()
        p_end = run.period_end or timezone.localdate()
        ctx['missing_profile_employees'] = list(
            scoped_emps.filter(
                is_trashed=False,
                legacy_profile__isnull=True,
                salary_assignments__effective_from__lte=p_end,
            )
            .filter(Q(salary_assignments__effective_to__isnull=True) | Q(salary_assignments__effective_to__gte=p_start))
            .distinct()
            .order_by('employee_number')
        )

        from apps.payroll.management.commands.audit_payment_destinations import find_destination_assignment_mismatches
        ctx['destination_mismatches'] = find_destination_assignment_mismatches(
            employees=scoped_emps,
            period_start=p_start,
            period_end=p_end,
        )

        # Initial calculation pagination
        search = self.request.GET.get('search', '').strip()
        dept_id = self.request.GET.get('department')
        branch_id = self.request.GET.get('branch')
        mode = self.request.GET.get('payment_mode')

        grid_qs = calcs
        if search:
            grid_qs = grid_qs.filter(
                Q(employee__employee_number__icontains=search) |
                Q(employee__first_name__icontains=search) |
                Q(employee__last_name__icontains=search)
            )
        if dept_id:
            grid_qs = grid_qs.filter(employee__department_id=dept_id)
        if branch_id:
            grid_qs = grid_qs.filter(employee__branch_id=branch_id)
        if mode:
            grid_qs = grid_qs.filter(payment_mode=mode)

        paginator = Paginator(grid_qs.order_by('employee__employee_number'), 25)
        page_number = self.request.GET.get('page', 1)
        ctx['page_obj'] = paginator.get_page(page_number)
        ctx['search'] = search
        ctx['selected_dept'] = dept_id
        ctx['selected_branch'] = branch_id
        ctx['selected_mode'] = mode

        return ctx


class PayrollRunGridPartialView(PayrollManagerMixin, View):
    def get(self, request, pk):
        run = get_object_or_404(PayrollRun, pk=pk)
        scoped_emps = get_scoped_master_employee_queryset(request.user, 'payroll.view', 'view')
        calcs = EmployeePayrollCalculation.objects.filter(
            payroll_run=run,
            employee__in=scoped_emps,
        ).select_related(
            'employee', 'employee__department', 'employee__designation', 'employee__branch', 'employee__legacy_profile'
        )

        search = request.GET.get('search', '').strip()
        dept_id = request.GET.get('department')
        branch_id = request.GET.get('branch')
        mode = request.GET.get('payment_mode')

        if search:
            calcs = calcs.filter(
                Q(employee__employee_number__icontains=search) |
                Q(employee__first_name__icontains=search) |
                Q(employee__last_name__icontains=search)
            )
        if dept_id:
            calcs = calcs.filter(employee__department_id=dept_id)
        if branch_id:
            calcs = calcs.filter(employee__branch_id=branch_id)
        if mode:
            calcs = calcs.filter(payment_mode=mode)

        paginator = Paginator(calcs.order_by('employee__employee_number'), 25)
        page_number = request.GET.get('page', 1)
        page_obj = paginator.get_page(page_number)

        return render(request, 'payroll/payroll_grid_partial.html', {
            'run': run,
            'page_obj': page_obj,
            'is_locked': run.status in [PayrollRunStatus.APPROVED_LOCKED, PayrollRunStatus.DISBURSED],
            'search': search,
            'selected_dept': dept_id,
            'selected_branch': branch_id,
            'selected_mode': mode,
        })


class PayrollRunSyncView(PayrollManagerMixin, View):
    required_permission = 'payroll.edit'
    action_type = 'edit'

    def post(self, request, pk):
        if not has_full_run_authority(request.user, 'payroll.edit', 'edit'):
            return HttpResponseForbidden("Permission Denied: Full-run authority required to synchronize payroll runs.")
        run = get_object_or_404(PayrollRun, pk=pk)
        if run.status in [PayrollRunStatus.APPROVED_LOCKED, PayrollRunStatus.DISBURSED]:
            messages.error(request, "Cannot synchronize an Approved/Locked or Disbursed payroll run.")
            return redirect('payroll:payroll_run_detail', pk=run.pk)

        try:
            calcs = PayrollService.sync_payroll_inputs(run, user=request.user)
            run.refresh_from_db(fields=['sync_summary'])
            sync_summary = run.sync_summary or {}
            skipped = sync_summary.get('skipped_employees', [])
            adj_removed = sync_summary.get('adjustments_for_removed_employees', [])
            summary = f"{len(calcs)} synced, {len(skipped)} skipped"
            if adj_removed:
                summary += f" | Adjustments for removed employees: {', '.join(adj_removed)}"
            if skipped:
                messages.warning(request, f"{summary}. Review skipped employees below.")
            else:
                messages.success(request, f"{summary}.")
        except ValidationError as e:
            messages.error(request, str(e.message if hasattr(e, 'message') else e))
        except Exception as e:
            messages.error(request, f"Sync error: {str(e)}")

        return redirect('payroll:payroll_run_detail', pk=run.pk)


class PayrollRunTransitionView(PayrollManagerMixin, View):
    required_permission = 'payroll.approve'
    action_type = 'approve'

    def get_required_permission(self):
        target_status = self.request.POST.get('target_status')
        if target_status in (PayrollRunStatus.REVIEW,):
            self.action_type = 'edit'
            return 'payroll.edit'
        self.action_type = 'approve'
        return 'payroll.approve'

    def post(self, request, pk):
        req_perm = self.get_required_permission()
        if not has_full_run_authority(request.user, req_perm, self.action_type):
            return HttpResponseForbidden("Permission Denied: Full-run authority required to transition payroll runs.")
        run = get_object_or_404(PayrollRun, pk=pk)
        target_status = request.POST.get('target_status')
        note = request.POST.get('note', '').strip()

        if not target_status:
            messages.error(request, "Target status is required.")
            return redirect('payroll:payroll_run_detail', pk=run.pk)

        try:
            PayrollService.transition_payroll_status(
                payroll_run=run,
                target_status=target_status,
                user=request.user,
                note=note
            )
            messages.success(request, f"Payroll run moved to {run.get_status_display()}.")
        except ValidationError as e:
            messages.error(request, str(e.message if hasattr(e, 'message') else e))

        return redirect('payroll:payroll_run_detail', pk=run.pk)


class PayrollRunReverseView(PayrollManagerMixin, View):
    required_permission = 'payroll.approve'
    action_type = 'approve'

    def post(self, request, pk):
        if not has_full_run_authority(request.user, 'payroll.approve', 'approve'):
            return HttpResponseForbidden("Permission Denied: Full-run authority required to reverse payroll runs.")
        run = get_object_or_404(PayrollRun, pk=pk)
        note = request.POST.get('note', '').strip()

        try:
            PayrollService.reverse_payroll_run(
                payroll_run=run,
                user=request.user,
                note=note
            )
            messages.success(request, "Payroll run has been reversed back to Draft. Previous calculations saved to audit.")
        except ValidationError as e:
            messages.error(request, str(e.message if hasattr(e, 'message') else e))

        return redirect('payroll:payroll_run_detail', pk=run.pk)


class PayrollAdjustmentModalView(PayrollManagerMixin, View):
    def get(self, request, pk):
        run = get_object_or_404(PayrollRun, pk=pk)
        employee_id = request.GET.get('employee_id')
        employee = get_object_or_404(Employee, pk=employee_id)
        if not get_scoped_master_employee_queryset(request.user, 'payroll.view', 'view').filter(pk=employee.pk).exists():
            raise PermissionDenied("You are not authorized to view adjustments for this employee.")

        adjustments = PayrollAdjustment.objects.filter(
            payroll_run=run,
            employee=employee
        ).select_related('component', 'created_by').order_by('-created_at')

        components = SalaryComponent.objects.filter(is_active=True).order_by('type', 'name')
        is_locked = run.status in [PayrollRunStatus.APPROVED_LOCKED, PayrollRunStatus.DISBURSED]

        return render(request, 'payroll/adjustments_modal_partial.html', {
            'run': run,
            'employee': employee,
            'adjustments': adjustments,
            'components': components,
            'is_locked': is_locked,
            'component_types': SalaryComponentType.choices
        })


class PayrollAdjustmentAddView(PayrollManagerMixin, View):
    required_permission = 'payroll.edit'
    action_type = 'edit'

    def post(self, request, pk):
        from apps.payroll.forms import PayrollAdjustmentForm
        run = get_object_or_404(PayrollRun, pk=pk)

        raw_emp_id = request.POST.get('employee_id')
        employee = Employee.objects.filter(pk=raw_emp_id).first() if raw_emp_id else None
        if employee and not get_scoped_master_employee_queryset(request.user, 'payroll.edit', 'edit').filter(pk=employee.pk).exists():
            return HttpResponseForbidden("Permission Denied: Employee is outside your authorized scope.")

        form = PayrollAdjustmentForm(request.POST, payroll_run=run)
        if not form.is_valid():
            if request.headers.get('HX-Request') and employee:
                adjustments = PayrollAdjustment.objects.filter(payroll_run=run, employee=employee).select_related('component')
                components = SalaryComponent.objects.filter(is_active=True).order_by('type', 'name')
                is_locked = run.status in [PayrollRunStatus.APPROVED_LOCKED, PayrollRunStatus.DISBURSED]
                return render(request, 'payroll/adjustments_modal_partial.html', {
                    'run': run,
                    'employee': employee,
                    'adjustments': adjustments,
                    'components': components,
                    'is_locked': is_locked,
                    'form': form,
                })
            flat_errors = '; '.join(
                f"{e}" for errs in form.errors.values() for e in errs
            )
            return HttpResponseBadRequest(flat_errors or "Invalid adjustment data.")

        employee = form.cleaned_data['employee_id']
        component = form.cleaned_data['component_id']
        amount = form.cleaned_data['amount']
        adj_type = form.cleaned_data['type']
        reason = (form.cleaned_data.get('reason') or '').strip()

        try:
            with transaction.atomic():
                run = PayrollRun.objects.select_for_update().get(pk=run.pk)
                if run.status in [PayrollRunStatus.APPROVED_LOCKED, PayrollRunStatus.DISBURSED]:
                    raise ValidationError("Cannot add adjustments to locked or disbursed payroll runs.")

                calc = EmployeePayrollCalculation.objects.select_for_update().filter(
                    payroll_run=run, employee=employee
                ).first()
                if calc:
                    PayrollService.resolve_calculation_basis_from_snapshot(run, calc)

                PayrollAdjustment.objects.create(
                    payroll_run=run,
                    employee=employee,
                    component=component,
                    amount=amount,
                    type=adj_type,
                    reason=reason or f"Manual adjustment for {component.name}",
                    created_by=request.user
                )

                if calc:
                    PayrollService.recalculate_employee_for_adjustment(run, employee, calc)
        except ValidationError as e:
            return HttpResponseBadRequest(str(e.message if hasattr(e, 'message') else e))

        return redirect(f"{request.path.replace('/add/', '/')}?employee_id={employee.pk}")


class PayrollAdjustmentDeleteView(PayrollManagerMixin, View):
    required_permission = 'payroll.edit'
    action_type = 'edit'

    def post(self, request, pk, adj_pk):
        run = get_object_or_404(PayrollRun, pk=pk)
        if run.status in [PayrollRunStatus.APPROVED_LOCKED, PayrollRunStatus.DISBURSED]:
            return HttpResponseBadRequest("Cannot delete adjustments from locked or disbursed payroll runs.")

        adjustment = get_object_or_404(PayrollAdjustment.objects.select_related('employee'), pk=adj_pk, payroll_run=run)
        if not get_scoped_master_employee_queryset(request.user, 'payroll.edit', 'edit').filter(pk=adjustment.employee_id).exists():
            return HttpResponseForbidden("Permission Denied: Employee is outside your authorized scope.")
        employee = adjustment.employee
        try:
            with transaction.atomic():
                run = PayrollRun.objects.select_for_update().get(pk=run.pk)
                if run.status in [PayrollRunStatus.APPROVED_LOCKED, PayrollRunStatus.DISBURSED]:
                    raise ValidationError("Cannot delete adjustments from locked or disbursed payroll runs.")

                calc = EmployeePayrollCalculation.objects.select_for_update().filter(
                    payroll_run=run, employee=employee
                ).first()
                if calc:
                    PayrollService.resolve_calculation_basis_from_snapshot(run, calc)

                adjustment.delete()

                if calc:
                    PayrollService.recalculate_employee_for_adjustment(run, employee, calc)
        except ValidationError as e:
            return HttpResponseBadRequest(str(e.message if hasattr(e, 'message') else e))

        return redirect(f"/payroll/runs/{run.pk}/adjustments/?employee_id={employee.pk}")


class EmployeePayslipDetailView(LoginRequiredMixin, View):
    def get(self, request, pk):
        calc = get_object_or_404(
            EmployeePayrollCalculation.objects.select_related(
                'payroll_run', 'employee', 'employee__department', 'employee__designation', 'employee__branch',
                'employee__user', 'employee__legacy_profile__user'
            ),
            pk=pk
        )

        # Check authorization: owner first, then scoped payroll.view
        user_owns = (
            calc.employee.user == request.user
            or (getattr(calc.employee, 'legacy_profile', None) and calc.employee.legacy_profile.user == request.user)
            or (getattr(request.user, 'employee_master', None) and request.user.employee_master == calc.employee)
        )
        is_scoped_mgr = (
            is_payroll_manager(request.user)
            and get_scoped_master_employee_queryset(request.user, 'payroll.view', 'view').filter(pk=calc.employee_id).exists()
        )
        if not user_owns and not is_scoped_mgr:
            raise PermissionDenied("You are not authorized to view this payslip.")

        is_final = calc.payroll_run.status in [PayrollRunStatus.APPROVED_LOCKED, PayrollRunStatus.DISBURSED]
        if not is_final and not is_scoped_mgr:
            from django.http import Http404
            raise Http404("Payslip not found.")

        # Breakdown parse
        snapshot = calc.structure_snapshot or {}
        policy_snap = snapshot.get('policy_snapshot', {})
        components = snapshot.get('components', [])
        earnings = [c for c in components if c.get('type') == 'earning']
        deductions = [c for c in components if c.get('type') == 'deduction']

        employed_days = snapshot.get('employed_days', policy_snap.get('employed_days'))
        total_period_days = snapshot.get('total_period_days', policy_snap.get('total_period_days'))
        proration_factor_raw = snapshot.get('proration_factor', policy_snap.get('proration_factor', '1'))
        try:
            is_prorated = Decimal(str(proration_factor_raw)) < Decimal('1') and employed_days is not None and total_period_days is not None
        except Exception:
            is_prorated = False

        return render(request, 'payroll/payslip_detail.html', {
            'calc': calc,
            'run': calc.payroll_run,
            'employee': calc.employee,
            'earnings': earnings,
            'deductions': deductions,
            'employed_days': employed_days,
            'total_period_days': total_period_days,
            'proration_factor': proration_factor_raw,
            'is_prorated': is_prorated,
            'is_draft': not is_final,
            'is_manager': is_payroll_manager(request.user),
        })


class EmployeePayslipPDFView(LoginRequiredMixin, View):
    def get(self, request, pk):
        calc = get_object_or_404(
            EmployeePayrollCalculation.objects.select_related(
                'payroll_run', 'employee', 'employee__department', 'employee__designation', 'employee__branch',
                'employee__user', 'employee__legacy_profile__user'
            ),
            pk=pk
        )

        # Authorization check: owner first, then scoped payroll.view
        user_owns = (
            calc.employee.user == request.user
            or (getattr(calc.employee, 'legacy_profile', None) and calc.employee.legacy_profile.user == request.user)
            or (getattr(request.user, 'employee_master', None) and request.user.employee_master == calc.employee)
        )
        is_scoped_mgr = (
            is_payroll_manager(request.user)
            and get_scoped_master_employee_queryset(request.user, 'payroll.view', 'view').filter(pk=calc.employee_id).exists()
        )
        if not user_owns and not is_scoped_mgr:
            raise PermissionDenied("You are not authorized to download this payslip.")

        is_final = calc.payroll_run.status in [PayrollRunStatus.APPROVED_LOCKED, PayrollRunStatus.DISBURSED]
        if not is_final and not is_scoped_mgr:
            from django.http import Http404
            raise Http404("Payslip not found.")

        pdf_bytes = generate_payslip_pdf(calc)
        filename = f"Payslip_{calc.employee.employee_number}_{calc.payroll_run.period_start.strftime('%b_%Y')}.pdf"
        response = HttpResponse(pdf_bytes, content_type='application/pdf')
        response['Content-Disposition'] = f'inline; filename="{filename}"'
        return response


class MyPayslipsView(LoginRequiredMixin, ListView):
    model = EmployeePayrollCalculation
    template_name = 'payroll/my_payslips.html'
    context_object_name = 'payslips'
    paginate_by = 24

    def _resolve_linked_employee(self):
        if hasattr(self, '_cached_linked_emp'):
            return self._cached_linked_emp

        user = self.request.user
        emp_master = getattr(user, 'employee_master', None)
        profile = getattr(user, 'employee_profile', None)
        profile_master = getattr(profile, 'master_employee', None) if profile else None

        if emp_master and profile_master and emp_master.pk != profile_master.pk:
            logger.warning(
                "User %s (%s) has mismatched employee links: employee_master=%s vs employee_profile.master_employee=%s; using employee_master.",
                user.pk,
                getattr(user, 'email', ''),
                emp_master.pk,
                profile_master.pk,
            )

        emp = emp_master or profile_master
        if not emp:
            logger.warning(
                "User %s (%s) is not linked to an employee record in MyPayslipsView.",
                user.pk,
                getattr(user, 'email', ''),
            )

        self._cached_linked_emp = emp
        return emp

    def get_queryset(self):
        user = self.request.user
        emp = self._resolve_linked_employee()
        if not emp:
            return EmployeePayrollCalculation.objects.none()

        qs = EmployeePayrollCalculation.objects.filter(
            employee=emp
        ).select_related('payroll_run', 'employee').order_by('-payroll_run__period_start')

        is_scoped_mgr = (
            is_payroll_manager(user)
            and get_scoped_master_employee_queryset(user, 'payroll.view', 'view').filter(pk=emp.pk).exists()
        )
        if not is_scoped_mgr:
            qs = qs.filter(payroll_run__status__in=[PayrollRunStatus.APPROVED_LOCKED, PayrollRunStatus.DISBURSED])

        return qs

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['unlinked_account'] = self._resolve_linked_employee() is None
        return ctx


class PayrollRegisterView(PayrollManagerMixin, DetailView):
    model = PayrollRun
    template_name = 'payroll/payroll_register.html'
    context_object_name = 'run'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        run = self.object
        scoped_emps = get_scoped_master_employee_queryset(self.request.user, 'payroll.view', 'view')
        calcs = EmployeePayrollCalculation.objects.filter(
            payroll_run=run,
            employee__in=scoped_emps,
        ).select_related(
            'employee', 'employee__department', 'employee__designation'
        ).order_by('employee__employee_number')

        totals = calcs.aggregate(
            tot_gross=Sum('gross_salary'),
            tot_earnings=Sum('total_earnings'),
            tot_deductions=Sum('total_deductions'),
            tot_net=Sum('net_payable'),
            tot_bank=Sum('bank_payable'),
            tot_mfs=Sum('mfs_payable'),
            tot_cash=Sum('cash_payable'),
            tot_ot_hours=Sum('ot_hours'),
            tot_ot_amt=Sum('ot_amount'),
            tot_abs_ded=Sum('absence_deduction'),
            tot_late_days=Sum('source_total_late_days'),
            tot_late_ded=Sum('late_deduction'),
        )

        ctx['calculations'] = calcs
        ctx['totals'] = totals
        return ctx


class PayrollRegisterExportView(PayrollManagerMixin, View):
    required_permission = 'payroll.export'
    action_type = 'export'

    def get(self, request, pk, format):
        run = get_object_or_404(PayrollRun, pk=pk)
        scoped_emps = get_scoped_master_employee_queryset(request.user, 'payroll.export', 'export')
        calcs = EmployeePayrollCalculation.objects.filter(
            payroll_run=run,
            employee__in=scoped_emps,
        ).select_related(
            'employee', 'employee__department', 'employee__designation'
        ).order_by('employee__employee_number')

        filename_base = f"Payroll_Register_{run.period_start.strftime('%B_%Y')}"

        if format == 'excel':
            content = export_payroll_register_excel(run, calcs)
            response = HttpResponse(content, content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
            response['Content-Disposition'] = f'attachment; filename="{filename_base}.xlsx"'
            return response
        elif format == 'csv':
            content = export_payroll_register_csv(run, calcs)
            response = HttpResponse(content, content_type='text/csv')
            response['Content-Disposition'] = f'attachment; filename="{filename_base}.csv"'
            return response
        elif format == 'pdf':
            content = export_payroll_register_pdf(run, calcs)
            response = HttpResponse(content, content_type='application/pdf')
            response['Content-Disposition'] = f'inline; filename="{filename_base}.pdf"'
            return response

        return HttpResponseBadRequest("Unsupported format")


class BankReportView(PayrollManagerMixin, DetailView):
    model = PayrollRun
    template_name = 'payroll/bank_report.html'
    context_object_name = 'run'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        run = self.object
        scoped_emps = get_scoped_master_employee_queryset(self.request.user, 'payroll.view', 'view')
        calcs = EmployeePayrollCalculation.objects.filter(
            payroll_run=run,
            employee__in=scoped_emps,
        ).filter(
            Q(bank_payable__gt=Decimal('0.00')) | Q(mfs_payable__gt=Decimal('0.00'))
        ).select_related('employee', 'employee__department').order_by('employee__employee_number')

        from apps.payroll.reports import _resolve_bank_and_mfs_rows
        bank_rows, mfs_rows = _resolve_bank_and_mfs_rows(calcs, include_full_numbers=False)

        totals = calcs.aggregate(
            tot_count=Count('id'),
            tot_bank=Sum('bank_payable')
        )
        ctx['calculations'] = calcs
        ctx['bank_rows'] = bank_rows
        ctx['mfs_rows'] = mfs_rows
        ctx['bank_total'] = sum((r['amount'] for r in bank_rows), Decimal('0.00'))
        ctx['mfs_total'] = sum((r['amount'] for r in mfs_rows), Decimal('0.00'))
        ctx['totals'] = totals
        return ctx


class BankReportExportView(PayrollManagerMixin, View):
    required_permission = 'payroll.export'
    action_type = 'export'

    def get(self, request, pk, format):
        run = get_object_or_404(PayrollRun, pk=pk)
        scoped_emps = get_scoped_master_employee_queryset(request.user, 'payroll.export', 'export')
        calcs = EmployeePayrollCalculation.objects.filter(
            payroll_run=run,
            employee__in=scoped_emps,
        ).filter(
            Q(bank_payable__gt=Decimal('0.00')) | Q(mfs_payable__gt=Decimal('0.00'))
        ).select_related('employee', 'employee__department').order_by('employee__employee_number')

        filename_base = f"Bank_Salary_Transfer_{run.period_start.strftime('%B_%Y')}"

        if format == 'excel':
            content = export_bank_report_excel(run, calcs, user=request.user)
            response = HttpResponse(content, content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
            response['Content-Disposition'] = f'attachment; filename="{filename_base}.xlsx"'
            return response
        elif format == 'csv':
            content = export_bank_report_csv(run, calcs, user=request.user)
            response = HttpResponse(content, content_type='text/csv')
            response['Content-Disposition'] = f'attachment; filename="{filename_base}.csv"'
            return response
        elif format == 'pdf':
            content = export_bank_report_pdf(run, calcs, user=request.user)
            response = HttpResponse(content, content_type='application/pdf')
            response['Content-Disposition'] = f'inline; filename="{filename_base}.pdf"'
            return response

        return HttpResponseBadRequest("Unsupported format")


class CashReportView(PayrollManagerMixin, DetailView):
    model = PayrollRun
    template_name = 'payroll/cash_report.html'
    context_object_name = 'run'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        run = self.object
        scoped_emps = get_scoped_master_employee_queryset(self.request.user, 'payroll.view', 'view')
        calcs = EmployeePayrollCalculation.objects.filter(
            payroll_run=run,
            employee__in=scoped_emps,
            cash_payable__gt=Decimal('0.00')
        ).select_related('employee', 'employee__department').order_by('employee__employee_number')

        totals = calcs.aggregate(
            tot_count=Count('id'),
            tot_cash=Sum('cash_payable')
        )
        ctx['calculations'] = calcs
        ctx['totals'] = totals
        return ctx


class CashReportExportView(PayrollManagerMixin, View):
    required_permission = 'payroll.export'
    action_type = 'export'

    def get(self, request, pk, format):
        run = get_object_or_404(PayrollRun, pk=pk)
        scoped_emps = get_scoped_master_employee_queryset(request.user, 'payroll.export', 'export')
        calcs = EmployeePayrollCalculation.objects.filter(
            payroll_run=run,
            employee__in=scoped_emps,
            cash_payable__gt=Decimal('0.00')
        ).select_related('employee', 'employee__department').order_by('employee__employee_number')

        filename_base = f"Cash_Disbursement_{run.period_start.strftime('%B_%Y')}"

        if format == 'excel':
            content = export_cash_report_excel(run, calcs)
            response = HttpResponse(content, content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
            response['Content-Disposition'] = f'attachment; filename="{filename_base}.xlsx"'
            return response
        elif format == 'csv':
            content = export_cash_report_csv(run, calcs)
            response = HttpResponse(content, content_type='text/csv')
            response['Content-Disposition'] = f'attachment; filename="{filename_base}.csv"'
            return response
        elif format == 'pdf':
            content = export_cash_report_pdf(run, calcs)
            response = HttpResponse(content, content_type='application/pdf')
            response['Content-Disposition'] = f'inline; filename="{filename_base}.pdf"'
            return response

        return HttpResponseBadRequest("Unsupported format")


# --- SALARY COMPONENTS CRUD ---

class SalaryComponentListView(PayrollManagerMixin, ListView):
    model = SalaryComponent
    template_name = 'payroll/salary_components.html'
    context_object_name = 'components'
    paginate_by = 50

    def get_queryset(self):
        qs = SalaryComponent.objects.all().order_by('type', 'code')
        search = self.request.GET.get('search', '').strip()
        if search:
            qs = qs.filter(Q(name__icontains=search) | Q(code__icontains=search))
        return qs


class SalaryComponentCreateView(PayrollManagerMixin, View):
    required_permission = 'payroll.add'
    action_type = 'add'

    def post(self, request):
        name = request.POST.get('name', '').strip()
        code = request.POST.get('code', '').strip().upper()
        comp_type = request.POST.get('type')
        val_type = request.POST.get('value_type')
        val_str = request.POST.get('value', '0')
        is_pf = request.POST.get('is_pf') == 'on'
        is_active = request.POST.get('is_active', 'on') == 'on'

        if not name or not code or not comp_type or not val_type:
            messages.error(request, "All fields are required.")
            return redirect('payroll:salary_components')

        try:
            val = Decimal(val_str)
        except Exception:
            messages.error(request, "Invalid value amount.")
            return redirect('payroll:salary_components')

        if SalaryComponent.objects.filter(code=code).exists():
            messages.error(request, f"Component with code '{code}' already exists.")
            return redirect('payroll:salary_components')

        SalaryComponent.objects.create(
            name=name,
            code=code,
            type=comp_type,
            value_type=val_type,
            value=val,
            is_pf=is_pf,
            is_active=is_active
        )
        messages.success(request, f"Component '{name}' created successfully.")
        return redirect('payroll:salary_components')


class SalaryComponentUpdateView(PayrollManagerMixin, View):
    required_permission = 'payroll.edit'
    action_type = 'edit'

    def post(self, request, pk):
        comp = get_object_or_404(SalaryComponent, pk=pk)
        
        # Check if component is used in locked payroll runs
        locked_exists = PayrollAdjustment.objects.filter(
            component=comp, 
            payroll_run__status__in=[PayrollRunStatus.APPROVED_LOCKED, PayrollRunStatus.DISBURSED]
        ).exists()
        
        if not locked_exists:
            locked_exists = EmployeePayrollCalculation.objects.filter(
                payroll_run__status__in=[PayrollRunStatus.APPROVED_LOCKED, PayrollRunStatus.DISBURSED],
                employee__salary_assignments__salary_structure__structure_components__salary_component=comp
            ).exists()

        name = request.POST.get('name', '').strip()
        comp_type = request.POST.get('type')
        val_type = request.POST.get('value_type')
        val_str = request.POST.get('value', '0')
        is_pf = request.POST.get('is_pf') == 'on'
        is_active = request.POST.get('is_active') == 'on'

        if locked_exists:
            messages.warning(request, "Component is used in locked payroll runs. Only non-critical fields updated.")
            comp.name = name
            comp.is_active = is_active
            comp.save()
        else:
            try:
                val = Decimal(val_str)
            except Exception:
                messages.error(request, "Invalid value amount.")
                return redirect('payroll:salary_components')

            comp.name = name
            comp.type = comp_type
            comp.value_type = val_type
            comp.value = val
            comp.is_pf = is_pf
            comp.is_active = is_active
            comp.save()

        messages.success(request, f"Component '{comp.code}' updated successfully.")
        return redirect('payroll:salary_components')


class SalaryComponentDeleteView(PayrollManagerMixin, View):
    required_permission = 'payroll.delete'
    action_type = 'delete'

    def post(self, request, pk):
        comp = get_object_or_404(SalaryComponent, pk=pk)

        used_structures = list(
            SalaryStructure.objects.filter(
                structure_components__salary_component=comp
            ).distinct().order_by('name').values_list('name', flat=True)
        )
        if used_structures:
            structure_names = ", ".join(used_structures)
            messages.error(
                request,
                f"Cannot delete '{comp.code}': Used in: {structure_names}. Deactivate it instead.",
            )
            return redirect('payroll:salary_components')

        # Check if used in locked payroll runs
        locked_exists = PayrollAdjustment.objects.filter(
            component=comp,
            payroll_run__status__in=[PayrollRunStatus.APPROVED_LOCKED, PayrollRunStatus.DISBURSED]
        ).exists()

        if locked_exists:
            messages.error(request, f"Cannot delete '{comp.code}': It is referenced in locked payroll history.")
        else:
            comp.delete()
            messages.success(request, f"Component '{comp.code}' deleted successfully.")

        return redirect('payroll:salary_components')


class SalaryComponentDeactivateView(PayrollManagerMixin, View):
    required_permission = 'payroll.edit'
    action_type = 'edit'

    def post(self, request, pk):
        comp = get_object_or_404(SalaryComponent, pk=pk)
        if comp.is_active:
            comp.is_active = False
            comp.save(update_fields=['is_active', 'updated_at'])
            messages.success(request, f"Component '{comp.code}' deactivated.")
        else:
            messages.info(request, f"Component '{comp.code}' is already inactive.")
        return redirect('payroll:salary_components')


# --- SALARY STRUCTURES CRUD ---

class SalaryStructureListView(PayrollManagerMixin, ListView):
    model = SalaryStructure
    template_name = 'payroll/salary_structures.html'
    context_object_name = 'structures'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['components'] = SalaryComponent.objects.filter(is_active=True)
        return ctx


class SalaryStructureCreateView(PayrollManagerMixin, View):
    required_permission = 'payroll.add'
    action_type = 'add'

    def get(self, request):
        components = SalaryComponent.objects.filter(is_active=True).order_by('type', 'name')
        components_data = [
            {
                'id': str(c.id),
                'code': c.code,
                'name': c.name,
                'type': c.type,
                'default_value_type': c.value_type,
                'default_value': str(c.value.normalize() if c.value % 1 == 0 else c.value),
                'label': f"{c.name} ({c.code})",
            }
            for c in components
        ]
        context = {
            'structure': None,
            'components': components,
            'components_json': json.dumps(components_data),
            'existing_components_json': json.dumps([]),
            'is_edit': False,
        }
        return render(request, 'payroll/salary_structure_form.html', context)

    def post(self, request):
        from apps.payroll.forms import SalaryStructureForm
        form = SalaryStructureForm(
            request.POST,
            component_ids=request.POST.getlist('component_ids'),
            component_values=request.POST.getlist('component_values'),
            component_value_types=request.POST.getlist('component_value_types'),
        )
        if not form.is_valid():
            components = SalaryComponent.objects.filter(is_active=True).order_by('type', 'name')
            components_data = [
                {
                    'id': str(c.id),
                    'code': c.code,
                    'name': c.name,
                    'type': c.type,
                    'default_value_type': c.value_type,
                    'default_value': str(c.value.normalize() if c.value % 1 == 0 else c.value),
                    'label': f"{c.name} ({c.code})",
                }
                for c in components
            ]
            for errs in form.errors.values():
                for err in errs:
                    messages.error(request, err)
            return render(request, 'payroll/salary_structure_form.html', {
                'structure': None,
                'components': components,
                'components_json': json.dumps(components_data),
                'existing_components_json': json.dumps([]),
                'is_edit': False,
                'form': form,
            })

        name = form.cleaned_data['name']
        is_active = bool(request.POST.get('is_active', 'on') == 'on')
        with transaction.atomic():
            struct = SalaryStructure.objects.create(name=name, is_active=is_active)
            for item in form.parsed_components:
                SalaryStructureComponent.objects.create(
                    salary_structure=struct,
                    salary_component=item['component'],
                    value=item['value'],
                    value_type=item['value_type']
                )

        for warn in form.warnings:
            messages.warning(request, warn)
        messages.success(request, f"Salary structure '{name}' created successfully.")
        return redirect('payroll:salary_structures')


class SalaryStructureUpdateView(PayrollManagerMixin, View):
    required_permission = 'payroll.edit'
    action_type = 'edit'

    def get(self, request, pk):
        struct = get_object_or_404(
            SalaryStructure.objects.prefetch_related('structure_components__salary_component'),
            pk=pk
        )
        components = SalaryComponent.objects.filter(is_active=True).order_by('type', 'name')
        components_data = [
            {
                'id': str(c.id),
                'code': c.code,
                'name': c.name,
                'type': c.type,
                'default_value_type': c.value_type,
                'default_value': str(c.value.normalize() if c.value % 1 == 0 else c.value),
                'label': f"{c.name} ({c.code})",
            }
            for c in components
        ]
        existing_components = []
        for sc in struct.structure_components.all():
            existing_components.append({
                'component_id': str(sc.salary_component.id),
                'code': sc.salary_component.code,
                'name': sc.salary_component.name,
                'type': sc.salary_component.type,
                'value_type': sc.value_type,
                'value': str(sc.value.normalize() if sc.value % 1 == 0 else sc.value),
            })

        context = {
            'structure': struct,
            'components': components,
            'components_json': json.dumps(components_data),
            'existing_components_json': json.dumps(existing_components),
            'is_edit': True,
        }
        return render(request, 'payroll/salary_structure_form.html', context)

    def post(self, request, pk):
        from apps.payroll.forms import SalaryStructureForm
        struct = get_object_or_404(
            SalaryStructure.objects.prefetch_related('structure_components__salary_component'),
            pk=pk
        )
        form = SalaryStructureForm(
            request.POST,
            component_ids=request.POST.getlist('component_ids'),
            component_values=request.POST.getlist('component_values'),
            component_value_types=request.POST.getlist('component_value_types'),
        )
        if not form.is_valid():
            components = SalaryComponent.objects.filter(is_active=True).order_by('type', 'name')
            components_data = [
                {
                    'id': str(c.id),
                    'code': c.code,
                    'name': c.name,
                    'type': c.type,
                    'default_value_type': c.value_type,
                    'default_value': str(c.value.normalize() if c.value % 1 == 0 else c.value),
                    'label': f"{c.name} ({c.code})",
                }
                for c in components
            ]
            existing_components = [
                {
                    'component_id': str(sc.salary_component.id),
                    'code': sc.salary_component.code,
                    'name': sc.salary_component.name,
                    'type': sc.salary_component.type,
                    'value_type': sc.value_type,
                    'value': str(sc.value.normalize() if sc.value % 1 == 0 else sc.value),
                }
                for sc in struct.structure_components.all()
            ]
            for errs in form.errors.values():
                for err in errs:
                    messages.error(request, err)
            return render(request, 'payroll/salary_structure_form.html', {
                'structure': struct,
                'components': components,
                'components_json': json.dumps(components_data),
                'existing_components_json': json.dumps(existing_components),
                'is_edit': True,
                'form': form,
            })

        name = form.cleaned_data['name']
        is_active = request.POST.get('is_active') == 'on'
        with transaction.atomic():
            struct.name = name
            struct.is_active = is_active
            struct.save()
            struct.structure_components.all().delete()
            for item in form.parsed_components:
                SalaryStructureComponent.objects.create(
                    salary_structure=struct,
                    salary_component=item['component'],
                    value=item['value'],
                    value_type=item['value_type']
                )

        for warn in form.warnings:
            messages.warning(request, warn)
        messages.success(request, f"Salary structure '{name}' updated successfully.")
        return redirect('payroll:salary_structures')


class SalaryStructureDeleteView(PayrollManagerMixin, View):
    required_permission = 'payroll.delete'
    action_type = 'delete'

    def post(self, request, pk):
        struct = get_object_or_404(SalaryStructure, pk=pk)
        
        if EmployeeSalaryAssignment.objects.filter(salary_structure=struct).exists():
            messages.error(request, f"Cannot delete '{struct.name}': It is assigned to one or more employees.")
        else:
            struct.delete()
            messages.success(request, f"Salary structure '{struct.name}' deleted successfully.")
        return redirect('payroll:salary_structures')


# --- EMPLOYEE SALARY SETUP ---

class EmployeeSalarySetupView(PayrollManagerMixin, ListView):
    model = Employee
    template_name = 'payroll/employee_salary_setup.html'
    context_object_name = 'employees'
    paginate_by = 25

    def get_queryset(self):
        qs = get_scoped_master_employee_queryset(self.request.user, 'payroll.view', 'view').select_related(
            'department', 'branch'
        ).prefetch_related('salary_assignments', 'salary_assignments__salary_structure')
        search = self.request.GET.get('search', '').strip()
        dept_id = self.request.GET.get('department')
        branch_id = self.request.GET.get('branch')
        status = self.request.GET.get('status', 'active')

        if search:
            qs = qs.filter(
                Q(employee_number__icontains=search) |
                Q(first_name__icontains=search) |
                Q(last_name__icontains=search)
            )
        if dept_id:
            qs = qs.filter(department_id=dept_id)
        if branch_id:
            qs = qs.filter(branch_id=branch_id)
        if status == 'active':
            from apps.employees.models import WORKING_STATUSES
            qs = qs.filter(status__in=WORKING_STATUSES, is_suspended=False, is_trashed=False)
        elif status == 'inactive':
            from apps.employees.models import WORKING_STATUSES
            qs = qs.filter(~Q(status__in=WORKING_STATUSES) | Q(is_suspended=True) | Q(is_trashed=True))

        return qs.order_by('employee_number')

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['departments'] = Department.objects.filter(is_active=True)
        ctx['branches'] = Branch.objects.all()
        ctx['structures'] = SalaryStructure.objects.filter(is_active=True)
        ctx['payment_modes'] = PaymentMode.choices
        ctx['selected_dept'] = self.request.GET.get('department', '')
        ctx['selected_branch'] = self.request.GET.get('branch', '')
        ctx['selected_status'] = self.request.GET.get('status', 'active')
        ctx['search'] = self.request.GET.get('search', '')
        
        today = date.today()
        for emp in ctx['employees']:
            active_assign = None
            for assign in emp.salary_assignments.all():
                if assign.effective_from <= today and (assign.effective_to is None or assign.effective_to >= today):
                    active_assign = assign
                    break
            emp.active_salary_assignment = active_assign
            
        return ctx


class EmployeeSalaryAssignmentCreateView(PayrollManagerMixin, View):
    required_permission = 'payroll.add'
    action_type = 'add'

    def post(self, request):
        from apps.payroll.forms import EmployeeSalaryAssignmentForm
        employee_id = request.POST.get('employee_id')
        employee = get_object_or_404(Employee, pk=employee_id)
        if not get_scoped_master_employee_queryset(request.user, 'payroll.add', 'add').filter(pk=employee.pk).exists():
            return HttpResponseForbidden("Permission Denied: Employee is outside your authorized scope.")

        form = EmployeeSalaryAssignmentForm(request.POST, employee=employee)
        if not form.is_valid():
            for errs in form.errors.values():
                for err in errs:
                    messages.error(request, err)
            return redirect('payroll:employee_salary_setup')

        try:
            PayrollService.save_salary_assignment(
                employee=employee,
                salary_structure=form.cleaned_data['salary_structure_id'],
                gross_salary=form.cleaned_data['gross_salary'],
                effective_from=form.cleaned_data['effective_from'],
                effective_to=form.cleaned_data['effective_to'],
                payment_mode=form.cleaned_data['payment_mode'],
                bank_limit=form.cleaned_data['bank_limit'],
            )
        except ValidationError as exc:
            err_msg = '; '.join(exc.messages) if hasattr(exc, 'messages') else str(exc)
            messages.error(request, err_msg)
            return redirect('payroll:employee_salary_setup')

        messages.success(request, f"Salary setup successfully for {employee.get_full_name()}.")
        return redirect('payroll:employee_salary_setup')


class EmployeeSalaryAssignmentUpdateView(PayrollManagerMixin, View):
    required_permission = 'payroll.edit'
    action_type = 'edit'

    def post(self, request, pk):
        from apps.payroll.forms import EmployeeSalaryAssignmentForm
        assign = get_object_or_404(EmployeeSalaryAssignment, pk=pk)
        if not get_scoped_master_employee_queryset(request.user, 'payroll.edit', 'edit').filter(pk=assign.employee_id).exists():
            return HttpResponseForbidden("Permission Denied: Employee is outside your authorized scope.")

        form = EmployeeSalaryAssignmentForm(request.POST, employee=assign.employee, instance=assign)
        if not form.is_valid():
            for errs in form.errors.values():
                for err in errs:
                    messages.error(request, err)
            return redirect('payroll:employee_salary_setup')

        try:
            PayrollService.save_salary_assignment(
                employee=assign.employee,
                salary_structure=form.cleaned_data['salary_structure_id'],
                gross_salary=form.cleaned_data['gross_salary'],
                effective_from=form.cleaned_data['effective_from'],
                effective_to=form.cleaned_data['effective_to'],
                payment_mode=form.cleaned_data['payment_mode'],
                bank_limit=form.cleaned_data['bank_limit'],
                instance=assign,
            )
        except ValidationError as exc:
            err_msg = '; '.join(exc.messages) if hasattr(exc, 'messages') else str(exc)
            messages.error(request, err_msg)
            return redirect('payroll:employee_salary_setup')

        messages.success(request, f"Salary setup updated successfully for {assign.employee.get_full_name()}.")
        return redirect('payroll:employee_salary_setup')


class EmployeeSalaryIncrementView(PayrollManagerMixin, View):
    required_permission = 'payroll.edit'
    action_type = 'edit'

    def post(self, request, pk):
        from apps.payroll.forms import EmployeeSalaryIncrementForm
        assign = get_object_or_404(EmployeeSalaryAssignment, pk=pk)
        if not get_scoped_master_employee_queryset(request.user, 'payroll.edit', 'edit').filter(pk=assign.employee_id).exists():
            return HttpResponseForbidden("Permission Denied: Employee is outside your authorized scope.")

        form = EmployeeSalaryIncrementForm(request.POST, assignment=assign)
        if not form.is_valid():
            for errs in form.errors.values():
                for err in errs:
                    messages.error(request, err)
            return redirect('payroll:employee_salary_setup')

        try:
            new_assign = form.save()
        except ValidationError as exc:
            err_msg = '; '.join(exc.messages) if hasattr(exc, 'messages') else str(exc)
            messages.error(request, err_msg)
            return redirect('payroll:employee_salary_setup')

        messages.success(
            request,
            f"Salary incremented to BDT {new_assign.gross_salary} effective {new_assign.effective_from} for {assign.employee.get_full_name()}."
        )
        return redirect('payroll:employee_salary_setup')


# --- PAYROLL REPORTS HUB ---

class PayrollReportsHubView(PayrollManagerMixin, TemplateView):
    template_name = 'payroll/reports_hub.html'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx['runs'] = PayrollRun.objects.all().order_by('-period_start')
        return ctx


# --- PAYROLL CONFIGURATION CENTER & AI SIMULATION ---

class PayrollConfigurationView(PayrollManagerMixin, View):
    """
    Tenant-scoped Payroll Configuration Center.
    Canonical administrative portal for payroll calculation parameters,
    schedule cutoff dates, proration, and working-day divisors.
    """
    def get_required_permission(self):
        if self.request.method == 'POST':
            self.action_type = 'edit'
            return 'payroll.edit'
        self.action_type = 'view'
        return 'payroll.view'

    def get(self, request, *args, **kwargs):
        from apps.tenants.context import get_user_tenant
        from apps.payroll.configuration_service import PayrollConfigurationService
        from apps.payroll.forms import PayrollConfigurationForm

        tenant = getattr(request, 'tenant', None) or get_user_tenant(request.user)
        config = PayrollConfigurationService.get_active_config(tenant, create_if_missing=True)
        history = PayrollConfigurationService.get_config_history(tenant)
        form = PayrollConfigurationForm(instance=config)

        context = {
            'tenant': tenant,
            'config': config,
            'history': history,
            'form': form,
        }
        return render(request, 'payroll/configuration_center.html', context)

    def post(self, request, *args, **kwargs):
        from apps.tenants.context import get_user_tenant
        from apps.payroll.configuration_service import PayrollConfigurationService
        from apps.payroll.forms import PayrollConfigurationForm
        from apps.accounts.engine import PermissionEngine

        tenant = getattr(request, 'tenant', None) or get_user_tenant(request.user)
        if not tenant:
            raise PermissionDenied("Active tenant context is required.")

        # Verify edit permission (strictly via RBAC, no role-string bypass)
        can_edit = (
            request.user.is_superuser or
            PermissionEngine.evaluate(request.user, 'payroll.edit', action_type='edit').allowed or
            PermissionEngine.evaluate(request.user, 'payroll.update', action_type='edit').allowed
        )
        if not can_edit:
            raise PermissionDenied("You do not have permission to modify payroll configuration.")

        active_config = PayrollConfigurationService.get_active_config(tenant, create_if_missing=True)
        form = PayrollConfigurationForm(request.POST, instance=active_config)

        if form.is_valid():
            saved_config, is_new_version = PayrollConfigurationService.save_or_update_config(
                tenant=tenant,
                user=request.user,
                data=form.cleaned_data
            )
            if is_new_version:
                messages.success(
                    request,
                    f"Saved and activated Payroll Configuration v{saved_config.version}. Previous version archived to preserve historical payroll runs."
                )
            else:
                messages.success(
                    request,
                    f"Payroll Configuration v{saved_config.version} updated successfully."
                )
            return redirect('payroll:payroll_configuration')

        history = PayrollConfigurationService.get_config_history(tenant)
        context = {
            'tenant': tenant,
            'config': active_config,
            'history': history,
            'form': form,
        }
        return render(request, 'payroll/configuration_center.html', context)


class PayrollConfigurationHistoryView(PayrollManagerMixin, View):
    """
    View historical snapshots of past payroll configurations.
    """
    def get(self, request, *args, **kwargs):
        from apps.tenants.context import get_user_tenant
        from apps.payroll.configuration_service import PayrollConfigurationService

        tenant = getattr(request, 'tenant', None) or get_user_tenant(request.user)
        version = request.GET.get('version')
        if version:
            config = PayrollConfigurationService.get_config_by_version(tenant, int(version))
            if not config:
                return JsonResponse({'error': 'Version not found'}, status=404)
            return JsonResponse(config.to_snapshot())

        history = PayrollConfigurationService.get_config_history(tenant)
        return JsonResponse({'history': [c.to_snapshot() for c in history]})


class PayrollConfigurationAISimulateView(View):
    """
    Tenant-scoped, default-denied AI simulation endpoint.
    Executes dry-run payroll calculations without persisting any state to the database.
    """
    def post(self, request, *args, **kwargs):
        from apps.tenants.context import get_user_tenant
        from apps.payroll.configuration_service import PayrollConfigurationService
        from apps.payroll.ai_permissions import AIPayrollPermissionService

        if not request.user or not request.user.is_authenticated:
            return JsonResponse({'error': 'Authentication required'}, status=401)

        tenant = getattr(request, 'tenant', None) or get_user_tenant(request.user)
        if not tenant:
            return JsonResponse({'error': 'Tenant context required'}, status=400)

        # Parse request body overrides if provided
        overrides = {}
        if request.body:
            try:
                payload = json.loads(request.body)
                overrides = payload.get('overrides', {})
                # Forged tenant check: payload cannot specify a different tenant
                req_tid = payload.get('tenant_id')
                if req_tid and int(req_tid) != tenant.id:
                    AIPayrollPermissionService._log_security_event(
                        user=request.user,
                        action='forged_tenant_payload_attempt',
                        reason=f"Payload specified tenant {req_tid} differing from context tenant {tenant.id}."
                    )
                    return JsonResponse({'error': 'Cross-tenant access forbidden'}, status=403)
            except json.JSONDecodeError:
                pass

        try:
            AIPayrollPermissionService.assert_permission(
                user=request.user,
                target_tenant=tenant,
                action=AIPayrollPermissionService.PERM_SIMULATE,
                request_tenant=getattr(request, 'tenant', None)
            )
        except PermissionDenied as e:
            return JsonResponse({'error': str(e)}, status=403)

        simulation = PayrollConfigurationService.simulate_payroll(
            tenant=tenant,
            user=request.user,
            overrides=overrides
        )
        return JsonResponse(simulation)


# --- PAYROLL PAYMENT DESTINATIONS ---

class PayrollPaymentDestinationListView(PayrollManagerMixin, View):
    """
    Tenant-scoped overview of employee payroll payment destinations (Bank, Cash, MFS).
    Masks sensitive account numbers and wallet numbers.
    """
    def get(self, request, *args, **kwargs):
        from apps.employees.models import WORKING_STATUSES
        from apps.payroll.payment_destination_service import PayrollPaymentDestinationService

        employees = get_scoped_master_employee_queryset(request.user, 'payroll.view', 'view').select_related(
            'branch', 'department', 'designation', 'payment_destination'
        ).filter(
            status__in=WORKING_STATUSES,
            is_suspended=False,
            is_trashed=False,
        ).order_by('employee_number')

        query = request.GET.get('q', '').strip()
        if query:
            import re
            clean_digits = re.sub(r'\D', '', query)
            if len(clean_digits) >= 8 and len(query.replace('-', '').replace(' ', '')) == len(clean_digits):
                employees = employees.none()
            else:
                employees = employees.filter(
                    models.Q(first_name__icontains=query) |
                    models.Q(last_name__icontains=query) |
                    models.Q(employee_number__icontains=query)
                )

        page_obj = Paginator(employees, 25).get_page(request.GET.get('page'))
        destinations_data = []
        for emp in page_obj:
            dest_info = PayrollPaymentDestinationService.get_masked_destination(emp)
            destinations_data.append({
                'employee': emp,
                'destination': dest_info,
            })

        return render(request, 'payroll/payment_destinations.html', {
            'destinations_data': destinations_data,
            'page_obj': page_obj,
            'query': query,
        })


class PayrollPaymentDestinationUpdateView(PayrollManagerMixin, View):
    """
    Update employee payroll payment destination with conditional Bank, Cash, or MFS validation.
    """
    def get_required_permission(self):
        if self.request.method == 'POST':
            self.action_type = 'edit'
            return 'payroll.edit'
        self.action_type = 'view'
        return 'payroll.view'

    def get(self, request, employee_id, *args, **kwargs):
        from apps.employees.models import Employee
        from apps.payroll.forms import PayrollPaymentDestinationForm

        employee = get_object_or_404(Employee, pk=employee_id)
        if not get_scoped_master_employee_queryset(request.user, 'payroll.view', 'view').filter(pk=employee.pk).exists():
            raise PermissionDenied("You are not authorized to view this employee's payment destination.")
        form = PayrollPaymentDestinationForm(employee=employee)
        return render(request, 'payroll/payment_destination_edit.html', {
            'employee': employee,
            'form': form,
        })

    def post(self, request, employee_id, *args, **kwargs):
        from apps.employees.models import Employee
        from apps.payroll.forms import PayrollPaymentDestinationForm
        from apps.payroll.payment_destination_service import PayrollPaymentDestinationService

        employee = get_object_or_404(Employee, pk=employee_id)
        if not get_scoped_master_employee_queryset(request.user, 'payroll.edit', 'edit').filter(pk=employee.pk).exists():
            return HttpResponseForbidden("Permission Denied: Employee is outside your authorized scope.")
        form = PayrollPaymentDestinationForm(request.POST, employee=employee)

        if form.is_valid():
            payment_type = form.cleaned_data['payment_type']
            PayrollPaymentDestinationService.save_destination(
                employee=employee,
                payment_type=payment_type,
                data=form.cleaned_data,
                actor=request.user
            )
            messages.success(request, f"Payment destination updated for {employee.get_full_name()} ({employee.employee_number}).")
            return redirect('payroll:payment_destinations')

        return render(request, 'payroll/payment_destination_edit.html', {
            'employee': employee,
            'form': form,
        })

