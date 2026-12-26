import json
from fieldtrack.hx import changed, hx, wants_row
from fieldtrack.redirects import came_from
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render, redirect, get_object_or_404
from django.views.generic import ListView, DetailView, CreateView, UpdateView, View, TemplateView
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.contrib import messages
from apps.attendance.sync_utils import parse_and_validate_client_time
from apps.accounts.mixins import AdminRequiredMixin, ManageRecordsMixin, RoleRequiredMixin, StaffRequiredMixin
from apps.accounts.rbac_models import DataScope
from apps.employees.models import EmployeeProfile
from .models import LeaveType, LeaveBalance, LeaveRequest
from .forms import LeaveRequestForm, LeaveTypeForm, AdminLeaveRequestRescheduleForm

def _get_profile(user):
    if not user or not user.is_authenticated:
        return None
    if hasattr(user, 'employee_profile') and user.employee_profile:
        return user.employee_profile
    from apps.employees.hr_resolver import get_canonical_employee
    canonical_emp = get_canonical_employee(user)
    if canonical_emp:
        if hasattr(canonical_emp, 'employee_profile'):
            return canonical_emp.employee_profile
        from apps.employees.models import EmployeeProfile
        if isinstance(canonical_emp, EmployeeProfile):
            return canonical_emp
    return None


def get_effective_leave_scope(user, permission_code='leave.view'):
    if not user or not user.is_authenticated:
        return None
    if user.is_superuser:
        from apps.accounts.rbac_models import DataScope
        return DataScope.GLOBAL
    from apps.accounts.engine import PermissionEngine
    from apps.accounts.rbac_models import DataScope
    if permission_code == 'leave.approve':
        action_type = 'approve'
    elif permission_code == 'leave.edit':
        action_type = 'edit'
    elif permission_code == 'reports.export':
        action_type = 'export'
    else:
        action_type = 'view'
    eval_res = PermissionEngine.evaluate(user, permission_code, action_type=action_type)
    if eval_res.allowed:
        return eval_res.data_scope
    if getattr(user, 'role', '') in ('admin', 'system_owner', 'super_admin'):
        return DataScope.GLOBAL
    if getattr(user, 'role', '') == 'manager':
        return DataScope.BRANCH
    return None


def get_scoped_employee_queryset(user, permission_code='leave.view'):
    from apps.accounts.rbac_models import DataScope
    from apps.employees.models import EmployeeProfile
    from django.db.models import Q

    scope = get_effective_leave_scope(user, permission_code=permission_code)
    if scope is None:
        return EmployeeProfile.objects.none()

    if scope in (DataScope.GLOBAL, DataScope.COMPANY):
        return EmployeeProfile.objects.all()

    profile = _get_profile(user)
    if not profile:
        return EmployeeProfile.objects.none()

    if scope == DataScope.BRANCH:
        if profile.branch_id or (profile.master_employee_id and profile.master_employee.branch_id):
            branch_id = profile.branch_id or profile.master_employee.branch_id
            return EmployeeProfile.objects.filter(
                Q(branch_id=branch_id) | Q(master_employee__branch_id=branch_id)
            ).distinct()
        return EmployeeProfile.objects.none()

    if scope == DataScope.DEPARTMENT:
        dept_name = profile.canonical_department
        if dept_name:
            return EmployeeProfile.objects.filter(
                Q(master_employee__department__name=dept_name) |
                Q(department=dept_name)
            ).distinct()
        return EmployeeProfile.objects.none()

    if scope == DataScope.TEAM:
        from apps.projects.models import Project
        managed_projects = Project.objects.filter(project_managers=profile)
        team_q = (
            Q(master_employee__reporting_manager__user=user) |
            Q(site_engineer_projects__in=managed_projects) |
            Q(assigned_tasks__project__in=managed_projects)
        )
        if getattr(profile, 'master_employee_id', None):
            team_q |= Q(master_employee__reporting_manager_id=profile.master_employee_id)
            from apps.employees.hierarchy_services import OrgHierarchyService
            sub_ids = list(OrgHierarchyService.get_all_subordinates(profile.master_employee).values_list('id', flat=True))
            if sub_ids:
                team_q |= Q(master_employee_id__in=sub_ids)
        return EmployeeProfile.objects.filter(team_q).distinct()

    if scope == DataScope.OWN:
        return EmployeeProfile.objects.filter(pk=profile.pk)

    return EmployeeProfile.objects.none()


def get_scoped_leave_requests(user, permission_code='leave.view'):
    from apps.accounts.rbac_models import DataScope
    from .models import LeaveRequest

    scope = get_effective_leave_scope(user, permission_code=permission_code)
    if scope is None:
        return LeaveRequest.objects.none()

    if scope in (DataScope.GLOBAL, DataScope.COMPANY):
        return LeaveRequest.objects.all()

    profile = _get_profile(user)
    if not profile:
        return LeaveRequest.objects.none()

    if scope == DataScope.BRANCH:
        if profile.branch_id or (profile.master_employee_id and profile.master_employee.branch_id):
            branch_id = profile.branch_id or profile.master_employee.branch_id
            from django.db.models import Q
            return LeaveRequest.objects.filter(
                Q(employee__branch_id=branch_id) | Q(employee__master_employee__branch_id=branch_id)
            ).distinct()
        return LeaveRequest.objects.none()

    if scope in (DataScope.TEAM, DataScope.DEPARTMENT):
        scoped_emps = get_scoped_employee_queryset(user, permission_code=permission_code)
        return LeaveRequest.objects.filter(employee__in=scoped_emps)

    if scope == DataScope.OWN:
        return LeaveRequest.objects.filter(employee=profile)

    return LeaveRequest.objects.none()


class StaffOrManagerMixin(RoleRequiredMixin):
    allowed_roles = ['staff', 'manager', 'employee']
    required_permission = 'leave.view'
    action_type = 'view'

# ==============================================================================
# Admin Views
# ==============================================================================

class AdminLeaveDashboardView(AdminRequiredMixin, ListView):
    required_permission = 'leave.view'
    action_type = 'view'
    model = LeaveRequest
    template_name = 'admin_panel/leave/request_list.html'
    context_object_name = 'requests'
    paginate_by = 15

    def get_scoped_base_queryset(self):
        return get_scoped_leave_requests(self.request.user)

    def get_queryset(self):
        base_qs = self.get_scoped_base_queryset()
        status = self.request.GET.get('status')
        branch_id = self.request.GET.get('branch')
        emp_id = self.request.GET.get('employee')

        from apps.accounts.rbac_models import DataScope
        scope = get_effective_leave_scope(self.request.user)
        is_global = self.request.user.is_superuser or scope in (DataScope.GLOBAL, DataScope.COMPANY)

        queryset = base_qs.select_related('employee', 'employee__branch', 'leave_type')

        if is_global:
            if branch_id:
                queryset = queryset.filter(employee__branch_id=branch_id)
            if emp_id:
                queryset = queryset.filter(employee_id=emp_id)
        else:
            if emp_id:
                queryset = queryset.filter(employee_id=emp_id)

        if status in ['pending', 'approved', 'rejected']:
            queryset = queryset.filter(status=status)
        from django.db.models import Case, When
        return queryset.order_by(Case(When(status='pending', then=0), default=1), '-requested_at')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from apps.workflow.services import prefetch_workflow_timelines
        context[self.context_object_name] = prefetch_workflow_timelines(context[self.context_object_name])
        base_qs = self.get_scoped_base_queryset()
        context['pending_count'] = base_qs.filter(status='pending').count()
        context['approved_count'] = base_qs.filter(status='approved').count()
        context['rejected_count'] = base_qs.filter(status='rejected').count()
        context['current_status'] = self.request.GET.get('status', 'all')
        return context

    def get(self, request, *args, **kwargs):
        self.object_list = self.get_queryset()
        context = self.get_context_data()
        if request.headers.get('HX-Request') == 'true':
            return render(request, 'admin_panel/leave/partials/request_list_partial.html', context)
        return self.render_to_response(context)

class BaseProcessLeaveRequestView(View):
    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect('/login/')

        from apps.accounts.engine import PermissionEngine
        res = PermissionEngine.evaluate(request.user, 'leave.approve', action_type='approve')
        if not (res.allowed or request.user.is_superuser):
            from django.http import HttpResponseForbidden
            from django.template.loader import render_to_string
            content = render_to_string('cotton/permission_denied_hx.html', {'message': 'You do not have permission to approve leave requests.'}, request=request)
            return HttpResponseForbidden(content, content_type='text/html')

        from apps.attendance.scoping import can_manage_employee
        leave_request = LeaveRequest.objects.select_related('employee').filter(pk=kwargs.get('pk')).first()
        if not leave_request or not can_manage_employee(request.user, leave_request.employee, 'leave.approve', 'approve'):
            from django.http import HttpResponseForbidden
            return HttpResponseForbidden("You do not have permission to process leave requests outside your scope.")

        return super().dispatch(request, *args, **kwargs)

    def answer(self, request, leave_request):
        if not wants_row(request):
            return redirect(came_from(request) or 'leave:admin_dashboard')
        from apps.workflow.services import prefetch_workflow_timelines
        rows = get_scoped_leave_requests(request.user)
        requests = prefetch_workflow_timelines(rows.select_related('employee', 'employee__branch', 'leave_type').filter(pk=leave_request.pk))
        return changed(request, render(request, 'admin_panel/leave/partials/request_row.html', {'req': requests[0], 'swapped': True}) if requests else HttpResponse(),
                       counts={f'leave-{status}': rows.filter(status=status).count() for status in ('pending', 'approved', 'rejected')})

class ApproveLeaveRequestView(BaseProcessLeaveRequestView):
    def post(self, request, pk):
        from django.db import transaction
        with transaction.atomic():
            leave_request = get_object_or_404(LeaveRequest.objects.select_for_update(), pk=pk)
            wf_instance = leave_request.workflow_instance
            if wf_instance and not wf_instance.completed_at:
                from apps.workflow.services import record_action
                try:
                    record_action(wf_instance, request.user, 'approve', 'Approved via view')
                    messages.success(request, f"Leave request for {leave_request.employee.full_name} has been processed.")
                except ValueError as e:
                    messages.error(request, str(e))
            else:
                if leave_request.status in ('pending', 'manager_approved', 'returned'):
                    leave_request.status = 'approved'
                    leave_request.reviewed_by = request.user
                    leave_request.reviewed_at = timezone.now()
                    leave_request.save()
                    messages.success(request, f"Leave request for {leave_request.employee.full_name} has been approved.")
                else:
                    messages.error(request, "This request has already been processed.")
        from apps.accounts.context_processors import invalidate_pending_leave_cache
        invalidate_pending_leave_cache()
        return self.answer(request, leave_request)

class RejectLeaveRequestView(BaseProcessLeaveRequestView):
    def post(self, request, pk):
        from django.db import transaction
        with transaction.atomic():
            leave_request = get_object_or_404(LeaveRequest.objects.select_for_update(), pk=pk)
            wf_instance = leave_request.workflow_instance
            if wf_instance and not wf_instance.completed_at:
                from apps.workflow.services import record_action
                try:
                    record_action(wf_instance, request.user, 'reject', 'Rejected via view')
                    messages.success(request, f"Leave request for {leave_request.employee.full_name} has been processed.")
                except ValueError as e:
                    messages.error(request, str(e))
            else:
                if leave_request.status in ('pending', 'manager_approved', 'returned'):
                    leave_request.status = 'rejected'
                    leave_request.reviewed_by = request.user
                    leave_request.reviewed_at = timezone.now()
                    leave_request.save()
                    messages.success(request, f"Leave request for {leave_request.employee.full_name} has been rejected.")
                else:
                    messages.error(request, "This request has already been processed.")
        from apps.accounts.context_processors import invalidate_pending_leave_cache
        invalidate_pending_leave_cache()
        return self.answer(request, leave_request)

class ReturnLeaveRequestView(BaseProcessLeaveRequestView):
    def post(self, request, pk):
        from django.db import transaction
        with transaction.atomic():
            leave_request = get_object_or_404(LeaveRequest.objects.select_for_update(), pk=pk)
            wf_instance = leave_request.workflow_instance
            if wf_instance and not wf_instance.completed_at:
                from apps.workflow.services import record_action
                try:
                    record_action(wf_instance, request.user, 'return', 'Returned via view')
                    messages.success(request, f"Leave request for {leave_request.employee.full_name} has been returned.")
                except ValueError as e:
                    messages.error(request, str(e))
            else:
                messages.error(request, "This request cannot be returned.")
        from apps.accounts.context_processors import invalidate_pending_leave_cache
        invalidate_pending_leave_cache()
        return self.answer(request, leave_request)

class AdminEmployeeBalancesView(AdminRequiredMixin, ListView):
    required_permission = 'leave.view'
    action_type = 'view'
    model = EmployeeProfile
    template_name = 'admin_panel/leave/employee_balances.html'
    context_object_name = 'employees'
    paginate_by = 25

    def get_queryset(self):
        base_qs = get_scoped_employee_queryset(self.request.user)
        branch_id = self.request.GET.get('branch')

        from apps.accounts.rbac_models import DataScope
        scope = get_effective_leave_scope(self.request.user)
        is_global = self.request.user.is_superuser or scope in (DataScope.GLOBAL, DataScope.COMPANY)

        qs = base_qs.filter(is_active=True)
        if is_global and branch_id:
            qs = qs.filter(branch_id=branch_id)
        if self.one_employee():
            qs = qs.filter(pk=self.one_employee())

        return qs.select_related('branch', 'user').prefetch_related('leave_balances', 'leave_rules').order_by('full_name')

    def one_employee(self):
        """The summary of one person, loaded into the dialog when it is opened."""
        employee = self.request.GET.get('employee', '')
        return int(employee) if employee.isdigit() and self.request.headers.get('HX-Request') else None

    def get_template_names(self):
        return ['admin_panel/leave/partials/employee_balance.html'] if self.one_employee() else super().get_template_names()

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        year = self.request.GET.get('year', timezone.localdate().year)
        try:
            year = int(year)
        except ValueError:
            year = timezone.localdate().year

        from .models import get_cached_leave_types
        leave_types = get_cached_leave_types()
        employee_balances = {}

        for emp in context['employees']:
            balances = []
            for lt in leave_types:
                balance = next((b for b in emp.leave_balances.all() if b.leave_type_id == lt.id and b.year == year), None)
                if balance:
                    balances.append({
                        'type': lt,
                        'total': balance.total_days,
                        'used': balance.used_days,
                        'remaining': balance.remaining_days
                    })
                else:
                    rule = next((r for r in emp.leave_rules.all() if r.leave_type_id == lt.id), None)
                    limit = rule.days_per_year if rule else lt.default_days_per_year
                    balances.append({
                        'type': lt,
                        'total': limit,
                        'used': 0,
                        'remaining': limit
                    })
            employee_balances[emp.id] = balances

        context.update({
            'employee_balances': employee_balances,
            'leave_types': leave_types,
            'year': year,
            'available_years': range(timezone.localdate().year - 2, timezone.localdate().year + 3)
        })
        return context

class AdminEmployeeBalanceDetailView(AdminRequiredMixin, DetailView):
    required_permission = 'leave.view'
    action_type = 'view'
    model = EmployeeProfile
    template_name = 'admin_panel/leave/employee_balance_detail.html'
    context_object_name = 'employee'
    pk_url_kwarg = 'employee_id'

    def get_queryset(self):
        return get_scoped_employee_queryset(self.request.user).select_related('branch', 'user')

    def get_object(self, queryset=None):
        from django.core.exceptions import PermissionDenied
        from django.http import Http404
        emp_id = self.kwargs.get(self.pk_url_kwarg)
        qs = self.get_queryset()
        obj = qs.filter(pk=emp_id).first()
        if obj:
            return obj
        if EmployeeProfile.objects.filter(pk=emp_id).exists():
            raise PermissionDenied("You do not have permission to view this employee's leave balance.")
        raise Http404("Employee profile not found.")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        year = self.request.GET.get('year', timezone.localdate().year)
        try:
            year = int(year)
        except ValueError:
            year = timezone.localdate().year

        leave_types = LeaveType.objects.all()
        balances_map = {b.leave_type_id: b for b in LeaveBalance.objects.filter(employee=self.object, year=year).select_related('leave_type')}
        from apps.employees.models import EmployeeLeaveRule
        rules_map = {r.leave_type_id: r for r in EmployeeLeaveRule.objects.filter(employee=self.object)}
        balances = []
        for lt in leave_types:
            if lt.id in balances_map:
                balances.append(balances_map[lt.id])
            else:
                rule = rules_map.get(lt.id)
                limit = rule.days_per_year if rule else lt.default_days_per_year
                balances.append({
                    'leave_type': lt,
                    'total_days': limit,
                    'used_days': 0,
                    'remaining_days': limit
                })

        scoped_requests = get_scoped_leave_requests(self.request.user)
        history = scoped_requests.filter(employee=self.object).select_related('leave_type').order_by('-requested_at')

        context.update({
            'back_url': reverse('leave:admin_balances'),
            'balances': balances,
            'history': history,
            'year': year,
            'available_years': range(timezone.localdate().year - 2, timezone.localdate().year + 3)
        })
        return context

class AdminLeaveTypesView(AdminRequiredMixin, ListView):
    required_permission = 'leave.view'
    action_type = 'view'
    model = LeaveType
    template_name = 'admin_panel/leave/leave_types.html'
    context_object_name = 'leave_types'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['form'] = LeaveTypeForm()
        return context

class AdminLeaveTypeCreateView(AdminRequiredMixin, CreateView):
    required_scope = DataScope.COMPANY  # leave types apply to every branch
    required_permission = 'leave.add'
    action_type = 'add'
    model = LeaveType
    form_class = LeaveTypeForm
    template_name = 'admin_panel/leave/leave_type_form.html'
    success_url = reverse_lazy('leave:admin_leave_types')

    def form_valid(self, form):
        messages.success(self.request, f"Leave type '{form.cleaned_data['name']}' created successfully.")
        response = super().form_valid(form)
        from apps.accounts.context_processors import invalidate_pending_leave_cache
        invalidate_pending_leave_cache()
        next_url = self.request.GET.get('next') or self.request.POST.get('next')
        from django.utils.http import url_has_allowed_host_and_scheme
        if next_url and url_has_allowed_host_and_scheme(url=next_url, allowed_hosts={self.request.get_host()}):
            from django.shortcuts import redirect
            return redirect(next_url)
        return response


class AdminLeaveTypeUpdateView(AdminRequiredMixin, UpdateView):
    required_scope = DataScope.COMPANY
    required_permission = 'leave.edit'
    action_type = 'edit'
    model = LeaveType
    form_class = LeaveTypeForm
    template_name = 'admin_panel/leave/leave_type_form.html'
    success_url = reverse_lazy('leave:admin_leave_types')

    def get_template_names(self):
        if self.request.headers.get('HX-Request') == 'true':
            return ['admin_panel/leave/partials/edit_drawer.html']
        return [self.template_name]

    def form_valid(self, form):
        messages.success(self.request, f"Leave type '{form.cleaned_data['name']}' updated successfully.")
        response = super().form_valid(form)
        from apps.accounts.context_processors import invalidate_pending_leave_cache
        invalidate_pending_leave_cache()
        if self.request.headers.get('HX-Request') == 'true':
            from django.http import HttpResponse
            return hx(refresh=True, close_modal=True)
        next_url = self.request.GET.get('next') or self.request.POST.get('next')
        from django.utils.http import url_has_allowed_host_and_scheme
        if next_url and url_has_allowed_host_and_scheme(url=next_url, allowed_hosts={self.request.get_host()}):
            from django.shortcuts import redirect
            return redirect(next_url)
        return response


class AdminLeaveTypeDeleteView(AdminRequiredMixin, View):
    required_scope = DataScope.COMPANY
    required_permission = 'leave.delete'
    action_type = 'delete'

    def post(self, request, pk):
        leave_type = get_object_or_404(LeaveType, pk=pk)
        name = leave_type.name
        leave_type.is_active = False
        leave_type.save()
        messages.success(request, f"Leave type '{name}' deactivated successfully.")
        return redirect('leave:admin_leave_types')

# ==============================================================================
# Staff (Employee) Views
# ==============================================================================

class StaffLeaveDashboardView(StaffOrManagerMixin, TemplateView):
    template_name = 'staff/leave/dashboard.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        employee = _get_profile(self.request.user)
        year = timezone.localdate().year

        if employee:
            leave_types = LeaveType.objects.all()
            balances = []
            for lt in leave_types:
                balance = LeaveBalance.objects.filter(employee=employee, leave_type=lt, year=year).first()
                if balance:
                    balances.append(balance)
                else:
                    from apps.employees.models import EmployeeLeaveRule
                    rule = EmployeeLeaveRule.objects.filter(employee=employee, leave_type=lt).first()
                    limit = rule.days_per_year if rule else lt.default_days_per_year
                    # Provide an object-like wrapper matching LeaveBalance interface
                    class MockBalance:
                        def __init__(self, lt, total):
                            self.leave_type = lt
                            self.total_days = total
                            self.used_days = 0
                            self.remaining_days = total
                    balances.append(MockBalance(lt, limit))

            history = LeaveRequest.objects.filter(employee=employee).select_related('leave_type').order_by('-requested_at')
        else:
            balances = []
            history = []

        total_leave_left = sum(getattr(b, 'remaining_days', 0) for b in balances)
        context.update({
            'employee': employee,
            'balances': balances,
            'history': history,
            'year': year,
            'total_leave_left': total_leave_left,
        })
        return context

class StaffLeaveRequestCreateView(StaffOrManagerMixin, CreateView):
    model = LeaveRequest
    form_class = LeaveRequestForm
    template_name = 'staff/leave/request_form.html'
    success_url = reverse_lazy('leave:staff_dashboard')

    def dispatch(self, request, *args, **kwargs):
        master = getattr(request.user, 'employee_master', None)
        if not master and hasattr(request.user, 'employee_profile') and request.user.employee_profile.master_employee:
            master = request.user.employee_profile.master_employee
        if master and (master.is_suspended or master.business_status == 'suspended'):
            from django.core.exceptions import PermissionDenied
            raise PermissionDenied("Your account is suspended. You cannot submit leave requests.")
        return super().dispatch(request, *args, **kwargs)

    def get_initial(self):
        initial = super().get_initial()
        date_str = self.request.GET.get('date')
        if date_str:
            initial['start_date'] = date_str
            initial['end_date'] = date_str
        return initial

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['employee'] = _get_profile(self.request.user)
        
        content_type = self.request.content_type or ''
        if 'application/json' in content_type and self.request.method in ('POST', 'PUT'):
            try:
                import json
                kwargs['data'] = json.loads(self.request.body)
            except (json.JSONDecodeError, ValueError):
                pass
        return kwargs

    def post(self, request, *args, **kwargs):
        content_type = request.content_type or ''
        if 'application/json' in content_type:
            try:
                data = json.loads(request.body)
            except (json.JSONDecodeError, ValueError):
                data = request.POST
        else:
            data = request.POST

        sync_uuid = data.get('sync_uuid')
        if sync_uuid:
            existing = LeaveRequest.objects.filter(sync_uuid=sync_uuid).first()
            if existing:
                if 'application/json' in content_type or request.headers.get('x-requested-with') == 'XMLHttpRequest':
                    return JsonResponse({'success': True, 'id': existing.id})
                messages.success(request, "Your leave request has been submitted successfully.")
                return redirect(self.success_url)
        return super().post(request, *args, **kwargs)

    def form_valid(self, form):
        employee = _get_profile(self.request.user)
        if not employee:
            messages.error(self.request, "You do not have an active Employee Profile.")
            return redirect('leave:staff_dashboard')
            
        form.instance.employee = employee
        form.instance.status = 'pending'

        content_type = self.request.content_type or ''
        if 'application/json' in content_type:
            try:
                data = json.loads(self.request.body)
            except (json.JSONDecodeError, ValueError):
                data = self.request.POST
        else:
            data = self.request.POST

        sync_uuid = data.get('sync_uuid')
        if sync_uuid:
            form.instance.sync_uuid = sync_uuid

        client_event_time_str = data.get('client_event_time')
        client_time = parse_and_validate_client_time(client_event_time_str)

        if client_time:
            form.instance.client_event_time = client_time
            form.instance.synced_at = timezone.now()

        response = super().form_valid(form)
        from apps.accounts.context_processors import invalidate_pending_leave_cache
        invalidate_pending_leave_cache()

        if client_time:
            LeaveRequest.objects.filter(pk=form.instance.pk).update(requested_at=client_time)

        if 'application/json' in content_type or self.request.headers.get('x-requested-with') == 'XMLHttpRequest':
            return JsonResponse({'success': True, 'id': form.instance.id})

        messages.success(self.request, "Your leave request has been submitted successfully.")
        return response


class RescheduleLeaveRequestView(AdminRequiredMixin, ManageRecordsMixin, UpdateView):
    required_permission = 'leave.edit'
    action_type = 'edit'
    model = LeaveRequest
    form_class = AdminLeaveRequestRescheduleForm
    template_name = 'admin_panel/leave/reschedule_form.html'

    def form_valid(self, form):
        form.instance.reviewed_by = self.request.user
        form.instance.reviewed_at = timezone.now()
        
        response = super().form_valid(form)
        from apps.accounts.context_processors import invalidate_pending_leave_cache
        invalidate_pending_leave_cache()
        
        messages.success(
            self.request,
            f"Leave request for {self.object.employee.full_name} rescheduled to "
            f"{self.object.start_date}–{self.object.end_date}."
        )
        return response

    def get_success_url(self):
        return reverse_lazy('leave:admin_dashboard')


class CancelLeaveRequestView(StaffOrManagerMixin, View):
    def post(self, request, pk):
        from django.db import transaction
        with transaction.atomic():
            leave_request = get_object_or_404(LeaveRequest.objects.select_for_update(), pk=pk)

            # Verify ownership
            if leave_request.employee.user != request.user:
                messages.error(request, "You do not have permission to cancel this request.")
                return redirect('leave:staff_dashboard')

            # Verify status eligibility
            if leave_request.status not in ('pending', 'manager_approved', 'returned'):
                messages.error(request, f"This request cannot be cancelled because it is already {leave_request.status}.")
                return redirect('leave:staff_dashboard')

            wf_instance = leave_request.workflow_instance
            if wf_instance:
                if not wf_instance.completed_at:
                    from apps.workflow.services import cancel_workflow
                    try:
                        cancel_workflow(wf_instance, request.user, 'Cancelled by requester')
                    except Exception as e:
                        messages.error(request, f"Failed to cancel workflow: {str(e)}")
                        return redirect('leave:staff_dashboard')
                else:
                    messages.error(request, "The workflow has already completed.")
                    return redirect('leave:staff_dashboard')

            # Transition leave request status to cancelled
            leave_request.status = 'cancelled'
            leave_request.save()
            from apps.accounts.context_processors import invalidate_pending_leave_cache
            invalidate_pending_leave_cache()
            messages.success(request, "Your leave request has been cancelled.")

            return redirect('leave:staff_dashboard')
