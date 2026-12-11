import logging

from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse_lazy
from django.views.generic import ListView, CreateView, UpdateView, View
from django.contrib import messages
from django.core.exceptions import PermissionDenied
from django.db import transaction
from apps.accounts.mixins import AdminRequiredMixin
from apps.accounts.engine import PermissionEngine
from apps.accounts.rbac_models import DataScope
from apps.notifications.models import log_audit
from .models import Branch, Holiday
from .forms import BranchForm, HolidayForm
from .utils import build_google_maps_url, validate_coordinates

logger = logging.getLogger(__name__)


def _resolve_user_canonical_branch_id(user):
    emp_profile = getattr(user, 'employee_profile', None)
    if emp_profile:
        cb = getattr(emp_profile, 'canonical_branch', None)
        if cb:
            return cb.id
    emp_master = getattr(user, 'employee_master', None)
    if emp_master and getattr(emp_master, 'branch_id', None):
        return emp_master.branch_id
    return None


def _get_scoped_branch_queryset(request, base_qs=None):
    qs = base_qs if base_qs is not None else Branch.objects.all()
    user = request.user
    eval_res = getattr(request, 'resolved_permission_result', None)

    if eval_res is not None:
        if eval_res.data_scope in (DataScope.GLOBAL, DataScope.COMPANY):
            return qs
        if eval_res.data_scope == DataScope.BRANCH:
            branch_id = _resolve_user_canonical_branch_id(user)
            return qs.filter(pk=branch_id) if branch_id else qs.none()
        # DEPARTMENT / TEAM / OWN cannot widen to branch-wide administration
        return qs.none()

    if user.is_superuser:
        return qs
    return qs.none()


def _has_branch_action_perm(user, codename, action_type, required_scope=DataScope.BRANCH):
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    return PermissionEngine.evaluate(
        user,
        codename,
        required_scope=required_scope,
        action_type=action_type,
    ).allowed


def _audit_branch_change(request, action, branch, summary, metadata=None):
    def _write():
        try:
            log_audit(
                request,
                action,
                target=branch,
                summary=f"Branch #{branch.pk} ({branch.name}): {summary}",
                metadata=metadata or {},
            )
        except Exception:
            logger.exception(
                "Failed to record branch audit log action=%s branch_id=%s actor_id=%s",
                action,
                getattr(branch, 'pk', None),
                getattr(getattr(request, 'user', None), 'id', None),
            )
    transaction.on_commit(_write)


class BranchListView(AdminRequiredMixin, ListView):
    required_permission = 'branches.view'
    required_scope = DataScope.BRANCH
    action_type = 'view'
    model = Branch
    template_name = 'branches/branch_list.html'
    context_object_name = 'branches'
    
    def get_queryset(self):
        queryset = _get_scoped_branch_queryset(
            self.request,
            super().get_queryset().select_related('schedule'),
        )
        search_query = self.request.GET.get('search', '')
        status_filter = self.request.GET.get('status', '')

        if search_query:
            queryset = queryset.filter(name__icontains=search_query)
            
        if status_filter == 'active':
            queryset = queryset.filter(is_active=True)
        elif status_filter == 'inactive':
            queryset = queryset.filter(is_active=False)
            
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['search'] = self.request.GET.get('search', '')
        context['status'] = self.request.GET.get('status', '')
        context['can_add_branch'] = _has_branch_action_perm(
            self.request.user, 'branches.add', 'add', required_scope=DataScope.COMPANY
        )
        context['can_edit_branch'] = _has_branch_action_perm(
            self.request.user, 'branches.edit', 'edit', required_scope=DataScope.BRANCH
        )
        context['can_delete_branch'] = _has_branch_action_perm(
            self.request.user, 'branches.delete', 'delete', required_scope=DataScope.BRANCH
        )
        for b in context.get('branches', []):
            ok, _, _, _ = validate_coordinates(b.latitude, b.longitude)
            b.is_location_configured = ok
            b.maps_url = build_google_maps_url(b.latitude, b.longitude)
        return context

class BranchCreateView(AdminRequiredMixin, CreateView):
    required_permission = 'branches.add'
    required_scope = DataScope.COMPANY
    action_type = 'add'
    model = Branch
    form_class = BranchForm
    template_name = 'branches/branch_form.html'
    success_url = reverse_lazy('branches:branch_list')

    def form_valid(self, form):
        response = super().form_valid(form)
        _audit_branch_change(
            self.request,
            'branch_created',
            self.object,
            f"lat={self.object.latitude}, lng={self.object.longitude}, radius={self.object.radius_meters}m, active={self.object.is_active}",
            metadata={
                'latitude': str(self.object.latitude),
                'longitude': str(self.object.longitude),
                'radius_meters': self.object.radius_meters,
                'is_active': self.object.is_active,
            },
        )
        messages.success(self.request, 'Branch created successfully.')
        return response

class BranchEditView(AdminRequiredMixin, UpdateView):
    required_permission = 'branches.edit'
    required_scope = DataScope.BRANCH
    action_type = 'edit'
    model = Branch
    form_class = BranchForm
    template_name = 'branches/branch_form.html'
    success_url = reverse_lazy('branches:branch_list')

    def get_queryset(self):
        return _get_scoped_branch_queryset(self.request, super().get_queryset())

    def get_object(self, queryset=None):
        pk = self.kwargs.get(self.pk_url_kwarg)
        branch = get_object_or_404(Branch, pk=pk)
        if not _get_scoped_branch_queryset(self.request, Branch.objects.filter(pk=branch.pk)).exists():
            raise PermissionDenied('You do not have permission to edit this branch.')
        return branch

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        saved_maps_url = build_google_maps_url(self.object.latitude, self.object.longitude)
        context['saved_maps_url'] = saved_maps_url
        context['is_location_configured'] = bool(saved_maps_url)
        return context

    def form_valid(self, form):
        changed = ', '.join(form.changed_data) if form.changed_data else 'no fields changed'
        response = super().form_valid(form)
        _audit_branch_change(
            self.request,
            'branch_updated',
            self.object,
            f"changed=[{changed}] lat={self.object.latitude}, lng={self.object.longitude}, radius={self.object.radius_meters}m, active={self.object.is_active}",
            metadata={
                'changed': form.changed_data,
                'latitude': str(self.object.latitude),
                'longitude': str(self.object.longitude),
                'radius_meters': self.object.radius_meters,
                'is_active': self.object.is_active,
            },
        )
        messages.success(self.request, 'Branch updated successfully.')
        return response

class BranchDeleteView(AdminRequiredMixin, View):
    required_permission = 'branches.delete'
    required_scope = DataScope.BRANCH
    action_type = 'delete'

    def post(self, request, pk):
        branch = get_object_or_404(Branch, pk=pk)
        if not _get_scoped_branch_queryset(request, Branch.objects.filter(pk=branch.pk)).exists():
            raise PermissionDenied('You do not have permission to deactivate this branch.')
        branch.is_active = False
        branch.save()
        _audit_branch_change(
            request,
            'branch_deactivated',
            branch,
            "is_active=False",
            metadata={'is_active': False},
        )
        messages.success(request, f'Branch "{branch.name}" was deactivated.')
        return redirect('branches:branch_list')

class HolidayListView(AdminRequiredMixin, ListView):
    required_permission = 'branches.view'
    action_type = 'view'
    model = Holiday
    template_name = 'branches/holiday_list.html'
    context_object_name = 'holidays'
    paginate_by = 15

    def get_queryset(self):
        queryset = super().get_queryset().select_related('branch')
        search_query = self.request.GET.get('search', '')
        branch_filter = self.request.GET.get('branch', '')

        if search_query:
            queryset = queryset.filter(name__icontains=search_query)

        if branch_filter:
            queryset = queryset.filter(branch_id=branch_filter)

        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['search'] = self.request.GET.get('search', '')
        context['branch_filter'] = self.request.GET.get('branch', '')
        
        from apps.branches.utils import get_cached_branches
        context['branches'] = get_cached_branches()
        return context

class HolidayCreateView(AdminRequiredMixin, CreateView):
    required_permission = 'branches.add'
    action_type = 'add'
    model = Holiday
    form_class = HolidayForm
    template_name = 'branches/holiday_form.html'
    success_url = reverse_lazy('branches:holiday_list')

    def form_valid(self, form):
        messages.success(self.request, 'Holiday created successfully.')
        return super().form_valid(form)

class HolidayEditView(AdminRequiredMixin, UpdateView):
    required_permission = 'branches.edit'
    action_type = 'edit'
    model = Holiday
    form_class = HolidayForm
    template_name = 'branches/holiday_form.html'
    success_url = reverse_lazy('branches:holiday_list')

    def form_valid(self, form):
        messages.success(self.request, 'Holiday updated successfully.')
        return super().form_valid(form)

class HolidayDeleteView(AdminRequiredMixin, View):
    required_permission = 'branches.delete'
    action_type = 'delete'

    def post(self, request, pk):
        holiday = get_object_or_404(Holiday, pk=pk)
        name = holiday.name
        holiday.delete()
        messages.success(request, f'Holiday "{name}" deleted successfully.')
        return redirect('branches:holiday_list')
