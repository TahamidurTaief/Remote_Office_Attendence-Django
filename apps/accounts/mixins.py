from django.contrib.auth.mixins import AccessMixin
from django.core.exceptions import PermissionDenied
from django.http import HttpResponseForbidden
from django.template.loader import render_to_string
from apps.accounts.engine import PermissionEngine


class RBACPermissionRequiredMixin(AccessMixin):
    """
    Evaluates dynamic permissions via PermissionEngine as the single source of truth.
    Never relies on role name strings, allowed_roles, or guessed permissions.
    Fails closed with HTTP 403 when permission is missing or denied.
    Redirects unauthenticated users to login (302).
    """
    required_permission = None
    required_scope = None
    action_type = 'view'

    def handle_no_permission(self):
        if not self.request.user.is_authenticated:
            return super().handle_no_permission()

        if self.request.headers.get('HX-Request'):
            content = render_to_string(
                'cotton/permission_denied_hx.html',
                {'message': 'You do not have permission to perform this action.'},
                request=self.request
            )
            response = HttpResponseForbidden(content, content_type='text/html')
            response['HX-Reswap'] = 'none'
            return response

        if self.request.content_type == 'application/json' or self.request.headers.get('Accept') == 'application/json':
            from django.http import JsonResponse
            return JsonResponse({'status': 'error', 'message': 'You do not have permission to perform this action.'}, status=403)

        content = render_to_string(
            'cotton/permission_denied_hx.html',
            {'message': 'You do not have permission to access this resource.'},
            request=self.request
        )
        return HttpResponseForbidden(content, content_type='text/html')

    def get_required_permission(self):
        return self.required_permission

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()

        if request.user.is_superuser:
            return super().dispatch(request, *args, **kwargs)

        perm = self.get_required_permission()
        if not perm:
            return self.handle_no_permission()

        eval_res = PermissionEngine.evaluate(
            user=request.user,
            codename=perm,
            required_scope=self.required_scope,
            action_type=self.action_type
        )
        if not eval_res.allowed:
            return self.handle_no_permission()
        request.resolved_permission_result = eval_res

        return super().dispatch(request, *args, **kwargs)


class RoleRequiredMixin(RBACPermissionRequiredMixin):
    """
    Compatibility mixin. Fails closed if required_permission is not explicitly set.
    Never relies on allowed_roles or guesses permissions.
    """
    allowed_roles = []

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()

        if request.user.is_superuser:
            return super(RBACPermissionRequiredMixin, self).dispatch(request, *args, **kwargs)

        return super().dispatch(request, *args, **kwargs)


class AdminRequiredMixin(RoleRequiredMixin):
    """
    Compatibility mixin for administrative views.
    Fails closed if required_permission is not explicitly declared.
    """
    allowed_roles = ['admin', 'system_owner', 'super_admin']


class StaffRequiredMixin(RoleRequiredMixin):
    """
    Compatibility mixin for staff views.
    Fails closed if required_permission is not explicitly declared.
    """
    allowed_roles = ['staff', 'manager', 'employee', 'admin', 'system_owner', 'super_admin']


class PermissionRequiredMixin(RBACPermissionRequiredMixin):
    pass


class ManageRecordsMixin:
    """
    For admin pages that add, change, delete or approve records of employees. Goes after AdminRequiredMixin.

    Having the permission is not enough: scope OWN is refused, records outside the scope are refused, and below
    COMPANY scope so are the person's own records.
    """
    employee_field = 'employee'

    def dispatch(self, request, *args, **kwargs):
        from apps.accounts.rbac_models import DataScope
        from apps.attendance.scoping import permission_scope
        scope = permission_scope(request.user, self.get_required_permission(), self.action_type)
        if scope is None or scope == DataScope.OWN:
            return self.handle_no_permission()
        return super().dispatch(request, *args, **kwargs)

    def managed_employees(self, include_inactive=False):
        from apps.attendance.scoping import get_managed_employee_queryset
        return get_managed_employee_queryset(
            self.request.user, self.get_required_permission(), self.action_type, include_inactive=include_inactive)

    def get_managed_object_or_403(self, queryset, pk):
        """404 for a record that does not exist, 403 for one the user may not manage."""
        from django.shortcuts import get_object_or_404
        from apps.attendance.scoping import can_manage_employee
        obj = get_object_or_404(queryset, pk=pk)
        if not can_manage_employee(
                self.request.user, getattr(obj, self.employee_field), self.get_required_permission(), self.action_type):
            raise PermissionDenied('This record is outside your data scope.')
        return obj

    def get_object(self, queryset=None):
        return self.get_managed_object_or_403(self.get_queryset() if queryset is None else queryset, self.kwargs['pk'])

    def get_form(self, form_class=None):
        """The employee choices are the managed employees, so a posted id outside them is refused as well."""
        from django.db.models import Q
        from apps.employees.models import EmployeeProfile
        form = super().get_form(form_class)
        if 'employee' in form.fields:
            allowed = Q(pk__in=self.managed_employees().values('pk'))
            current = getattr(form.instance, 'employee_id', None)
            if form.instance.pk and current:
                allowed |= Q(pk=current)  # somebody who has left since
            form.fields['employee'].queryset = EmployeeProfile.objects.filter(allowed).order_by('full_name')
        return form
