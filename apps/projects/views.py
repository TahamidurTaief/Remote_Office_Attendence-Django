import json
import uuid
from datetime import date, timedelta
from fieldtrack.hx import changed, hx, refused
from fieldtrack.redirects import came_from
from fieldtrack.spreadsheets import csv_writer
from django.core.serializers.json import DjangoJSONEncoder
from django.utils.html import json_script
from django.http import JsonResponse
from django.core.exceptions import PermissionDenied
from django.utils import timezone
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse_lazy
from django.http import HttpResponse
import csv
from django.views.generic import ListView, DetailView, CreateView, UpdateView, DeleteView, View
from django.contrib import messages
from apps.attendance.sync_utils import parse_and_validate_client_time
from django.db.models import Q, Prefetch, Case, When, Value, F
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db import transaction
from apps.attendance.scoping import get_scoped_employee_queryset
from apps.projects.scoping import (
    get_scoped_project_queryset,
    get_scoped_project_or_404,
    get_scoped_project_task_queryset,
    get_scoped_project_task_or_404,
    get_scoped_project_material_queryset,
    get_scoped_project_material_or_404,
    get_scoped_progress_log_queryset,
    get_scoped_progress_log_or_404,
    get_scoped_manpower_queryset,
    get_scoped_manpower_or_404,
    get_scoped_task_dependency_or_404,
)
from apps.accounts.mixins import AdminRequiredMixin as BaseAdminRequiredMixin, RoleRequiredMixin as BaseRoleRequiredMixin


class AdminRequiredMixin(BaseAdminRequiredMixin):
    pass


class RoleRequiredMixin(BaseRoleRequiredMixin):
    pass

from apps.accounts.engine import PermissionEngine, can
from apps.branches.models import Branch
from apps.employees.models import EmployeeProfile
from apps.notifications.models import Notification
from apps.notifications.dispatch import send_email_notification
from apps.projects.services import notices
from .models import (
    Project, ProjectType, TaskTemplate, TaskTemplateItem, ProjectTask,
    DailyProgressLog, ManpowerDeployment, ProjectMaterial, ProjectSignOff,
    TaskDependency, GanttImportBatch
)
from .forms import ProjectForm, ProjectTypeForm, TaskTemplateForm, TaskTemplateItemForm, ProjectTaskForm, DailyProgressLogForm, ManpowerDeploymentForm, ProjectMaterialForm, GlobalProjectTaskForm, TaskDependencyForm
from apps.projects.services.gantt_import import (
    WorkbookSafetyValidator,
    GanttWorkbookParser,
    GanttDuplicateDetector,
    GanttImportStagingManager,
    GanttImportExecutor,
    GanttImportError,
    check_gantt_import_permission
)






class ProjectListView(AdminRequiredMixin, ListView):
    required_permission = 'projects.view'
    action_type = 'view'
    model = Project
    template_name = 'projects/project_list.html'
    context_object_name = 'projects'
    paginate_by = 10

    def handle_no_permission(self):
        if not self.request.user.is_authenticated:
            return super().handle_no_permission()
        from django.http import HttpResponseForbidden
        return HttpResponseForbidden("Access denied.")

    def get_queryset(self):
        scoped_qs = get_scoped_project_queryset(
            user=self.request.user,
            codename='projects.view',
            action='view',
            base_qs=super().get_queryset()
        )
        queryset = scoped_qs.select_related(
            'branch', 'project_type'
        ).prefetch_related(
            'project_managers', 'site_engineers', 'project_members'
        )
        search_query = self.request.GET.get('search', '')
        status_filter = self.request.GET.get('status', '')
        branch_filter = self.request.GET.get('branch', '')

        if search_query:
            queryset = queryset.filter(
                Q(name__icontains=search_query) |
                Q(client_name__icontains=search_query) |
                Q(location__icontains=search_query)
            )

        if status_filter:
            queryset = queryset.filter(status=status_filter)

        if branch_filter:
            queryset = queryset.filter(branch_id=branch_filter)

        return queryset.order_by('-created_at', '-pk')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['search'] = self.request.GET.get('search', '')
        context['status_val'] = self.request.GET.get('status', '')
        context['branch_id'] = self.request.GET.get('branch', '')
        context['branches'] = PermissionEngine.filter_by_data_scope(
            user=self.request.user,
            queryset=Branch.objects.all(),
            codename='branches.view',
            branch_field='id'
        ) if not self.request.user.is_superuser else Branch.objects.all()
        context['status_choices'] = Project.STATUS_CHOICES
        return context

def said(item):
    """``item`` without what is not set: the chart (project_gantt.html) fills that in itself. It was a third of the page."""
    return {key: value for key, value in item.items() if value is not None and value is not False and value not in ('', '—', [])}


class Tight(DjangoJSONEncoder):
    """JSON without a space after each comma and colon: a tenth of a long chart."""
    def __init__(self, **options):
        super().__init__(**{**options, 'separators': (',', ':')})


class LateParts:
    """A page that sends parts of itself only when asked: ``?part=dialogs`` answers with that template and the page's own checks."""
    late_parts = {}

    def get_template_names(self):
        part = self.late_parts.get(self.request.GET.get('part'))
        return [part] if part else super().get_template_names()


class ProjectDetailView(AdminRequiredMixin, LateParts, DetailView):
    late_parts = {'dialogs': 'projects/partials/detail_dialogs.html', 'tasks': 'projects/partials/task_rows.html'}
    first_tasks, more_tasks = 12, 40
    required_permission = 'projects.view'
    action_type = 'view'
    model = Project
    template_name = 'projects/project_detail.html'
    context_object_name = 'project'

    def get_queryset(self):
        from django.db.models import Count
        scoped_qs = get_scoped_project_queryset(
            user=self.request.user,
            codename='projects.view',
            action='view',
            base_qs=super().get_queryset()
        )
        return scoped_qs.select_related(
            'branch', 'sign_off', 'sign_off__signed_by', 'project_type'
        ).prefetch_related(
            'project_managers', 'site_engineers', 'project_members'
        ).annotate(
            logs_count=Count('progress_logs', distinct=True),
            manpower_count=Count('manpower_logs', distinct=True),
            materials_count=Count('materials', distinct=True),
        )

    def get_context_data(self, **kwargs):
        from django.db.models import Count
        context = super().get_context_data(**kwargs)
        all_tasks = list(
            self.object.tasks.select_related('responsible_person').all().order_by('order')
        )

        members_by_id = {t.responsible_person_id: t.responsible_person for t in all_tasks if t.responsible_person_id}
        context.update(task_counts(all_tasks))
        context['assignees'] = project_people(self.object).only('id', 'full_name')

        member_id = self.request.GET.get('member')
        selected_member_id = int(member_id) if member_id and member_id.isdigit() else None
        if selected_member_id is not None:
            context['tasks'] = [t for t in all_tasks if t.responsible_person_id == selected_member_id]
        else:
            context['tasks'] = all_tasks

        start = self.request.GET.get('start', '')
        start = int(start) if start.isdigit() else 0
        end = start + (self.more_tasks if start else self.first_tasks)
        context['shown_tasks'] = context['tasks'][start:end]
        context['next_start'] = end if end < len(context['tasks']) else None
        context['delayed_tasks'] = sum(task.status == 'Delayed' for task in context['tasks'])
        context['statuses'] = ProjectTask.STATUS_CHOICES
        context['project_members'] = sorted(members_by_id.values(), key=lambda e: e.full_name or '')
        context['selected_member_id'] = selected_member_id

        context['templates'] = TaskTemplate.objects.annotate(items_count=Count('items')).order_by('name')
        context['logs_count'] = getattr(self.object, 'logs_count', 0)
        context['manpower_count'] = getattr(self.object, 'manpower_count', 0)
        context['materials_count'] = getattr(self.object, 'materials_count', 0)
        context['log_form'] = DailyProgressLogForm(initial={'date': date.today()})
        context['manpower_form'] = ManpowerDeploymentForm(initial={'date': date.today()})
        context['material_form'] = ProjectMaterialForm()

        try:
            sign_off = self.object.sign_off
        except ProjectSignOff.DoesNotExist:
            sign_off = None
        context['sign_off'] = sign_off

        dup_info = self.request.session.pop('dup_template_warning', None) if 'part' not in self.request.GET else None
        if dup_info and dup_info.get('project_id') == self.object.pk:
            context['dup_template_warning'] = dup_info

        return context


class _BaseProjectTabPartialView(AdminRequiredMixin, View):
    required_permission = 'projects.view'
    action_type = 'view'
    paginate_by = 20

    def _get_project(self, request, pk):
        return get_scoped_project_or_404(
            user=request.user,
            pk=pk,
            codename='projects.view',
            action='view',
        )

    def _paginate(self, request, qs):
        from django.core.paginator import Paginator
        paginator = Paginator(qs, self.paginate_by)
        return paginator.get_page(request.GET.get('page'))


class ProjectProgressLogsPartialView(_BaseProjectTabPartialView):
    def get(self, request, pk):
        project = self._get_project(request, pk)
        qs = project.progress_logs.select_related('logged_by').order_by('-date', '-created_at')
        page_obj = self._paginate(request, qs)
        return render(request, 'projects/partials/tab_logs.html', {
            'project': project,
            'page_obj': page_obj,
            'progress_logs': page_obj.object_list,
        })


class ProjectManpowerPartialView(_BaseProjectTabPartialView):
    def get(self, request, pk):
        project = self._get_project(request, pk)
        qs = project.manpower_logs.order_by('-date', 'trade')
        page_obj = self._paginate(request, qs)
        return render(request, 'projects/partials/tab_manpower.html', {
            'project': project,
            'page_obj': page_obj,
            'manpower_logs': page_obj.object_list,
        })


class ProjectMaterialsPartialView(_BaseProjectTabPartialView):
    def get(self, request, pk):
        project = self._get_project(request, pk)
        qs = project.materials.order_by('material_name')
        page_obj = self._paginate(request, qs)
        return render(request, 'projects/partials/tab_materials.html', {
            'project': project,
            'page_obj': page_obj,
            'materials': page_obj.object_list,
        })


class ProjectActivitiesPartialView(_BaseProjectTabPartialView):
    def get(self, request, pk):
        from django.contrib.contenttypes.models import ContentType
        from apps.notifications.models import ActivityLog
        project = self._get_project(request, pk)
        task_ids = list(project.tasks.values_list('id', flat=True))
        if task_ids:
            ct_task = ContentType.objects.get_for_model(ProjectTask)
            qs = ActivityLog.objects.filter(
                target_content_type=ct_task,
                target_object_id__in=task_ids,
            ).select_related('actor', 'actor__employee_profile').order_by('-created_at')
        else:
            qs = ActivityLog.objects.none()
        page_obj = self._paginate(request, qs)
        return render(request, 'projects/partials/tab_activities.html', {
            'project': project,
            'page_obj': page_obj,
            'activities': page_obj.object_list,
        })




class ProjectCreateView(AdminRequiredMixin, CreateView):
    required_permission = 'projects.add'
    action_type = 'add'
    model = Project
    form_class = ProjectForm
    template_name = 'projects/project_form.html'
    success_url = reverse_lazy('projects:project_list')

    def handle_no_permission(self):
        if not self.request.user.is_authenticated:
            return super().handle_no_permission()
        from django.http import HttpResponseForbidden
        return HttpResponseForbidden("Access denied.")

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        if not (request.user.is_superuser or getattr(request.user, 'role', '') in ('admin', 'system_owner', 'super_admin')):
            eval_res = PermissionEngine.evaluate(request.user, 'projects.add', action_type='add')
            if not eval_res.allowed:
                return self.handle_no_permission()
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['user'] = self.request.user
        return kwargs

    def form_valid(self, form):
        with transaction.atomic():
            form.instance.created_by = self.request.user
            response = super().form_valid(form)

            task_template = form.cleaned_data.get('task_template')
            if task_template:
                from apps.projects.services.templates import apply_task_template
                apply_task_template(self.object, task_template, force=True)
                messages.success(
                    self.request,
                    f'Project created and tasks initialized from template "{task_template.name}".',
                )
            else:
                messages.success(self.request, 'Project created successfully.')
            return response

class ProjectUpdateView(AdminRequiredMixin, UpdateView):
    required_permission = 'projects.edit'
    action_type = 'edit'
    model = Project
    form_class = ProjectForm
    template_name = 'projects/project_form.html'
    success_url = reverse_lazy('projects:project_list')

    def get_queryset(self):
        return get_scoped_project_queryset(
            self.request.user,
            codename='projects.edit',
            action='edit',
            base_qs=super().get_queryset()
        )

    def get_object(self, queryset=None):
        if self.request.method in ('POST', 'PUT', 'PATCH'):
            return get_scoped_project_or_404(
                self.request.user,
                self.kwargs.get(self.pk_url_kwarg or 'pk'),
                codename='projects.edit',
                action='edit',
                select_for_update=True,
                base_qs=super().get_queryset()
            )
        return super().get_object(queryset)

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()
        return super().dispatch(request, *args, **kwargs)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['user'] = self.request.user
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from apps.employees.models import EmployeeProfile
        from .models import TaskTemplate
        from django.db.models import Count
        # Tasks list for the task management section
        context['tasks'] = self.object.tasks.select_related('responsible_person').order_by('order')
        context['task_form'] = ProjectTaskForm(user=self.request.user, project=self.object)
        if getattr(self.request.user, 'is_superuser', False):
            employees_qs = EmployeeProfile.objects.filter(is_active=True)
        else:
            employees_qs = get_scoped_employee_queryset(
                self.request.user, permission_code='projects.edit', action='edit'
            )
        context['employees'] = employees_qs.order_by('full_name')
        context['templates'] = TaskTemplate.objects.annotate(items_count=Count('items')).order_by('name')
        return context

    def form_valid(self, form):
        with transaction.atomic():
            messages.success(self.request, 'Project updated successfully.')
            response = super().form_valid(form)
            changed_fields = [form.fields[name].label or name.replace('_', ' ') for name in ('name', 'status', 'start_date', 'completion_date', 'location')
                              if name in form.changed_data]
            if changed_fields:
                notices.project_changed(self.object, f"Changed: {', '.join(map(str, changed_fields)).lower()}", self.request.user)
            return response



class ProjectDeleteView(AdminRequiredMixin, View):
    required_permission = 'projects.delete'
    action_type = 'delete'
    def post(self, request, pk):
        with transaction.atomic():
            project = get_scoped_project_or_404(
                user=request.user,
                pk=pk,
                codename='projects.delete',
                action='delete',
                select_for_update=True
            )
            project_name = project.name
            project.delete()
            messages.success(request, f'Project "{project_name}" was successfully deleted.')
            return redirect('projects:project_list')

class TaskTemplateListView(AdminRequiredMixin, ListView):
    required_permission = 'projects.view'
    action_type = 'view'
    model = TaskTemplate
    template_name = 'projects/template_list.html'
    context_object_name = 'templates'
    paginate_by = 10

    def get_queryset(self):
        from django.db.models import Count
        queryset = super().get_queryset().annotate(items_count=Count('items'))
        search_query = self.request.GET.get('search', '')
        if search_query:
            queryset = queryset.filter(name__icontains=search_query)
        return queryset.order_by('-created_at', '-pk')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['search'] = self.request.GET.get('search', '')
        return context

class TaskTemplateCreateView(AdminRequiredMixin, CreateView):
    required_permission = 'projects.add'
    action_type = 'add'
    model = TaskTemplate
    form_class = TaskTemplateForm
    template_name = 'projects/template_form.html'
    success_url = reverse_lazy('projects:template_list')

    def form_valid(self, form):
        messages.success(self.request, 'Task template created successfully.')
        return super().form_valid(form)

class TaskTemplateUpdateView(AdminRequiredMixin, UpdateView):
    required_permission = 'projects.edit'
    action_type = 'edit'
    model = TaskTemplate
    form_class = TaskTemplateForm
    template_name = 'projects/template_form.html'
    success_url = reverse_lazy('projects:template_list')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['items'] = self.object.items.all().order_by('order')
        context['item_form'] = TaskTemplateItemForm()
        return context

    def form_valid(self, form):
        messages.success(self.request, 'Task template updated successfully.')
        return super().form_valid(form)

class TaskTemplateDeleteView(AdminRequiredMixin, View):
    required_permission = 'projects.delete'
    action_type = 'delete'
    def post(self, request, pk):
        template = get_object_or_404(TaskTemplate, pk=pk)
        template_name = template.name
        template.delete()
        messages.success(request, f'Task template "{template_name}" was successfully deleted.')
        return redirect('projects:template_list')

# Template Item endpoints
class TemplateAddItemView(AdminRequiredMixin, View):
    required_permission = 'projects.edit'
    action_type = 'edit'
    def post(self, request, template_pk):
        template = get_object_or_404(TaskTemplate, pk=template_pk)
        form = TaskTemplateItemForm(request.POST)
        if form.is_valid():
            item = form.save(commit=False)
            item.template = template
            item.save()
            messages.success(request, 'Template item added successfully.')
        else:
            messages.error(request, 'Failed to add template item. Please verify details.')
        return redirect('projects:template_edit', pk=template.pk)

class TemplateDeleteItemView(AdminRequiredMixin, View):
    required_permission = 'projects.edit'
    action_type = 'edit'
    def post(self, request, pk):
        item = get_object_or_404(TaskTemplateItem, pk=pk)
        template_pk = item.template.pk
        item.delete()
        messages.success(request, 'Template item deleted successfully.')
        return redirect('projects:template_edit', pk=template_pk)

class TemplateEditItemView(AdminRequiredMixin, UpdateView):
    required_permission = 'projects.edit'
    action_type = 'edit'
    model = TaskTemplateItem
    form_class = TaskTemplateItemForm
    template_name = 'projects/template_form.html'  # default fallback

    def get_template_names(self):
        if self.request.headers.get('HX-Request') == 'true':
            return ['projects/partials/edit_item_drawer.html']
        return [self.template_name]

    def form_valid(self, form):
        messages.success(self.request, 'Template item updated successfully.')
        self.object = form.save()
        if self.request.headers.get('HX-Request') == 'true':
            from django.http import HttpResponse
            return hx(refresh=True, close_modal=True)
        return redirect('projects:template_edit', pk=self.object.template.pk)

# ProjectTask CRUD
class ProjectTaskCreateView(AdminRequiredMixin, CreateView):
    required_permission = 'projects.add'
    action_type = 'add'
    model = ProjectTask
    form_class = ProjectTaskForm
    template_name = 'projects/task_form.html'

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['user'] = self.request.user
        kwargs['project'] = get_scoped_project_or_404(
            self.request.user,
            pk=self.kwargs['project_id'],
            codename='projects.edit',
            action='edit'
        )
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['project'] = get_scoped_project_or_404(
            self.request.user,
            pk=self.kwargs['project_id'],
            codename='projects.edit',
            action='edit'
        )
        return context

    def post(self, request, *args, **kwargs):
        attachments = request.FILES.getlist('assignment_attachments')
        from django.core.exceptions import ValidationError
        from apps.projects.models import validate_task_attachment
        for attachment in attachments:
            try:
                validate_task_attachment(attachment)
            except ValidationError as e:
                form = self.get_form()
                form.add_error(None, f"File validation failed for {attachment.name}: {e.message}")
                return self.form_invalid(form)
        return super().post(request, *args, **kwargs)

    def form_valid(self, form):
        with transaction.atomic():
            project = get_scoped_project_or_404(
                self.request.user,
                pk=self.kwargs['project_id'],
                codename='projects.edit',
                action='edit',
                select_for_update=True
            )
            form.instance.project = project
            response = super().form_valid(form)

            # Notify assigned employee
            task = self.object
            attachments = self.request.FILES.getlist('assignment_attachments')
            if attachments:
                from apps.projects.models import TaskAttachment
                for index, attachment in enumerate(attachments):
                    if index == 0 and not task.assignment_attachment:
                        task.assignment_attachment = attachment
                        task.save(update_fields=['assignment_attachment'])
                    TaskAttachment.objects.create(
                        task=task,
                        file=attachment,
                        attachment_type='assignment'
                    )

            if task.responsible_person and task.responsible_person.user:
                from apps.notifications.dispatch import log_activity
                subject = f"New Task Assigned: {task.activity}"
                notif_msg = f"You have been assigned to task '{task.activity}' for project '{project.name}'."
                email_msg = (
                    f"Hello {task.responsible_person.full_name},\n\n"
                    f"You have been assigned to the following task in project '{project.name}':\n"
                    f"Task: {task.activity}\n"
                    f"Planned: {task.planned_start or '—'} to {task.planned_finish or '—'}\n"
                    f"Status: {task.status}\n\n"
                )
                if task.assignment_attachment:
                    email_msg += f"See attached reference file: {task.assignment_attachment.url}\n\n"
                email_msg += "Regards,\nFieldTrack System"

                log_activity(
                    actor=self.request.user,
                    verb='task_assigned',
                    target=task,
                    metadata={
                        'title': subject,
                        'message': notif_msg,
                        'email_subject': subject,
                        'email_message': email_msg,
                        'notif_type': 'task_assigned'
                    },
                    notify_users=[task.responsible_person.user],
                    email_also=True
                )

            messages.success(self.request, 'Task added successfully.')
            return response

    def get_success_url(self):
        return reverse_lazy('projects:project_detail', kwargs={'pk': self.kwargs['project_id']})

class ProjectTaskUpdateView(RoleRequiredMixin, UpdateView):
    required_permission = 'projects.edit'
    action_type = 'edit'
    model = ProjectTask
    form_class = ProjectTaskForm
    template_name = 'projects/task_form.html'

    def get_queryset(self):
        return get_scoped_project_task_queryset(
            self.request.user,
            action='edit',
            base_qs=super().get_queryset()
        )

    def get_object(self, queryset=None):
        if self.request.method in ('POST', 'PUT', 'PATCH'):
            return get_scoped_project_task_or_404(
                self.request.user,
                self.kwargs.get(self.pk_url_kwarg or 'pk'),
                action='edit',
                select_for_update=True,
                base_qs=super().get_queryset()
            )
        return super().get_object(queryset)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['user'] = self.request.user
        kwargs['project'] = self.object.project
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['project'] = self.object.project
        return context

    def post(self, request, *args, **kwargs):
        with transaction.atomic():
            self.object = self.get_object()
            self._old_responsible_person_id = self.object.responsible_person_id
            attachments = request.FILES.getlist('assignment_attachments')
            from django.core.exceptions import ValidationError
            from apps.projects.models import validate_task_attachment
            for attachment in attachments:
                try:
                    validate_task_attachment(attachment)
                except ValidationError as e:
                    form = self.get_form()
                    form.add_error(None, f"File validation failed for {attachment.name}: {e.message}")
                    return self.form_invalid(form)
            return super().post(request, *args, **kwargs)

    def form_valid(self, form):
        old_resp_id = getattr(self, '_old_responsible_person_id', None)
        response = super().form_valid(form)

        new_task = self.object
        attachments = self.request.FILES.getlist('assignment_attachments')
        if attachments:
            from apps.projects.models import TaskAttachment
            for index, attachment in enumerate(attachments):
                if index == 0 and not new_task.assignment_attachment:
                    new_task.assignment_attachment = attachment
                    new_task.save(update_fields=['assignment_attachment'])
                TaskAttachment.objects.create(
                    task=new_task,
                    file=attachment,
                    attachment_type='assignment'
                )

        if new_task.responsible_person and new_task.responsible_person_id != old_resp_id:
            if new_task.responsible_person.user:
                from apps.notifications.dispatch import log_activity
                subject = f"Task Assigned: {new_task.activity}"
                proj_name = new_task.project.name if new_task.project else "Standalone"
                notif_msg = f"You have been assigned to task '{new_task.activity}' for project '{proj_name}'."
                email_msg = (
                    f"Hello {new_task.responsible_person.full_name},\n\n"
                    f"You have been assigned to the following task in project '{proj_name}':\n"
                    f"Task: {new_task.activity}\n"
                    f"Planned: {new_task.planned_start or '—'} to {new_task.planned_finish or '—'}\n"
                    f"Status: {new_task.status}\n\n"
                )
                if new_task.assignment_attachment:
                    email_msg += f"See attached reference file: {new_task.assignment_attachment.url}\n\n"
                email_msg += "Regards,\nFieldTrack System"

                log_activity(
                    actor=self.request.user,
                    verb='task_assigned',
                    target=new_task,
                    metadata={
                        'title': subject,
                        'message': notif_msg,
                        'email_subject': subject,
                        'email_message': email_msg,
                        'notif_type': 'task_assigned'
                    },
                    notify_users=[new_task.responsible_person.user],
                    email_also=True
                )

        messages.success(self.request, 'Task updated successfully.')
        if self.request.headers.get('X-Requested-With') == 'XMLHttpRequest' or self.request.headers.get('HX-Request') == 'true':
            return JsonResponse({
                'success': True,
                'message': 'Task updated successfully.',
                'task': {
                    'id': new_task.id,
                    'activity': new_task.activity,
                    'status': new_task.status,
                    'responsible_person_name': new_task.responsible_person.full_name if new_task.responsible_person else 'Unassigned',
                }
            })
        return response

    def form_invalid(self, form):
        if self.request.headers.get('X-Requested-With') == 'XMLHttpRequest' or self.request.headers.get('HX-Request') == 'true':
            errors = {}
            for field, err_list in form.errors.items():
                errors[field] = [str(e) for e in err_list]
            return JsonResponse({'success': False, 'errors': errors}, status=400)
        return super().form_invalid(form)

    def get_success_url(self):
        if self.object.project:
            return reverse_lazy('projects:project_detail', kwargs={'pk': self.object.project.pk})
        return reverse_lazy('projects:global_task_list')

class ProjectTaskDeleteView(AdminRequiredMixin, View):
    required_permission = 'projects.delete'
    action_type = 'delete'

    def post(self, request, pk):
        with transaction.atomic():
            task = get_scoped_project_task_or_404(
                user=request.user,
                pk=pk,
                action='delete',
                select_for_update=True
            )
            project_pk = task.project.pk if task.project else None
            task_activity = task.activity
            task.delete()
            messages.success(request, f'Task "{task_activity}" deleted successfully.')
            if project_pk:
                return redirect('projects:project_detail', pk=project_pk)
            return redirect('projects:global_task_list')


class ProjectTaskReorderView(AdminRequiredMixin, View):
    required_permission = 'projects.edit'
    action_type = 'edit'
    """Move a task up or down by swapping its order value with the adjacent task.
    POST body: direction = 'up' | 'down'
    """
    def post(self, request, pk):
        with transaction.atomic():
            task = get_scoped_project_task_or_404(request.user, pk=pk, action='edit', select_for_update=True)
            direction = request.POST.get('direction')
            project_tasks = ProjectTask.objects.filter(project=task.project).select_for_update().order_by('order')
            task_list = list(project_tasks)
            idx = next((i for i, t in enumerate(task_list) if t.pk == task.pk), None)

            if direction == 'up' and idx is not None and idx > 0:
                sibling = task_list[idx - 1]
                task.order, sibling.order = sibling.order, task.order
                task.save(update_fields=['order'])
                sibling.save(update_fields=['order'])
            elif direction == 'down' and idx is not None and idx < len(task_list) - 1:
                sibling = task_list[idx + 1]
                task.order, sibling.order = sibling.order, task.order
                task.save(update_fields=['order'])
                sibling.save(update_fields=['order'])

            messages.success(request, 'Task order updated.')
            if task.project:
                return redirect('projects:project_detail', pk=task.project.pk)
            return redirect('projects:global_task_list')


def _parse_int_task_ids(request):
    raw_ids = request.POST.getlist('task_ids')
    if not raw_ids and request.POST.get('task_ids_csv'):
        raw_ids = [x.strip() for x in request.POST.get('task_ids_csv').split(',') if x.strip()]
    return [int(str(x).strip()) for x in raw_ids if str(x).strip().isdigit()]


def _resolve_sync_uuid_retry(request, model_cls, project_id, success_message, success_url):
    content_type = request.content_type or ''
    if 'application/json' in content_type:
        try:
            data = json.loads(request.body)
        except (json.JSONDecodeError, ValueError):
            return JsonResponse({'error': 'Invalid JSON payload.'}, status=400)
        if not isinstance(data, dict):
            return JsonResponse({'error': 'JSON payload must be an object.'}, status=400)
    else:
        data = request.POST

    sync_uuid = data.get('sync_uuid')
    if not sync_uuid:
        return None

    project = get_scoped_project_or_404(
        request.user,
        pk=project_id,
        codename='projects.edit',
        action='edit'
    )
    is_ajax = 'application/json' in content_type or request.headers.get('x-requested-with') == 'XMLHttpRequest'
    try:
        parsed_uuid = uuid.UUID(str(sync_uuid))
    except (ValueError, TypeError, AttributeError):
        if is_ajax:
            return JsonResponse({'error': 'Invalid sync_uuid.'}, status=400)
        return HttpResponse('Invalid sync_uuid.', status=400)

    existing = model_cls.objects.filter(sync_uuid=parsed_uuid, project=project).first()
    if existing:
        if is_ajax:
            return JsonResponse({'success': True, 'id': existing.id})
        messages.success(request, success_message)
        return redirect(success_url)
    return None


class ProjectTaskBulkStatusView(AdminRequiredMixin, View):
    required_permission = 'projects.edit'
    action_type = 'edit'
    """Bulk-update the status of multiple tasks in one POST.
    POST body: task_ids (list of pk strings), new_status / status (string)
    """
    def post(self, request, project_id=None, pk=None, *args, **kwargs):
        pid = project_id or pk or kwargs.get('project_id') or kwargs.get('pk')
        with transaction.atomic():
            project = get_scoped_project_or_404(
                request.user,
                pk=pid,
                codename='projects.edit',
                action='edit',
                select_for_update=True
            )
            task_ids = _parse_int_task_ids(request)

            new_status = (request.POST.get('new_status') or request.POST.get('status', '')).strip()

            if not task_ids:
                messages.error(request, 'No tasks selected.')
                return redirect('projects:project_detail', pk=pid)

            valid_statuses = dict(ProjectTask.STATUS_CHOICES)
            if new_status not in valid_statuses:
                messages.error(request, f'Invalid status: {new_status}')
                return redirect('projects:project_detail', pk=pid)

            from apps.projects.services.task_status import apply_task_status, parse_optional_progress
            from apps.projects.signals import defer_progress_recalc
            progress_val = parse_optional_progress(request.POST.get('progress_percent'))
            tasks_to_update = list(
                ProjectTask.objects.filter(pk__in=task_ids, project=project).select_for_update()
            )
            with defer_progress_recalc(project):
                for t in tasks_to_update:
                    apply_task_status(
                        t,
                        new_status,
                        actor=request.user,
                        progress_percent=progress_val,
                        save=True,
                        skip_recalculate=True,
                    )

            messages.success(request, f'{len(tasks_to_update)} task(s) updated to "{valid_statuses[new_status]}".')
            return redirect('projects:project_detail', pk=pid)


class ProjectTaskBulkDeleteView(AdminRequiredMixin, View):
    required_permission = 'projects.delete'
    action_type = 'delete'
    """Bulk-delete multiple tasks belonging to a project.
    POST body: task_ids (list of pk strings or task_ids_csv)
    """
    def post(self, request, project_id=None, pk=None, *args, **kwargs):
        pid = project_id or pk or kwargs.get('project_id') or kwargs.get('pk')
        with transaction.atomic():
            project = get_scoped_project_or_404(
                request.user,
                pk=pid,
                codename='projects.delete',
                action='delete',
                select_for_update=True
            )
            task_ids = _parse_int_task_ids(request)

            if not task_ids:
                messages.error(request, 'No tasks selected for deletion.')
                return redirect('projects:project_detail', pk=pid)

            from apps.projects.signals import defer_progress_recalc
            with defer_progress_recalc(project):
                deleted_count, _ = ProjectTask.objects.filter(
                    pk__in=task_ids, project=project
                ).select_for_update().delete()

            messages.success(request, f'Successfully deleted {deleted_count} task(s).')
            return redirect('projects:project_detail', pk=pid)


# Apply Template view
class ProjectApplyTemplateView(AdminRequiredMixin, View):
    required_permission = 'projects.edit'
    action_type = 'edit'
    def post(self, request, project_id):
        with transaction.atomic():
            project = get_scoped_project_or_404(
                request.user,
                pk=project_id,
                codename='projects.edit',
                action='edit',
                select_for_update=True
            )
            template_id = request.POST.get('template_id')
            referer = came_from(request)

            if not template_id:
                messages.error(request, 'No template selected.')
                if referer:
                    return redirect(referer)
                return redirect('projects:project_detail', pk=project_id)

            template = get_object_or_404(TaskTemplate, pk=template_id)
            force = request.POST.get('force') == 'true'

            from apps.projects.services.templates import apply_task_template
            applied, duplicates, created_count = apply_task_template(project, template, force=force)
            if not applied:
                request.session['dup_template_warning'] = {
                    'project_id': project.pk,
                    'template_id': template.pk,
                    'template_name': template.name,
                    'duplicates': duplicates,
                }
                messages.warning(
                    request,
                    f'Template "{template.name}" contains tasks that already exist on this project. Confirm to apply anyway.',
                )
            else:
                messages.success(request, f'Template "{template.name}" applied successfully ({created_count} tasks added).')

            if referer:
                return redirect(referer)
            return redirect('projects:project_detail', pk=project_id)

class ProjectTaskUpdateStatusView(AdminRequiredMixin, View):
    """Status or person of one task, changed in its row. Answers with that row; a refusal leaves the task as it was."""
    required_permission = 'projects.edit'
    action_type = 'edit'

    def post(self, request, pk):
        with transaction.atomic():
            task = get_scoped_project_task_or_404(request.user, pk=pk, action='edit', select_for_update=True)
            if 'person' in request.POST:
                person = self.person(task, request.POST['person'])
                if person is False:
                    return refused('Choose somebody who works on this project.' if task.project_id else 'Choose an active employee.')
                moved = person is not None and person.pk != task.responsible_person_id
                task.responsible_person = person
                task.save()
                if moved:
                    notices.task_assigned(task, request.user)
                said = f'{task.activity}: {person.full_name if person else "nobody"} does it now.'
            else:
                status = request.POST.get('status')
                if status not in dict(ProjectTask.STATUS_CHOICES):
                    return refused('Choose a status from the list.')
                from apps.projects.services.task_status import apply_task_status, parse_optional_progress
                apply_task_status(task, status, actor=request.user, progress_percent=parse_optional_progress(request.POST.get('progress_percent')))
                said = f'{task.activity}: {status.lower()}.'
        everywhere = request.headers.get('HX-Target', '').startswith('any-task-')
        counts, state = {}, {}
        if not everywhere and task.project_id:
            from apps.projects.services.status import task_effective_status
            counts = {f"task-{name.removesuffix('_count')}": count for name, count in task_counts(task.project.tasks.all()).items()}
            state = {'ft:task': {'id': str(task.pk), 'status': task_effective_status(task), 'memberId': str(task.responsible_person_id or '')}}
        template = 'projects/partials/any_task_row.html' if everywhere else 'projects/partials/task_row.html'
        return changed(request, render(request, template, {'task': task, 'may_edit': True}), toast=said, counts=counts, trigger=state)

    def person(self, task, value):
        """The profile, None for nobody, or False when this person may not get the task."""
        if not value:
            return None
        people = project_people(task.project) if task.project_id else get_scoped_employee_queryset(
            self.request.user, permission_code='projects.edit', action='edit').filter(is_active=True)
        return (people.filter(pk=value).first() if value.isdigit() else None) or False


def project_people(project):
    """Who can be given a task: everybody on the project, and who has a task in it already."""
    return EmployeeProfile.objects.filter(is_active=True).filter(
        Q(pk__in=project.project_managers.values('pk')) | Q(pk__in=project.site_engineers.values('pk')) | Q(pk__in=project.project_members.values('pk'))
        | Q(pk__in=project.tasks.filter(responsible_person__isnull=False).values('responsible_person'))).order_by('full_name')


def task_counts(tasks):
    from apps.projects.services.status import task_effective_status
    counts = dict.fromkeys(('all_count', 'not_started_count', 'in_progress_count', 'under_review_count', 'delayed_count', 'completed_count'), 0)
    for task in tasks:
        counts['all_count'] += 1
        counts[f"{task_effective_status(task).lower().replace(' ', '_')}_count"] += 1
    return counts


class DailyProgressLogCreateView(AdminRequiredMixin, CreateView):
    required_permission = 'projects.add'
    action_type = 'add'
    model = DailyProgressLog
    form_class = DailyProgressLogForm
    template_name = 'projects/log_form.html'

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        content_type = self.request.content_type or ''
        if 'application/json' in content_type and self.request.method in ('POST', 'PUT'):
            try:
                import json
                kwargs['data'] = json.loads(self.request.body)
            except (json.JSONDecodeError, ValueError):
                pass
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['project'] = get_scoped_project_or_404(
            self.request.user,
            pk=self.kwargs['project_id'],
            codename='projects.edit',
            action='edit'
        )
        return context

    def post(self, request, *args, **kwargs):
        retry_response = _resolve_sync_uuid_retry(
            request,
            DailyProgressLog,
            self.kwargs['project_id'],
            'Daily progress log added successfully.',
            self.get_success_url(),
        )
        if retry_response is not None:
            return retry_response
        return super().post(request, *args, **kwargs)

    def form_valid(self, form):
        with transaction.atomic():
            project = get_scoped_project_or_404(
                self.request.user,
                pk=self.kwargs['project_id'],
                codename='projects.edit',
                action='edit',
                select_for_update=True
            )
            form.instance.project = project
            form.instance.logged_by = self.request.user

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

            if client_time:
                DailyProgressLog.objects.filter(pk=form.instance.pk).update(created_at=client_time)
            notices.project_changed(project, f'Progress log for {form.instance.date:%d/%m/%Y}', self.request.user)

            if 'application/json' in content_type or self.request.headers.get('x-requested-with') == 'XMLHttpRequest':
                return JsonResponse({'success': True, 'id': form.instance.id})

            messages.success(self.request, 'Daily progress log added successfully.')
            return response

    def get_success_url(self):
        return reverse_lazy('projects:project_detail', kwargs={'pk': self.kwargs['project_id']})


class DailyProgressLogUpdateView(AdminRequiredMixin, UpdateView):
    required_permission = 'projects.edit'
    action_type = 'edit'
    model = DailyProgressLog
    form_class = DailyProgressLogForm
    template_name = 'projects/log_form.html'

    def get_queryset(self):
        return get_scoped_progress_log_queryset(
            user=self.request.user,
            codename='projects.edit',
            action='edit',
            base_qs=super().get_queryset()
        )

    def get_object(self, queryset=None):
        if self.request.method in ('POST', 'PUT', 'PATCH'):
            return get_scoped_progress_log_or_404(
                user=self.request.user,
                pk=self.kwargs.get(self.pk_url_kwarg or 'pk'),
                codename='projects.edit',
                action='edit',
                select_for_update=True
            )
        return super().get_object(queryset)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['user'] = self.request.user
        kwargs['project'] = self.object.project
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['project'] = self.object.project
        return context

    def form_valid(self, form):
        with transaction.atomic():
            messages.success(self.request, 'Daily progress log updated successfully.')
            return super().form_valid(form)

    def get_success_url(self):
        return reverse_lazy('projects:project_detail', kwargs={'pk': self.object.project.pk})


class DailyProgressLogDeleteView(AdminRequiredMixin, View):
    required_permission = 'projects.delete'
    action_type = 'delete'

    def post(self, request, pk):
        with transaction.atomic():
            log = get_scoped_progress_log_or_404(
                user=request.user,
                pk=pk,
                codename='projects.delete',
                action='delete',
                select_for_update=True
            )
            project_pk = log.project.pk
            log.delete()
            messages.success(request, 'Daily progress log deleted successfully.')
            return redirect('projects:project_detail', pk=project_pk)


class ManpowerDeploymentCreateView(AdminRequiredMixin, CreateView):
    required_permission = 'projects.add'
    action_type = 'add'
    model = ManpowerDeployment
    form_class = ManpowerDeploymentForm
    template_name = 'projects/manpower_form.html'

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        content_type = self.request.content_type or ''
        if 'application/json' in content_type and self.request.method in ('POST', 'PUT'):
            try:
                import json
                kwargs['data'] = json.loads(self.request.body)
            except (json.JSONDecodeError, ValueError):
                pass
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['project'] = get_scoped_project_or_404(
            self.request.user,
            pk=self.kwargs['project_id'],
            codename='projects.edit',
            action='edit'
        )
        return context

    def post(self, request, *args, **kwargs):
        retry_response = _resolve_sync_uuid_retry(
            request,
            ManpowerDeployment,
            self.kwargs['project_id'],
            'Manpower requirement added successfully.',
            self.get_success_url(),
        )
        if retry_response is not None:
            return retry_response
        return super().post(request, *args, **kwargs)

    def form_valid(self, form):
        with transaction.atomic():
            project = get_scoped_project_or_404(
                self.request.user,
                pk=self.kwargs['project_id'],
                codename='projects.edit',
                action='edit',
                select_for_update=True
            )
            form.instance.project = project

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

            if 'application/json' in content_type or self.request.headers.get('x-requested-with') == 'XMLHttpRequest':
                return JsonResponse({'success': True, 'id': form.instance.id})

            messages.success(self.request, 'Manpower requirement added successfully.')
            return response

    def get_success_url(self):
        return reverse_lazy('projects:project_detail', kwargs={'pk': self.kwargs['project_id']})


class ManpowerDeploymentUpdateView(AdminRequiredMixin, UpdateView):
    required_permission = 'projects.edit'
    action_type = 'edit'
    model = ManpowerDeployment
    form_class = ManpowerDeploymentForm
    template_name = 'projects/manpower_form.html'

    def get_queryset(self):
        return get_scoped_manpower_queryset(
            user=self.request.user,
            codename='projects.edit',
            action='edit',
            base_qs=super().get_queryset()
        )

    def get_object(self, queryset=None):
        if self.request.method in ('POST', 'PUT', 'PATCH'):
            return get_scoped_manpower_or_404(
                user=self.request.user,
                pk=self.kwargs.get(self.pk_url_kwarg or 'pk'),
                codename='projects.edit',
                action='edit',
                select_for_update=True
            )
        return super().get_object(queryset)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['user'] = self.request.user
        kwargs['project'] = self.object.project
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['project'] = self.object.project
        return context

    def form_valid(self, form):
        with transaction.atomic():
            messages.success(self.request, 'Manpower log updated successfully.')
            return super().form_valid(form)

    def get_success_url(self):
        return reverse_lazy('projects:project_detail', kwargs={'pk': self.object.project.pk})


class ManpowerDeploymentDeleteView(AdminRequiredMixin, View):
    required_permission = 'projects.delete'
    action_type = 'delete'

    def post(self, request, pk):
        with transaction.atomic():
            deployment = get_scoped_manpower_or_404(
                user=request.user,
                pk=pk,
                codename='projects.delete',
                action='delete',
                select_for_update=True
            )
            project_pk = deployment.project.pk
            deployment.delete()
            messages.success(request, 'Manpower log deleted successfully.')
            return redirect('projects:project_detail', pk=project_pk)


class ManpowerDeploymentAutoFillView(AdminRequiredMixin, View):
    required_permission = 'projects.edit'
    action_type = 'edit'
    def post(self, request, pk):
        with transaction.atomic():
            deployment = get_scoped_manpower_or_404(
                user=request.user,
                pk=pk,
                codename='projects.edit',
                action='edit',
                select_for_update=True
            )
            from django.db.models import Q
            from apps.attendance.models import Attendance
            count = (
                Attendance.objects.filter(
                    project=deployment.project,
                    date=deployment.date,
                    is_expired=False,
                    status__in=['on_time', 'late', 'holiday_attendance'],
                )
                .filter(
                    Q(employee__master_employee__designation__name__iexact=deployment.trade)
                    | Q(employee__designation__iexact=deployment.trade)
                )
                .values('employee_id')
                .distinct()
                .count()
            )

            if count == 0:
                messages.warning(request, "No attendance linked to this project and trade.")
                return redirect('projects:project_detail', pk=deployment.project.pk)

            deployment.present_count = count
            deployment.save(update_fields=['present_count'])
            messages.success(request, f"Auto-filled attendance for {deployment.trade} on {deployment.date.strftime('%b %d, %Y')}: {count} present.")
            return redirect('projects:project_detail', pk=deployment.project.pk)


class ProjectMaterialCreateView(AdminRequiredMixin, CreateView):
    required_permission = 'projects.add'
    action_type = 'add'
    model = ProjectMaterial
    form_class = ProjectMaterialForm
    template_name = 'projects/material_form.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['project'] = get_scoped_project_or_404(
            self.request.user,
            pk=self.kwargs['project_id'],
            codename='projects.edit',
            action='edit'
        )
        return context

    def form_valid(self, form):
        with transaction.atomic():
            project = get_scoped_project_or_404(
                self.request.user,
                pk=self.kwargs['project_id'],
                codename='projects.edit',
                action='edit',
                select_for_update=True
            )
            form.instance.project = project
            messages.success(self.request, 'Project material added successfully.')
            return super().form_valid(form)

    def get_success_url(self):
        return reverse_lazy('projects:project_detail', kwargs={'pk': self.kwargs['project_id']})


class ProjectMaterialUpdateView(AdminRequiredMixin, UpdateView):
    required_permission = 'projects.edit'
    action_type = 'edit'
    model = ProjectMaterial
    form_class = ProjectMaterialForm
    template_name = 'projects/material_form.html'

    def get_queryset(self):
        return get_scoped_project_material_queryset(
            user=self.request.user,
            codename='projects.edit',
            action='edit',
            base_qs=super().get_queryset()
        )

    def get_object(self, queryset=None):
        if self.request.method in ('POST', 'PUT', 'PATCH'):
            return get_scoped_project_material_or_404(
                user=self.request.user,
                pk=self.kwargs.get(self.pk_url_kwarg or 'pk'),
                codename='projects.edit',
                action='edit',
                select_for_update=True
            )
        return super().get_object(queryset)

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['user'] = self.request.user
        kwargs['project'] = self.object.project
        return kwargs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['project'] = self.object.project
        return context

    def form_valid(self, form):
        with transaction.atomic():
            messages.success(self.request, 'Project material updated successfully.')
            return super().form_valid(form)

    def get_success_url(self):
        return reverse_lazy('projects:project_detail', kwargs={'pk': self.object.project.pk})


class ProjectMaterialDeleteView(AdminRequiredMixin, View):
    required_permission = 'projects.delete'
    action_type = 'delete'

    def post(self, request, pk):
        with transaction.atomic():
            material = get_scoped_project_material_or_404(
                user=request.user,
                pk=pk,
                codename='projects.delete',
                action='delete',
                select_for_update=True
            )
            project_pk = material.project.pk
            material.delete()
            messages.success(request, 'Project material deleted successfully.')
            return redirect('projects:project_detail', pk=project_pk)


class ProjectConfirmSignOffView(AdminRequiredMixin, View):
    required_permission = 'projects.approve'
    action_type = 'approve'

    def post(self, request, project_id):
        from django.core.exceptions import PermissionDenied
        from django.utils import timezone
        from apps.audit.services import AuditService

        with transaction.atomic():
            project = get_scoped_project_or_404(
                request.user,
                pk=project_id,
                codename='projects.approve',
                action='approve',
                select_for_update=True,
            )
            sign_off, _ = ProjectSignOff.objects.select_for_update().get_or_create(project=project)

            role = request.POST.get('role')
            name = request.POST.get('name', '').strip()

            if not role or role not in ['project_manager', 'site_engineer', 'consultant', 'client_representative']:
                messages.error(request, "Invalid sign-off role specified.")
                return redirect('projects:project_detail', pk=project_id)

            if not name:
                messages.error(request, "Please provide a name for the sign-off.")
                return redirect('projects:project_detail', pk=project_id)

            already_signed = getattr(sign_off, f"{role}_signed_at", None) is not None
            if already_signed and not request.user.is_superuser:
                raise PermissionDenied("This sign-off has already been recorded and cannot be modified.")

            on_behalf = False
            if role in ('project_manager', 'site_engineer'):
                emp = getattr(request.user, 'employee_profile', None)
                if role == 'project_manager':
                    is_assigned = bool(emp and project.project_managers.filter(pk=emp.pk).exists())
                else:
                    is_assigned = bool(emp and project.site_engineers.filter(pk=emp.pk).exists())
                if not is_assigned:
                    if request.user.is_superuser:
                        on_behalf = True
                    else:
                        raise PermissionDenied("Only an assigned project manager or site engineer can sign this role.")

            now = timezone.now()
            if role == 'project_manager':
                sign_off.project_manager_name = name
                sign_off.project_manager_signed_at = now
            elif role == 'site_engineer':
                sign_off.site_engineer_name = name
                sign_off.site_engineer_signed_at = now
            elif role == 'consultant':
                sign_off.consultant_name = name
                sign_off.consultant_signed_at = now
            elif role == 'client_representative':
                sign_off.client_representative_name = name
                sign_off.client_representative_signed_at = now

            sign_off.signed_by = request.user
            sign_off.on_behalf = on_behalf
            sign_off.save()
            notices.project_changed(project, f"Signed off as {role.replace('_', ' ')}", request.user)

            AuditService.log_event(
                actor=request.user,
                action="project_signoff",
                instance=sign_off,
                module="projects",
                object_type="Project",
                object_id=str(project.pk),
                object_label=project.name,
                reason=f"Signed off role '{role}' as '{name}'" + (" (on behalf)" if on_behalf else ""),
            )
            messages.success(request, f"Successfully signed off as {role.replace('_', ' ').title()}.")
            return redirect('projects:project_detail', pk=project_id)


class ProjectExportPDFView(AdminRequiredMixin, View):
    required_permission = 'projects.export'
    action_type = 'export'

    def get(self, request, project_id):
        from django.http import HttpResponse
        from django.utils import timezone
        from apps.projects.services.project_pdf import build_project_pdf

        base_qs = Project.objects.select_related('branch', 'sign_off', 'sign_off__signed_by', 'project_type').prefetch_related(
            'project_managers',
            'site_engineers',
            'project_members',
            Prefetch('tasks', queryset=ProjectTask.objects.select_related('responsible_person').order_by('order')),
            Prefetch('progress_logs', queryset=DailyProgressLog.objects.order_by('-date')),
            Prefetch('manpower_logs', queryset=ManpowerDeployment.objects.order_by('-date', 'trade')),
            Prefetch('materials', queryset=ProjectMaterial.objects.order_by('material_name')),
        )
        project = get_scoped_project_or_404(
            user=request.user,
            pk=project_id,
            codename='projects.export',
            action='export',
            base_qs=base_qs,
        )

        pdf_bytes = build_project_pdf(project)
        response = HttpResponse(pdf_bytes, content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="work_plan_sheet_{project.id}_{timezone.localdate()}.pdf"'
        return response

class ProjectMaterialIncrementView(AdminRequiredMixin, View):
    required_permission = 'projects.edit'
    action_type = 'edit'
    def post(self, request, pk):
        with transaction.atomic():
            material = get_scoped_project_material_or_404(
                user=request.user,
                pk=pk,
                codename='projects.edit',
                action='edit',
                select_for_update=True
            )
            increment_qty = request.POST.get('increment_qty')
            if increment_qty:
                try:
                    from decimal import Decimal
                    qty = Decimal(increment_qty)
                    if qty > 0:
                        material.received_qty += qty
                        material.save(update_fields=['received_qty'])
                        messages.success(request, f"Added {qty} {material.unit} to {material.material_name}.")
                    else:
                        messages.error(request, "Increment quantity must be positive.")
                except Exception:
                    messages.error(request, "Invalid increment quantity.")
            else:
                messages.error(request, "No increment quantity provided.")
            return redirect('projects:project_detail', pk=material.project.pk)


class ProjectTypeListView(AdminRequiredMixin, ListView):
    required_permission = 'projects.view'
    action_type = 'view'
    model = ProjectType
    template_name = 'projects/project_type_list.html'
    context_object_name = 'project_types'
    ordering = ['name']
    paginate_by = 10

    def get_queryset(self):
        from django.db.models import Count
        queryset = super().get_queryset().annotate(projects_count=Count('projects'))
        search_query = self.request.GET.get('search', '')
        if search_query:
            queryset = queryset.filter(name__icontains=search_query)
        return queryset

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['search'] = self.request.GET.get('search', '')
        context['form'] = ProjectTypeForm()
        return context


class ProjectTypeCreateView(AdminRequiredMixin, CreateView):
    required_permission = 'projects.add'
    action_type = 'add'
    model = ProjectType
    form_class = ProjectTypeForm
    template_name = 'projects/project_type_form.html'
    success_url = reverse_lazy('projects:project_type_list')

    def get_template_names(self):
        if self.request.headers.get('HX-Request') == 'true':
            return ['projects/partials/create_type_drawer.html']
        return [self.template_name]

    def form_valid(self, form):
        messages.success(self.request, 'Project type created successfully.')
        response = super().form_valid(form)
        if self.request.headers.get('HX-Request') == 'true':
            from django.http import HttpResponse
            return hx(refresh=True, close_modal=True)
        return response


class ProjectTypeUpdateView(AdminRequiredMixin, UpdateView):
    required_permission = 'projects.edit'
    action_type = 'edit'
    model = ProjectType
    form_class = ProjectTypeForm
    template_name = 'projects/project_type_form.html'
    success_url = reverse_lazy('projects:project_type_list')

    def get_template_names(self):
        if self.request.headers.get('HX-Request') == 'true':
            return ['projects/partials/edit_type_drawer.html']
        return [self.template_name]

    def form_valid(self, form):
        messages.success(self.request, 'Project type updated successfully.')
        response = super().form_valid(form)
        if self.request.headers.get('HX-Request') == 'true':
            from django.http import HttpResponse
            return hx(refresh=True, close_modal=True)
        return response


class ProjectTypeDeleteView(AdminRequiredMixin, DeleteView):
    required_permission = 'projects.delete'
    action_type = 'delete'
    model = ProjectType
    success_url = reverse_lazy('projects:project_type_list')

    def post(self, request, *args, **kwargs):
        self.object = self.get_object()
        if self.object.projects.exists():
            messages.error(request, 'Cannot delete this project type because it is referenced by existing projects.')
            return redirect('projects:project_type_list')
        messages.success(request, 'Project type deleted successfully.')
        return super().post(request, *args, **kwargs)


class _CsvEchoBuffer:
    def write(self, value):
        return value


def _stream_csv(rows_iter, filename):
    from django.http import StreamingHttpResponse
    writer = csv_writer(_CsvEchoBuffer())
    response = StreamingHttpResponse(
        (writer.writerow(row) for row in rows_iter),
        content_type='text/csv',
    )
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


class ExportProjectTasksCSVView(AdminRequiredMixin, View):
    required_permission = 'projects.export'
    action_type = 'export'
    def get(self, request, pk):
        return self._generate_csv(request, pk)

    def post(self, request, pk):
        return self._generate_csv(request, pk)

    def _generate_csv(self, request, pk):
        from apps.projects.services.status import task_effective_status

        project = get_scoped_project_or_404(
            user=request.user,
            pk=pk,
            codename='projects.export',
            action='export'
        )
        tasks = project.tasks.select_related('responsible_person').all().order_by('order')

        # Support selective export via task_ids
        raw_ids = request.POST.getlist('task_ids') or request.GET.getlist('task_ids')
        if not raw_ids and request.GET.get('task_ids'):
            raw_ids = [x.strip() for x in request.GET.get('task_ids').split(',') if x.strip()]
        elif not raw_ids and request.POST.get('task_ids_csv'):
            raw_ids = [x.strip() for x in request.POST.get('task_ids_csv').split(',') if x.strip()]

        task_ids = [int(x) for x in raw_ids if str(x).isdigit()]
        if task_ids:
            tasks = tasks.filter(pk__in=task_ids)

        filename = f"project_{project.id}_selected_tasks.csv" if task_ids else f"project_{project.id}_tasks.csv"

        def _rows():
            yield [
                'Order', 'Activity', 'Responsible Person', 'Planned Start', 'Planned Finish',
                'Actual Start', 'Actual Finish', 'Duration (Days)', 'Progress %',
                'Status', 'Effective Status', 'Milestone', 'Remarks'
            ]
            for task in tasks.iterator(chunk_size=200):
                resp_name = task.responsible_person.full_name if task.responsible_person else '-'
                yield [
                    task.order,
                    task.activity,
                    resp_name,
                    task.planned_start or '-',
                    task.planned_finish or '-',
                    task.actual_start or '-',
                    task.actual_finish or '-',
                    task.duration_days if task.duration_days is not None else '-',
                    f"{task.progress_percent}%",
                    task.status,
                    task_effective_status(task),
                    'Yes' if task.is_milestone else 'No',
                    task.remarks or '',
                ]

        return _stream_csv(_rows(), filename)


class ExportProjectManpowerCSVView(AdminRequiredMixin, View):
    required_permission = 'projects.export'
    action_type = 'export'
    def get(self, request, pk):
        project = get_scoped_project_or_404(
            user=request.user,
            pk=pk,
            codename='projects.export',
            action='export'
        )
        logs = project.manpower_logs.all().order_by('-date', 'trade')

        def _rows():
            yield ['Date', 'Trade', 'Required Count', 'Present Count']
            for log in logs.iterator(chunk_size=200):
                yield [
                    log.date,
                    log.trade,
                    log.required_count if log.required_count is not None else '-',
                    log.present_count if log.present_count is not None else '-',
                ]

        return _stream_csv(_rows(), f"project_{project.id}_manpower.csv")


class ExportProjectMaterialsCSVView(AdminRequiredMixin, View):
    required_permission = 'projects.export'
    action_type = 'export'
    def get(self, request, pk):
        project = get_scoped_project_or_404(
            user=request.user,
            pk=pk,
            codename='projects.export',
            action='export'
        )
        materials = project.materials.all().order_by('material_name')

        def _rows():
            yield ['Material Name', 'Unit', 'Required Qty', 'Received Qty', 'Balance', 'Remarks']
            for mat in materials.iterator(chunk_size=200):
                yield [
                    mat.material_name,
                    mat.unit,
                    mat.required_qty,
                    mat.received_qty,
                    mat.balance,
                    mat.remarks or '',
                ]

        return _stream_csv(_rows(), f"project_{project.id}_materials.csv")


class ProjectTaskShiftSubsequentView(AdminRequiredMixin, View):
    required_permission = 'projects.edit'
    action_type = 'edit'
    def post(self, request, pk):
        with transaction.atomic():
            task = get_scoped_project_task_or_404(request.user, pk=pk, action='edit', select_for_update=True)
            old_finish = task.planned_finish

            # Explicit confirmation param check
            confirm_shift = request.POST.get('confirm_shift') == 'true'

            form = ProjectTaskForm(request.POST, instance=task)
            if form.is_valid():
                new_finish = form.cleaned_data.get('planned_finish')

                # Save the task
                task = form.save()

                if confirm_shift and old_finish and new_finish and new_finish > old_finish:
                    delta = (new_finish - old_finish).days
                    if delta > 0:
                        subsequent_tasks = ProjectTask.objects.filter(
                            project=task.project,
                            order__gt=task.order
                        ).select_for_update()
                        for t in subsequent_tasks:
                            if t.planned_start:
                                t.planned_start += timedelta(days=delta)
                            if t.planned_finish:
                                t.planned_finish += timedelta(days=delta)
                            t.save()
                        messages.success(request, f'Task updated and shifted subsequent tasks by {delta} days.')
                    else:
                        messages.success(request, 'Task updated successfully.')
                else:
                    messages.success(request, 'Task updated successfully.')
            else:
                messages.error(request, 'Invalid form data.')

            if task.project:
                return redirect('projects:project_detail', pk=task.project.pk)
            return redirect('projects:global_task_list')


class ProjectRequestSignOffView(AdminRequiredMixin, View):
    required_permission = 'projects.edit'
    action_type = 'edit'

    def post(self, request, project_id):
        from django.core.signing import TimestampSigner
        from django.urls import reverse
        from apps.notifications.dispatch import send_email_notification

        project = get_scoped_project_or_404(
            user=request.user,
            pk=project_id,
            codename='projects.edit',
            action='edit',
        )
        role = request.POST.get('role')

        if role == 'consultant':
            email = project.consultant_email
            name = project.consultant
            stakeholder_type = 'Consultant'
        elif role == 'client_representative':
            email = project.client_email
            name = project.client_name
            stakeholder_type = 'Client Representative'
        else:
            messages.error(request, "Invalid sign-off role specified.")
            return redirect('projects:project_detail', pk=project_id)

        if not email:
            messages.error(request, f"No email address on file for {stakeholder_type}.")
            return redirect('projects:project_detail', pk=project_id)

        signer = TimestampSigner(salt='project-signoff')
        token = signer.sign_object({'project_id': project.pk, 'role': role})
        signoff_url = request.build_absolute_uri(
            reverse('projects:public_signoff', kwargs={'token': token})
        )
        subject = f"Sign-off Requested: {project.name}"
        message = (
            f"Hello {name or stakeholder_type},\n\n"
            f"You are requested to sign off on the work plan for project '{project.name}'.\n"
            f"Please open this secure one-time link (valid for 7 days) to confirm your sign-off:\n"
            f"{signoff_url}\n\n"
            f"Regards,\nFieldTrack System"
        )

        transaction.on_commit(lambda: send_email_notification(email, subject, message))
        messages.success(request, f"The sign-off request to {stakeholder_type} ({email}) is on its way.")
        return redirect('projects:project_detail', pk=project_id)


class PublicSignOffView(View):
    """Public one-time signed-token sign-off page for external Consultant / Client Rep."""
    SIGNING_SALT = 'project-signoff'
    MAX_AGE_SECONDS = 7 * 24 * 3600

    def _decode_token(self, token):
        from django.core.signing import BadSignature, SignatureExpired, TimestampSigner
        signer = TimestampSigner(salt=self.SIGNING_SALT)
        try:
            payload = signer.unsign_object(token, max_age=self.MAX_AGE_SECONDS)
        except SignatureExpired:
            return None, "This sign-off link has expired."
        except BadSignature:
            return None, "This sign-off link is invalid."

        if not isinstance(payload, dict):
            return None, "Invalid sign-off payload."
        role = payload.get('role')
        project_id = payload.get('project_id')
        if role not in ('consultant', 'client_representative') or not project_id:
            return None, "Invalid sign-off target."
        return payload, None

    def get(self, request, token):
        payload, err = self._decode_token(token)
        if err:
            return render(request, 'projects/public_signoff.html', {'error': err}, status=400)

        project = get_object_or_404(Project.objects.only('id', 'name'), pk=payload['project_id'])
        sign_off = ProjectSignOff.objects.filter(project=project).first()
        role = payload['role']
        already_signed = bool(sign_off and getattr(sign_off, f"{role}_signed_at", None) is not None)
        return render(request, 'projects/public_signoff.html', {
            'project_name': project.name,
            'role_label': 'Consultant' if role == 'consultant' else 'Client Representative',
            'already_signed': already_signed,
            'token': token,
        })

    def post(self, request, token):
        from django.utils import timezone
        from apps.audit.services import AuditService
        from apps.audit.utils import get_trusted_client_ip

        payload, err = self._decode_token(token)
        if err:
            return render(request, 'projects/public_signoff.html', {'error': err}, status=400)

        role = payload['role']
        role_label = 'Consultant' if role == 'consultant' else 'Client Representative'
        name = (request.POST.get('name') or '').strip()
        client_ip = get_trusted_client_ip(request) or None

        with transaction.atomic():
            project = get_object_or_404(Project.objects.only('id', 'name'), pk=payload['project_id'])
            sign_off, _ = ProjectSignOff.objects.select_for_update().get_or_create(project=project)

            if getattr(sign_off, f"{role}_signed_at", None) is not None:
                return render(request, 'projects/public_signoff.html', {
                    'project_name': project.name,
                    'role_label': role_label,
                    'already_signed': True,
                    'error': 'This sign-off link has already been used.',
                }, status=400)

            if not name:
                return render(request, 'projects/public_signoff.html', {
                    'project_name': project.name,
                    'role_label': role_label,
                    'already_signed': False,
                    'token': token,
                    'error': 'Please enter your full name to confirm sign-off.',
                }, status=400)

            now = timezone.now()
            if role == 'consultant':
                sign_off.consultant_name = name
                sign_off.consultant_signed_at = now
                sign_off.consultant_ip = client_ip
            else:
                sign_off.client_representative_name = name
                sign_off.client_representative_signed_at = now
                sign_off.client_representative_ip = client_ip
            sign_off.save()
            notices.project_changed(project, f'Signed off by the {role_label.lower()}', message=f'{name} signed off as {role_label.lower()}.')

            AuditService.log_event(
                actor=None,
                action="project_signoff_public",
                instance=sign_off,
                module="projects",
                object_type="Project",
                object_id=str(project.pk),
                object_label=project.name,
                reason=f"External {role_label} signed off as '{name}' from IP {client_ip or 'unknown'}",
            )

        return render(request, 'projects/public_signoff.html', {
            'project_name': project.name,
            'role_label': role_label,
            'confirmed': True,
            'signer_name': name,
        })


class GlobalTaskListView(RoleRequiredMixin, LateParts, ListView):
    late_parts = {'dialogs': 'projects/partials/any_task_dialogs.html'}
    required_permission = 'projects.view'
    action_type = 'view'
    model = ProjectTask
    template_name = 'projects/global_task_list.html'
    context_object_name = 'tasks'
    paginate_by = 20

    def get_queryset(self):
        from django.utils.dateparse import parse_date
        base_qs = ProjectTask.objects.select_related('project', 'project__branch', 'responsible_person').all().order_by('project__name', 'order')
        qs = get_scoped_project_task_queryset(self.request.user, action='view', base_qs=base_qs)

        # Apply validated filters (ignore invalid params instead of 500)
        employee_raw = (self.request.GET.get('employee') or '').strip()
        project_raw = (self.request.GET.get('project') or '').strip()
        status = (self.request.GET.get('status') or '').strip()
        date_start_raw = (self.request.GET.get('date_start') or '').strip()
        date_end_raw = (self.request.GET.get('date_end') or '').strip()

        if employee_raw.isdigit():
            qs = qs.filter(responsible_person_id=int(employee_raw))
        if project_raw.isdigit():
            qs = qs.filter(project_id=int(project_raw))
        if status in dict(ProjectTask.STATUS_CHOICES):
            from apps.projects.services.status import effective_status_expression
            qs = qs.annotate(eff_status=effective_status_expression()).filter(eff_status=status)
        if date_start_raw:
            try:
                parsed_start = parse_date(date_start_raw)
            except ValueError:
                parsed_start = None
            if parsed_start:
                qs = qs.filter(planned_start__gte=parsed_start)
        if date_end_raw:
            try:
                parsed_end = parse_date(date_end_raw)
            except ValueError:
                parsed_end = None
            if parsed_end:
                qs = qs.filter(planned_finish__lte=parsed_end)

        return qs

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        # Group only the current page's tasks instead of evaluating the full queryset
        all_tasks = list(context['page_obj'].object_list) if context.get('page_obj') else list(self.object_list)
        individual_tasks = sorted((t for t in all_tasks if t.project_id is None), key=lambda x: x.order)
        context['individual_tasks'] = individual_tasks

        from collections import defaultdict
        project_groups = defaultdict(list)
        for t in all_tasks:
            if t.project_id is not None:
                project_groups[t.project].append(t)

        project_list = []
        for proj, proj_tasks in project_groups.items():
            completed = sum(1 for t in proj_tasks if t.status == 'Completed')
            total = len(proj_tasks)
            proj_tasks.sort(key=lambda x: x.order)
            project_list.append({
                'project': proj,
                'tasks': proj_tasks,
                'total_tasks': total,
                'completed_tasks': completed,
                'progress_percent': proj.progress_percent
            })

        project_list.sort(key=lambda x: x['project'].name)

        context['project_list'] = project_list
        if getattr(self.request.user, 'is_superuser', False):
            emp_qs = EmployeeProfile.objects.filter(is_active=True)
        else:
            emp_qs = get_scoped_employee_queryset(
                self.request.user, permission_code='projects.view', action='view'
            )
        context['employees'] = emp_qs.only('id', 'full_name').order_by('full_name')
        context['projects'] = get_scoped_project_queryset(self.request.user, codename='projects.view', action='view').only('id', 'name').order_by('name')
        context['statuses'] = ProjectTask.STATUS_CHOICES
        context['may_edit'] = can(self.request.user, 'projects.edit')

        # Preserve filter selections
        context['selected_employee'] = self.request.GET.get('employee', '')
        context['selected_project'] = self.request.GET.get('project', '')
        context['selected_status'] = self.request.GET.get('status', '')
        context['selected_date_start'] = self.request.GET.get('date_start', '')
        context['selected_date_end'] = self.request.GET.get('date_end', '')

        get_copy = self.request.GET.copy()
        if 'page' in get_copy:
            del get_copy['page']
        context['query_string'] = get_copy.urlencode()
        return context


class GlobalTaskCreateView(RoleRequiredMixin, CreateView):
    required_permission = 'projects.add'
    action_type = 'add'
    model = ProjectTask
    form_class = GlobalProjectTaskForm
    template_name = 'projects/global_task_form.html'
    success_url = reverse_lazy('projects:global_task_list')

    def get_form(self, form_class=None):
        form = super().get_form(form_class)
        form.fields['project'].queryset = get_scoped_project_queryset(
            self.request.user, codename='projects.edit', action='edit'
        ).order_by('name')
        return form

    def get(self, request, *args, **kwargs):
        if request.headers.get('HX-Request') == 'true' and ('project' in request.GET or 'assignment_mode' in request.GET):
            project_id = request.GET.get('project')
            mode = request.GET.get('assignment_mode', 'project')
            form = self.get_form_class()(initial={'project': project_id, 'assignment_mode': mode})
            form.fields['project'].queryset = get_scoped_project_queryset(
                self.request.user, codename='projects.edit', action='edit'
            ).order_by('name')
            return render(request, 'projects/partials/responsible_person_select.html', {
                'form': form,
                'project_id': project_id,
                'mode': mode,
            })
        return super().get(request, *args, **kwargs)

    def post(self, request, *args, **kwargs):
        attachments = request.FILES.getlist('assignment_attachments')
        from django.core.exceptions import ValidationError
        from apps.projects.models import validate_task_attachment
        for attachment in attachments:
            try:
                validate_task_attachment(attachment)
            except ValidationError as e:
                form = self.get_form()
                form.add_error(None, f"File validation failed for {attachment.name}: {e.message}")
                return self.form_invalid(form)
        return super().post(request, *args, **kwargs)

    def form_valid(self, form):
        with transaction.atomic():
            project = form.cleaned_data.get('project')
            if project:
                get_scoped_project_or_404(
                    self.request.user,
                    pk=project.pk,
                    codename='projects.edit',
                    action='edit',
                    select_for_update=True
                )
            response = super().form_valid(form)
            task = self.object
            project_label = task.project.name if task.project else 'Standalone Task'

            # Save multiple assignment/reference attachments if provided
            attachments = self.request.FILES.getlist('assignment_attachments')
            if attachments:
                from apps.projects.models import TaskAttachment
                for index, attachment in enumerate(attachments):
                    if index == 0 and not task.assignment_attachment:
                        task.assignment_attachment = attachment
                        task.save(update_fields=['assignment_attachment'])
                    TaskAttachment.objects.create(
                        task=task,
                        file=attachment,
                        attachment_type='assignment'
                    )

            # Notify newly assigned employee
            if task.responsible_person and task.responsible_person.user:
                Notification.objects.create(
                    recipient=task.responsible_person.user,
                    employee=task.responsible_person,
                    title=f"New Task Assigned: {task.activity}",
                    message=f"You have been assigned to task '{task.activity}' ({project_label}).",
                    notif_type='task_assigned'
                )
                subject = f"New Task Assigned: {task.activity}"
                message = (
                    f"Hello {task.responsible_person.full_name},\n\n"
                    f"You have been assigned to the following task ({project_label}):\n"
                    f"Task: {task.activity}\n"
                    f"Planned: {task.planned_start or '—'} to {task.planned_finish or '—'}\n"
                    f"Status: {task.status}\n\n"
                )
                if task.assignment_attachment:
                    message += f"See attached reference file: {task.assignment_attachment.url}\n\n"
                message += "Regards,\nFieldTrack System"
                resp_user = task.responsible_person.user
                transaction.on_commit(lambda: send_email_notification(resp_user, subject, message))

            messages.success(self.request, 'Task created successfully.')
            return response


from django.http import JsonResponse
from django.views.decorators.http import require_POST
from django.contrib.auth.decorators import login_required
from apps.staff.views import check_staff_role
import json

@login_required
@require_POST
def staff_task_complete(request, pk):
    if not check_staff_role(request.user):
        return JsonResponse({'error': 'Unauthorized'}, status=403)

    if request.content_type == 'application/json':
        try:
            data = json.loads(request.body)
        except (ValueError, UnicodeDecodeError):
            return JsonResponse({'error': 'Invalid JSON payload.'}, status=400)
        if not isinstance(data, dict):
            return JsonResponse({'error': 'JSON payload must be an object.'}, status=400)
    else:
        data = request.POST

    note = data.get('note', '')
    if not isinstance(note, str):
        return JsonResponse({'error': 'Note must be text.'}, status=400)
    progress_percent = data.get('progress_percent', 100)

    if type(progress_percent) is int or isinstance(progress_percent, str):
        try:
            progress_percent = int(progress_percent)
            if progress_percent < 0 or progress_percent > 100:
                return JsonResponse({'error': 'Progress percent must be between 0 and 100.'}, status=400)
        except (ValueError, TypeError):
            return JsonResponse({'error': 'Invalid progress percent.'}, status=400)
    else:
        return JsonResponse({'error': 'Invalid progress percent.'}, status=400)

    completion_attachments = request.FILES.getlist('completion_attachments')
    if completion_attachments:
        from django.core.exceptions import ValidationError
        from apps.projects.models import validate_task_attachment
        for attachment in completion_attachments:
            try:
                validate_task_attachment(attachment)
            except ValidationError as e:
                return JsonResponse({'error': f"File validation failed for {attachment.name}: {e.message}"}, status=400)

    with transaction.atomic():
        scoped_qs = get_scoped_project_task_queryset(request.user, action='view')
        if not scoped_qs.filter(pk=pk).exists():
            if ProjectTask.objects.filter(pk=pk).exists():
                return JsonResponse({'error': 'Permission denied'}, status=403)
            return JsonResponse({'error': 'Task not found'}, status=404)
        task = ProjectTask.objects.select_for_update().get(pk=pk)

        employee = getattr(request.user, 'employee_profile', None)

        is_pm = bool(employee and task.project and task.project.project_managers.filter(id=employee.id).exists())
        has_scoped_edit = get_scoped_project_task_queryset(request.user, action='edit').filter(pk=task.pk).exists()
        is_manager_or_admin = bool(request.user.is_superuser or has_scoped_edit)

        if task.responsible_person:
            # Assigned tasks may be submitted only by the assigned employee
            if not employee or task.responsible_person_id != employee.id:
                return JsonResponse({'error': 'Only the assigned employee can submit this task.'}, status=403)
        else:
            # Unassigned tasks may be completed only by an authorized scoped editor (incl. non-revoked PM) or superuser
            if not is_manager_or_admin:
                return JsonResponse({'error': 'Only project managers or authorized editors can update unassigned tasks.'}, status=403)

        # Save attachments
        if completion_attachments:
            from apps.projects.models import TaskAttachment
            for index, attachment in enumerate(completion_attachments):
                if index == 0 and not task.completion_attachment:
                    task.completion_attachment = attachment
                    task.save(update_fields=['completion_attachment'])

                TaskAttachment.objects.create(
                    task=task,
                    file=attachment,
                    attachment_type='completion'
                )

        if not task.responsible_person and is_manager_or_admin:
            task.progress_percent = progress_percent
            task.pending_progress_percent = None
            task.employee_note = note
            task.pending_employee_note = ""
            if progress_percent == 100:
                task.status = 'Completed'
                if not task.completed_at:
                    task.completed_at = timezone.now()
            else:
                task.status = 'In Progress'
        elif task.responsible_person and (request.user.is_superuser or (is_pm and has_scoped_edit)):
            task.progress_percent = progress_percent
            task.pending_progress_percent = None
            task.employee_note = note
            task.pending_employee_note = ""
            if progress_percent == 100:
                task.status = 'Completed'
                if not task.completed_at:
                    task.completed_at = timezone.now()
            else:
                task.status = 'In Progress'
        else:
            task.pending_progress_percent = progress_percent
            task.pending_employee_note = note
            task.status = 'Under Review'

        task.save()

        progress = task.project.progress_percent if task.project else 0
        return JsonResponse({
            'success': True,
            'progress_percent': progress,
            'completion_attachment_url': task.completion_attachment.url if task.completion_attachment else None
        })


def check_task_view_permission(user, task):
    if not user or not user.is_authenticated or not task:
        return False
    return get_scoped_project_task_queryset(user, action='view').filter(pk=task.pk).exists()


@login_required
def task_detail_api(request, pk):
    import os
    scoped_qs = get_scoped_project_task_queryset(request.user, action='view')
    task = scoped_qs.select_related('project', 'project__branch', 'responsible_person').filter(pk=pk).first()
    if not task:
        if ProjectTask.objects.filter(pk=pk).exists():
            return JsonResponse({'error': 'Permission denied'}, status=403)
        return JsonResponse({'error': 'Task not found'}, status=404)

    attachments_data = []
    # Fetch from TaskAttachment
    for att in task.attachments.all():
        name = att.filename
        ext = os.path.splitext(name)[1].lower()
        is_image = ext in ['.jpg', '.jpeg', '.png']
        is_pdf = ext == '.pdf'
        attachments_data.append({
            'url': att.file.url,
            'name': name,
            'type': att.attachment_type,
            'is_image': is_image,
            'is_pdf': is_pdf
        })

    # Also support legacy files if not already in TaskAttachment
    legacy_assignment = task.assignment_attachment
    if legacy_assignment and not any(a['url'] == legacy_assignment.url for a in attachments_data):
        name = os.path.basename(legacy_assignment.name)
        ext = os.path.splitext(name)[1].lower()
        attachments_data.append({
            'url': legacy_assignment.url,
            'name': name,
            'type': 'assignment',
            'is_image': ext in ['.jpg', '.jpeg', '.png'],
            'is_pdf': ext == '.pdf'
        })
    legacy_completion = task.completion_attachment
    if legacy_completion and not any(a['url'] == legacy_completion.url for a in attachments_data):
        name = os.path.basename(legacy_completion.name)
        ext = os.path.splitext(name)[1].lower()
        attachments_data.append({
            'url': legacy_completion.url,
            'name': name,
            'type': 'completion',
            'is_image': ext in ['.jpg', '.jpeg', '.png'],
            'is_pdf': ext == '.pdf'
        })

    replies_data = []
    for reply in task.replies.select_related('user', 'user__employee_profile').order_by('created_at'):
        emp = getattr(reply.user, 'employee_profile', None)
        full_name = emp.full_name if emp else (reply.user.email or reply.user.phone or "Unknown User")
        role = reply.user.role.capitalize() if hasattr(reply.user, 'role') else 'User'
        photo_url = emp.profile_photo.url if emp and emp.profile_photo else None

        replies_data.append({
            'author_name': full_name,
            'author_role': role,
            'author_photo_url': photo_url,
            'message': reply.message,
            'created_at': reply.created_at.strftime('%d/%m/%Y %H:%M')
        })

    data = {
        'id': task.id,
        'order': task.order,
        'activity': task.activity,
        'project_id': task.project_id,
        'project_name': task.project.name if task.project else 'Standalone Task',
        'branch_name': task.project.branch.name if task.project and task.project.branch else 'Global Workspace',
        'responsible_person_id': task.responsible_person_id,
        'responsible_person_name': task.responsible_person.full_name if task.responsible_person else 'Unassigned',
        'planned_start': task.planned_start.strftime('%d/%m/%Y') if task.planned_start else '—',
        'planned_finish': task.planned_finish.strftime('%d/%m/%Y') if task.planned_finish else '—',
        'raw_planned_start': task.planned_start.strftime('%Y-%m-%d') if task.planned_start else '',
        'raw_planned_finish': task.planned_finish.strftime('%Y-%m-%d') if task.planned_finish else '',
        'duration_days': f"{task.duration_days} days" if task.duration_days else '—',
        'raw_duration_days': task.duration_days or '',
        'status': task.status,
        'points': task.points,
        'remarks': task.remarks or '',
        'employee_note': task.employee_note or '',
        'progress_percent': task.progress_percent,
        'pending_progress_percent': task.pending_progress_percent,
        'pending_employee_note': task.pending_employee_note or '',
        'completed_at': task.completed_at.strftime('%d/%m/%Y %H:%M') if task.completed_at else '—',
        'attachments': attachments_data,
        'replies': replies_data
    }
    return JsonResponse(data)


@login_required
@require_POST
def task_add_reply_api(request, pk):
    if request.content_type == 'application/json':
        try:
            payload = json.loads(request.body)
        except (ValueError, UnicodeDecodeError):
            return JsonResponse({'error': 'Invalid JSON payload.'}, status=400)
        if not isinstance(payload, dict):
            return JsonResponse({'error': 'JSON payload must be an object.'}, status=400)
    else:
        payload = request.POST

    message = payload.get('message', '')
    if not isinstance(message, str):
        return JsonResponse({'error': 'Message must be text.'}, status=400)
    message = message.strip()

    if not message:
        return JsonResponse({'error': 'Message cannot be empty'}, status=400)

    with transaction.atomic():
        scoped_qs = get_scoped_project_task_queryset(request.user, action='view')
        if not scoped_qs.filter(pk=pk).exists():
            if ProjectTask.objects.filter(pk=pk).exists():
                return JsonResponse({'error': 'Permission denied'}, status=403)
            return JsonResponse({'error': 'Task not found'}, status=404)
        task = ProjectTask.objects.select_for_update().get(pk=pk)

        from apps.projects.models import ProjectTaskReply
        ProjectTaskReply.objects.create(
            task=task,
            user=request.user,
            message=message
        )
        notices.task_commented(task, request.user, message)

        replies_data = []
        for r in task.replies.select_related('user', 'user__employee_profile').order_by('created_at'):
            emp = getattr(r.user, 'employee_profile', None)
            full_name = emp.full_name if emp else (r.user.email or r.user.phone or "Unknown User")
            role = r.user.role.capitalize() if hasattr(r.user, 'role') else 'User'
            photo_url = emp.profile_photo.url if emp and emp.profile_photo else None

            replies_data.append({
                'author_name': full_name,
                'author_role': role,
                'author_photo_url': photo_url,
                'message': r.message,
                'created_at': r.created_at.strftime('%d/%m/%Y %H:%M')
            })

        return JsonResponse({
            'success': True,
            'replies': replies_data
        })


@login_required
@require_POST
def task_approve_api(request, pk):
    action = request.POST.get('action', 'approve')
    if action not in ('approve', 'reject'):
        return JsonResponse({'error': 'Invalid action'}, status=400)

    with transaction.atomic():
        scoped_qs = get_scoped_project_task_queryset(request.user, action='view')
        if not scoped_qs.filter(pk=pk).exists():
            if ProjectTask.objects.filter(pk=pk).exists():
                return JsonResponse({'error': 'Permission denied'}, status=403)
            return JsonResponse({'error': 'Task not found'}, status=404)
        task = ProjectTask.objects.select_for_update().get(pk=pk)

        has_scoped_edit = get_scoped_project_task_queryset(request.user, action='edit').filter(pk=task.pk).exists()

        if not (request.user.is_superuser or has_scoped_edit):
            return JsonResponse({'error': 'Permission denied'}, status=403)

        if task.status != 'Under Review' and task.pending_progress_percent is None:
            return JsonResponse(
                {'error': 'This task has no pending submission to review.'},
                status=400,
            )

        from apps.projects.services.task_status import apply_task_status, parse_optional_progress
        reason = (request.POST.get('reason') or '').strip()
        task.already_told = True  # the answer below says it in one message

        if action == 'approve':
            if task.pending_progress_percent is not None:
                task.progress_percent = task.pending_progress_percent
            else:
                task.progress_percent = 100

            if task.pending_employee_note:
                task.employee_note = task.pending_employee_note

            task.pending_progress_percent = None
            task.pending_employee_note = ""

            target_status = 'Completed' if task.progress_percent == 100 else 'In Progress'
            apply_task_status(
                task,
                target_status,
                actor=request.user,
                progress_percent=parse_optional_progress(task.progress_percent),
            )
        else:
            task.pending_progress_percent = None
            task.pending_employee_note = ""

            target_status = 'In Progress' if task.progress_percent > 0 else 'Not Started'
            apply_task_status(
                task,
                target_status,
                actor=request.user,
                progress_percent=parse_optional_progress(task.progress_percent),
            )

            if reason:
                from apps.projects.models import ProjectTaskReply
                ProjectTaskReply.objects.create(
                    task=task,
                    user=request.user,
                    message=f"Rejected: {reason}",
                )

        if task.responsible_person and task.responsible_person.user:
            from apps.notifications.dispatch import log_activity
            resp_user = task.responsible_person.user
            project_name = task.project.name if task.project else ''
            activity_text = task.activity
            task_status = task.status
            task_progress = task.progress_percent
            actor_user = request.user

            def _notify_employee():
                if action == 'approve':
                    subject = f"Task Submission Approved: {activity_text}"
                    msg = (
                        f"Your submission for task '{activity_text}' in project '{project_name}' "
                        f"was approved (Status: {task_status}, Progress: {task_progress}%)."
                    )
                    verb = 'task_approved'
                else:
                    subject = f"Task Submission Rejected: {activity_text}"
                    msg = (
                        f"Your submission for task '{activity_text}' in project '{project_name}' "
                        f"was rejected (Status: {task_status})."
                    )
                    if reason:
                        msg += f"\nReason: {reason}"
                    verb = 'task_rejected'

                log_activity(
                    actor=actor_user,
                    verb=verb,
                    target=task,
                    metadata={'title': subject, 'message': msg, 'reason': reason},
                    notify_users=[resp_user],
                    email_also=True,
                )

            transaction.on_commit(_notify_employee)

        return JsonResponse({
            'success': True,
            'status': task.status,
            'progress_percent': task.progress_percent,
            'project_progress': task.project.progress_percent if task.project else 0
        })


# ─────────────────────────────────────────────────────────────────────────────
# Gantt View (G2)
# ─────────────────────────────────────────────────────────────────────────────

class ProjectGanttView(RoleRequiredMixin, View):
    required_permission = 'projects.view'
    action_type = 'view'
    """
    Renders an Alpine.js-driven dynamic Gantt chart for a single project.
    Provides live interactive view switching between:
    1. Excel Project Planner Live Matrix View (same-to-same layout with daily cell highlights)
    2. Interactive SVG Bar Timeline View (with dependencies, milestones, today line)
    3. Multi-Zone / Activity Schedule Matrix View
    """

    def get(self, request, pk):
        from django.db.models import Prefetch
        import json
        from datetime import timedelta

        base_qs = Project.objects.select_related('branch', 'project_type').prefetch_related(
            'project_managers', 'site_engineers', 'project_members',
            Prefetch(
                'tasks',
                queryset=ProjectTask.objects.select_related('responsible_person')
                .prefetch_related('predecessor_deps', 'successor_deps')
                .order_by('order')
            )
        )
        project = get_scoped_project_or_404(
            user=request.user,
            pk=pk,
            codename='projects.view',
            action='view',
            base_qs=base_qs
        )

        tasks = list(project.tasks.all())

        # Determine chart date range
        dates = []
        for t in tasks:
            if t.planned_start:
                dates.append(t.planned_start)
            if t.planned_finish:
                dates.append(t.planned_finish)
            if t.baseline_start:
                dates.append(t.baseline_start)
            if t.baseline_finish:
                dates.append(t.baseline_finish)
            if t.actual_start:
                dates.append(t.actual_start)
            if t.actual_finish:
                dates.append(t.actual_finish)

        today = date.today()
        if dates:
            chart_start = min(dates)
            chart_end = max(dates)
        else:
            chart_start = project.start_date or today
            chart_end = (project.completion_date or today + timedelta(days=30))

        if chart_end <= chart_start:
            chart_end = chart_start + timedelta(days=1)

        total_days = (chart_end - chart_start).days + 1

        def to_pct(d):
            """Convert a date to an offset percentage from chart_start."""
            if not d:
                return None
            delta = (d - chart_start).days
            return round((delta / total_days) * 100, 2)

        def dur_pct(start, finish):
            """Width percentage for a bar from start to finish inclusive."""
            if not start or not finish:
                return None
            d = (finish - start).days + 1
            return round((d / total_days) * 100, 2)

        gantt_tasks = []
        for t in tasks:
            deps = []
            for dep in t.predecessor_deps.all():
                deps.append({
                    'predecessor_id': dep.predecessor_id,
                    'type': dep.dep_type,
                    'lag': dep.lag_days,
                })

            gantt_tasks.append({
                'id': t.id,
                'order': t.order,
                'activity': t.activity,
                'responsible': t.responsible_person.full_name if t.responsible_person else None,
                'planned_start': t.planned_start.isoformat() if t.planned_start else None,
                'planned_finish': t.planned_finish.isoformat() if t.planned_finish else None,
                'baseline_start': t.baseline_start.isoformat() if t.baseline_start else None,
                'baseline_finish': t.baseline_finish.isoformat() if t.baseline_finish else None,
                'actual_start': t.actual_start.isoformat() if t.actual_start else None,
                'actual_finish': t.actual_finish.isoformat() if t.actual_finish else None,
                'progress_percent': t.progress_percent,
                'is_milestone': t.is_milestone,
                'is_delayed': t.is_delayed,
                'status': t.status,
                'effective_status': t.effective_status,
                'left_pct': to_pct(t.planned_start),
                'width_pct': dur_pct(t.planned_start, t.planned_finish),
                'baseline_left_pct': to_pct(t.baseline_start),
                'baseline_width_pct': dur_pct(t.baseline_start, t.baseline_finish),
                'actual_left_pct': to_pct(t.actual_start),
                'actual_width_pct': dur_pct(t.actual_start, t.actual_finish),
                'dependencies': deps,
            })

        # Build month/week headers for the chart ruler
        ruler_months = []
        cursor = chart_start.replace(day=1)
        while cursor <= chart_end:
            next_month = (cursor.replace(day=28) + timedelta(days=4)).replace(day=1)
            month_end = min(next_month - timedelta(days=1), chart_end)
            left = to_pct(max(cursor, chart_start))
            width = dur_pct(max(cursor, chart_start), month_end)
            ruler_months.append({
                'label': cursor.strftime('%b %Y'),
                'left_pct': left,
                'width_pct': width,
            })
            cursor = next_month

        today_pct = to_pct(today) if chart_start <= today <= chart_end else None

        # ── 1. Monthly Master Schedule (from real scoped tasks) ──
        monthly_months = []
        monthly_slots = []
        monthly_tasks = []
        monthly_phases = []
        monthly_range_label = f"{chart_start.strftime('%b %Y')} – {chart_end.strftime('%b %Y')}"

        if tasks:
            cursor = chart_start.replace(day=1)
            end_month = chart_end.replace(day=1)
            m_idx = 0
            while cursor <= end_month:
                next_month = (cursor.replace(day=28) + timedelta(days=4)).replace(day=1)
                month_end_day = next_month - timedelta(days=1)
                mid_day = cursor.replace(day=15)
                label = cursor.strftime('%b %Y')
                start_col = 2 + (m_idx * 2)
                end_col = start_col + 1

                monthly_months.append({
                    'label': label,
                    'year': cursor.year,
                    'month': cursor.month,
                    'start_col': start_col,
                    'end_col': end_col,
                })
                monthly_slots.append({
                    'slot_idx': len(monthly_slots),
                    'col_idx': start_col,
                    'month_label': label,
                    'half_label': '1st',
                    'date_range': '1-15',
                    'is_second_half': False,
                    '_start': cursor,
                    '_end': min(mid_day, month_end_day),
                })
                monthly_slots.append({
                    'slot_idx': len(monthly_slots),
                    'col_idx': end_col,
                    'month_label': label,
                    'half_label': '2nd',
                    'date_range': '16-end',
                    'is_second_half': True,
                    '_start': cursor.replace(day=16),
                    '_end': month_end_day,
                })
                cursor = next_month
                m_idx += 1

            status_theme = {
                'Completed': 'bg-[#196B24] text-white',
                'In Progress': 'bg-[#0F9ED5] text-white',
                'Not Started': 'bg-[#156082] text-white',
            }
            for t in tasks:
                p_start = t.planned_start
                p_finish = t.planned_finish or p_start
                color_cls = status_theme.get(t.status, 'bg-[#3B82F6] text-white')
                if t.is_delayed:
                    color_cls = 'bg-[#DC2626] text-white'

                active_cols = set()
                if p_start and p_finish:
                    for slot in monthly_slots:
                        if p_start <= slot['_end'] and p_finish >= slot['_start']:
                            active_cols.add(slot['col_idx'])

                # Only the half months with a bar, by number: the page draws the empty ones itself.
                bars = {}
                for slot in monthly_slots:
                    col_num = slot['col_idx']
                    if col_num in active_cols:
                        starts = col_num - 1 not in active_cols
                        bars[slot['slot_idx']] = said({'start': starts, 'end': col_num + 1 not in active_cols,
                                                       'badge': 'MILESTONE' if starts and t.is_milestone else ''})

                monthly_tasks.append({
                    'id': t.id,
                    'color': color_cls,
                    'bars': bars,
                })

            for slot in monthly_slots:
                slot.pop('_start', None)
                slot.pop('_end', None)

            monthly_phases = [
                {'name': 'Project Schedule', 'task_count': len(monthly_tasks), 'color': 'text-sky-700 dark:text-sky-400'}
            ]

        # ── 2. Daily Planner Matrix Dataset (capped at 60 days per page) ──
        planner_window = 60
        try:
            planner_offset = max(0, int(request.GET.get('planner_offset', 0)))
        except (TypeError, ValueError):
            planner_offset = 0
        if planner_offset >= total_days:
            planner_offset = max(0, ((total_days - 1) // planner_window) * planner_window)

        planner_start_date = chart_start + timedelta(days=planner_offset)
        window_days = min(planner_window, max(1, total_days - planner_offset))
        planner_end_date = planner_start_date + timedelta(days=window_days - 1)
        planner_has_prev = planner_offset > 0
        planner_prev_offset = max(0, planner_offset - planner_window)
        planner_has_next = (planner_offset + window_days) < total_days
        planner_next_offset = planner_offset + planner_window

        planner_days = []
        for i in range(window_days):
            d = planner_start_date + timedelta(days=i)
            planner_days.append({
                'day_num': planner_offset + i + 1,
                'weekday': d.strftime('%a').upper(),
                'date_str': d.strftime('%d-%b'),
                'iso': d.isoformat(),
            })

        planner_tasks = []
        for t in tasks:
            dur = t.duration_days
            if not dur and t.planned_start and t.planned_finish:
                dur = max(1, (t.planned_finish - t.planned_start).days + 1)
            dur = dur or 1
            p_start = t.planned_start
            p_finish = t.planned_finish or (p_start + timedelta(days=dur - 1) if p_start else None)
            pct = t.progress_percent or 0
            completed_days = round((pct / 100.0) * dur) if dur else 0

            cells = []  # one letter a day: done, planned, beyond the plan, actual start
            for d_info in planner_days:
                d_obj = chart_start + timedelta(days=d_info['day_num'] - 1)
                in_plan = bool(p_start and p_finish and p_start <= d_obj <= p_finish)
                in_progress = bool(in_plan and p_start and (d_obj - p_start).days < completed_days)
                is_act = bool(t.actual_start and d_obj == t.actual_start)
                is_beyond = bool(t.actual_finish and p_finish and p_finish < d_obj <= t.actual_finish)

                if in_progress:
                    cells.append('d')
                elif in_plan:
                    cells.append('p')
                elif is_beyond:
                    cells.append('b')
                elif is_act:
                    cells.append('a')
                else:
                    cells.append('.')

            act_dur = None
            if t.actual_start and t.actual_finish:
                act_dur = max(1, (t.actual_finish - t.actual_start).days + 1)
            elif t.actual_start:
                act_dur = max(1, (today - t.actual_start).days + 1)

            planner_tasks.append({
                'id': t.id,  # the chart takes what both tables show from allTasks
                'plan_duration': dur,
                'plan_end': p_finish.strftime('%Y-%m-%d') if p_finish and not t.planned_finish else None,
                'actual_start': t.actual_start.strftime('%Y-%m-%d') if t.actual_start else '—',
                'actual_duration': act_dur or '—',
                'cells': ''.join(cells),
            })

        gantt_payload = {
            'allTasks': [said({**task, 'effective_status': task['effective_status'] if task['effective_status'] != task['status'] else None}) for task in gantt_tasks],
            'rulerMonths': ruler_months,
            'monthlySchedule': monthly_tasks,
            'monthlySlots': monthly_slots,
            'monthlyMonths': monthly_months,
            'monthlyPhases': monthly_phases,
            'monthlyRangeLabel': monthly_range_label,
            'monthlyMonthCount': len(monthly_months),
            'monthlySlotCount': len(monthly_slots),
            'plannerDays': planner_days,
            'plannerTasks': [said(task) for task in planner_tasks],
            'todayPct': today_pct,
            'totalDays': total_days,
        }
        context = {
            'project': project,
            'tasks_count': len(tasks),
            'gantt_payload': gantt_payload,
            'gantt_data': json_script(gantt_payload, 'gantt-payload-data', encoder=Tight),
            'gantt_tasks_json': json.dumps(gantt_tasks),
            'chart_start': chart_start,
            'chart_end': chart_end,
            'today': today,
            'today_pct': today_pct,
            'total_days': total_days,
            'planner_offset': planner_offset,
            'planner_start_date': planner_start_date,
            'planner_end_date': planner_end_date,
            'planner_has_prev': planner_has_prev,
            'planner_prev_offset': planner_prev_offset,
            'planner_has_next': planner_has_next,
            'planner_next_offset': planner_next_offset,
        }
        return render(request, 'projects/project_gantt.html', context)


class ProjectGanttGlobalView(RoleRequiredMixin, ListView):
    """Global Gantt hub listing scoped projects with links to each project's Gantt."""
    required_permission = 'projects.view'
    action_type = 'view'
    model = Project
    template_name = 'projects/project_gantt_global.html'
    context_object_name = 'projects'
    paginate_by = 24

    def get_queryset(self):
        from django.db.models import Count, Q
        base_qs = Project.objects.select_related('branch', 'project_type').annotate(
            task_count=Count('tasks', distinct=True),
            completed_task_count=Count('tasks', filter=Q(tasks__status='Completed'), distinct=True),
        ).order_by('-updated_at', '-id')
        return get_scoped_project_queryset(
            self.request.user,
            codename='projects.view',
            action='view',
            base_qs=base_qs,
        )


class ProjectGanttExportView(RoleRequiredMixin, View):
    required_permission = 'projects.export'
    action_type = 'export'
    """
    Downloads a professionally formatted multi-sheet Excel workbook (.xlsx)
    for the project's Gantt schedule, matching the exact format of the
    reference Project Schedule and Planner spreadsheets.
    """

    def get(self, request, pk):
        from apps.projects.services.gantt_export import GanttExcelExportService
        from django.utils.text import slugify

        project = get_scoped_project_or_404(
            user=request.user,
            pk=pk,
            codename='projects.export',
            action='export',
            base_qs=Project.objects.prefetch_related('tasks__responsible_person')
        )

        xlsx_bytes = GanttExcelExportService.export_project_workbook(project)
        slug = slugify(project.name) or f"project_{project.pk}"
        filename = f"{slug}_gantt_schedule.xlsx"

        response = HttpResponse(
            xlsx_bytes,
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        return response


# ─────────────────────────────────────────────────────────────────────────────
# Task Dependency CRUD (G1)
# ─────────────────────────────────────────────────────────────────────────────

class TaskDependencyCreateView(AdminRequiredMixin, View):
    required_permission = 'projects.edit'
    action_type = 'edit'
    """
    HTMX-friendly endpoint: add a predecessor dependency for a given task (successor).
    POST: predecessor, dep_type, lag_days
    Validates same-project constraint, self-loop, and circular dependency.
    """

    def post(self, request, pk):
        with transaction.atomic():
            successor = get_scoped_project_task_or_404(request.user, pk=pk, action='edit', select_for_update=True)
            project = successor.project

            form = TaskDependencyForm(
                request.POST,
                project=project,
                successor=successor
            )

            if form.is_valid():
                dep = form.save(commit=False)
                dep.successor = successor
                try:
                    dep.save()
                    messages.success(
                        request,
                        f'Dependency added: #{dep.predecessor.order} {dep.predecessor.activity} '
                        f'→ #{successor.order} {successor.activity} [{dep.dep_type}, lag={dep.lag_days}d]'
                    )
                except Exception as e:
                    messages.error(request, f'Could not save dependency: {e}')
            else:
                for field, errors in form.errors.items():
                    for err in errors:
                        messages.error(request, f'{err}')

            referer = came_from(request)
            if referer:
                return redirect(referer)
            if project:
                return redirect('projects:project_detail', pk=project.pk)
            return redirect('projects:global_task_list')


class TaskDependencyDeleteView(AdminRequiredMixin, View):
    required_permission = 'projects.edit'
    action_type = 'edit'
    """Remove a single task dependency record."""

    def post(self, request, pk):
        with transaction.atomic():
            dep = get_scoped_task_dependency_or_404(request.user, pk=pk, action='edit', select_for_update=True)
            project_pk = dep.successor.project.pk if dep.successor.project else None
            dep.delete()
            messages.success(request, 'Task dependency removed.')
            referer = came_from(request)
            if referer:
                return redirect(referer)
            if project_pk:
                return redirect('projects:project_detail', pk=project_pk)
            return redirect('projects:global_task_list')


# ─────────────────────────────────────────────────────────────────────────────
# Gantt Excel Import Workflow
# ─────────────────────────────────────────────────────────────────────────────

class ProjectGanttImportView(RoleRequiredMixin, View):
    required_permission = 'projects.add'
    action_type = 'add'
    """
    Step 1: Upload & Initial Format Detection.
    Accepts .xlsx workbook, enforces code-level safety limits, discovers sheets,
    parses initial candidate tasks, and establishes staged batch foundation.
    """

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect(f"/login/?next={request.path}")
        return super().dispatch(request, *args, **kwargs)

    def get(self, request, pk):
        project = get_scoped_project_or_404(request.user, pk=pk, codename='projects.edit', action='edit')
        if not check_gantt_import_permission(request.user, project):
            raise PermissionDenied("You do not have permission to import Gantt tasks for this project.")

        context = {
            'project': project,
            'active_step': 1,
        }
        return render(request, 'projects/gantt_import.html', context)

    def post(self, request, pk):
        project = get_scoped_project_or_404(request.user, pk=pk, codename='projects.edit', action='edit')
        if not check_gantt_import_permission(request.user, project):
            raise PermissionDenied("You do not have permission to import Gantt tasks for this project.")

        uploaded_file = request.FILES.get('file')
        if not uploaded_file:
            context = {
                'project': project,
                'error': 'Please select an Excel (.xlsx) file to upload.',
                'error_field': 'file',
                'active_step': 1
            }
            if request.headers.get('HX-Request'):
                return render(request, 'projects/partials/gantt_import_upload_card.html', context, status=400)
            return render(request, 'projects/gantt_import.html', context, status=400)

        try:
            content, sha256_hash = WorkbookSafetyValidator.validate_file(uploaded_file, uploaded_file.name)
            parser = GanttWorkbookParser(content, uploaded_file.name)
            sheets_info = parser.discover_sheets()
            if not sheets_info:
                raise GanttImportError("Workbook does not contain any readable sheets.", code="no_sheets")

            # Cache file bytes for subsequent sheet-switching without re-uploading
            from django.core.cache import cache
            cache.set(f"gantt_file_{sha256_hash}", content, 3600 * 4)

            # Choose initial sheet: prefer first sheet with detectable rows
            selected_sheet = sheets_info[0]['name']
            for s in sheets_info:
                if s['total_rows'] > 0 and s['detected_format'] != 'unknown':
                    selected_sheet = s['name']
                    break

            default_emp_id = request.POST.get('default_employee_id')
            default_emp_id = int(default_emp_id) if default_emp_id and str(default_emp_id).isdigit() else None

            parse_res = parser.parse_sheet(selected_sheet, default_employee_id=default_emp_id)
            parser.close()

            # Annotate duplicates against existing project tasks
            annotated_rows = GanttDuplicateDetector.annotate_duplicates(project, parse_res['rows'])
            parse_res['stats']['duplicate'] = sum(1 for r in annotated_rows if r.get('is_duplicate'))

            # Create staged batch record
            batch = GanttImportStagingManager.create_batch(
                project=project,
                user=request.user,
                filename=uploaded_file.name,
                file_sha256=sha256_hash,
                detected_format=parse_res['detected_format'],
                selected_sheet=selected_sheet,
                staged_rows=annotated_rows,
                stats=parse_res['stats']
            )

            employees = EmployeeProfile.objects.filter(is_active=True).order_by('full_name')
            context = {
                'project': project,
                'batch': batch,
                'sheets': sheets_info,
                'selected_sheet': selected_sheet,
                'detected_format': parse_res['detected_format'],
                'calc_note': parse_res.get('calc_note', ''),
                'rows': annotated_rows,
                'stats': parse_res['stats'],
                'employees': employees,
                'current_filter': 'all',
                'active_step': 2,
            }

            if request.headers.get('HX-Request'):
                return render(request, 'projects/partials/gantt_import_preview.html', context)
            return render(request, 'projects/gantt_import.html', context)

        except GanttImportError as e:
            context = {
                'project': project,
                'error': e.message,
                'error_field': e.field or 'file',
                'active_step': 1
            }
            if request.headers.get('HX-Request'):
                return render(request, 'projects/partials/gantt_import_upload_card.html', context, status=400)
            messages.error(request, e.message)
            return render(request, 'projects/gantt_import.html', context, status=400)


class ProjectGanttImportPreviewView(RoleRequiredMixin, View):
    required_permission = 'projects.add'
    action_type = 'add'
    """
    Step 2: Preview, Sheet Switching, In-Place Row Corrections, & Re-Validation.
    Performs zero ProjectTask writes. Authoritative validation executed server-side.
    """

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect(f"/login/?next={request.path}")
        return super().dispatch(request, *args, **kwargs)

    def get(self, request, pk, batch_id):
        project = get_scoped_project_or_404(request.user, pk=pk, codename='projects.edit', action='edit')
        if not check_gantt_import_permission(request.user, project):
            raise PermissionDenied("You do not have permission to view this import batch.")

        batch = GanttImportStagingManager.get_staged_batch(str(batch_id), project, request.user)

        # Handle Sheet Switching if requested
        sheet_switch = request.GET.get('sheet')
        if sheet_switch and sheet_switch != batch.selected_sheet:
            from django.core.cache import cache
            raw_content = cache.get(f"gantt_file_{batch.file_sha256}")
            if raw_content:
                parser = GanttWorkbookParser(raw_content, batch.filename)
                parse_res = parser.parse_sheet(sheet_switch)
                parser.close()
                annotated = GanttDuplicateDetector.annotate_duplicates(project, parse_res['rows'])
                parse_res['stats']['duplicate'] = sum(1 for r in annotated if r.get('is_duplicate'))

                batch.selected_sheet = sheet_switch
                batch.detected_format = parse_res['detected_format']
                batch.staged_data = {'rows': annotated, 'stats': parse_res['stats']}
                batch.task_count = len(annotated)
                batch.save(update_fields=['selected_sheet', 'detected_format', 'staged_data', 'task_count', 'updated_at'])

        # Discover sheets if raw content is available
        sheets_info = []
        from django.core.cache import cache
        raw_content = cache.get(f"gantt_file_{batch.file_sha256}")
        if raw_content:
            try:
                p = GanttWorkbookParser(raw_content, batch.filename)
                sheets_info = p.discover_sheets()
                p.close()
            except Exception:
                pass

        staged_data = batch.staged_data or {}
        rows = [dict(row, staged_index=index) for index, row in enumerate(staged_data.get('rows', []))]
        stats = staged_data.get('stats', {})

        filter_type = request.GET.get('filter', 'all')
        if filter_type == 'valid':
            filtered_rows = [r for r in rows if not r.get('errors') and not r.get('warnings') and not r.get('excluded')]
        elif filter_type == 'warning':
            filtered_rows = [r for r in rows if r.get('warnings') and not r.get('errors') and not r.get('excluded')]
        elif filter_type == 'invalid':
            filtered_rows = [r for r in rows if r.get('errors') and not r.get('excluded')]
        elif filter_type == 'duplicate':
            filtered_rows = [r for r in rows if r.get('is_duplicate')]
        elif filter_type == 'excluded':
            filtered_rows = [r for r in rows if r.get('excluded')]
        else:
            filtered_rows = rows

        employees = EmployeeProfile.objects.filter(is_active=True).order_by('full_name')
        context = {
            'project': project,
            'batch': batch,
            'sheets': sheets_info,
            'selected_sheet': batch.selected_sheet,
            'detected_format': batch.detected_format,
            'calc_note': staged_data.get('calc_note', ''),
            'rows': filtered_rows,
            'all_rows_count': len(rows),
            'stats': stats,
            'employees': employees,
            'current_filter': filter_type,
            'active_step': 2,
        }

        if request.headers.get('HX-Request'):
            return render(request, 'projects/partials/gantt_import_preview.html', context)
        return render(request, 'projects/gantt_import.html', context)

    def post(self, request, pk, batch_id):
        project = get_scoped_project_or_404(request.user, pk=pk, codename='projects.edit', action='edit')
        if not check_gantt_import_permission(request.user, project):
            raise PermissionDenied("You do not have permission to modify this import batch.")

        batch = GanttImportStagingManager.get_staged_batch(str(batch_id), project, request.user)
        action = request.POST.get('action')

        try:
            if action == 'update_field':
                try:
                    row_idx = int(request.POST.get('row_idx'))
                except (TypeError, ValueError):
                    raise GanttImportError("Invalid row index.", code="invalid_row_idx")
                field = request.POST.get('field')
                value = request.POST.get('value')
                GanttImportStagingManager.update_staged_row(batch, row_idx, field, value)

            elif action == 'toggle_exclude':
                try:
                    row_idx = int(request.POST.get('row_idx'))
                except (TypeError, ValueError):
                    raise GanttImportError("Invalid row index.", code="invalid_row_idx")
                current_rows = batch.staged_data.get('rows', [])
                if 0 <= row_idx < len(current_rows):
                    new_val = not current_rows[row_idx].get('excluded', False)
                    GanttImportStagingManager.update_staged_row(batch, row_idx, 'excluded', new_val)

            elif action == 'exclude_all_invalid':
                for idx, r in enumerate(batch.staged_data.get('rows', [])):
                    if r.get('errors'):
                        GanttImportStagingManager.update_staged_row(batch, idx, 'excluded', True)

            elif action == 'set_default_responsible':
                resp_id = request.POST.get('responsible_id')
                if resp_id and str(resp_id).isdigit():
                    resp_id_int = int(resp_id)
                    for idx, r in enumerate(batch.staged_data.get('rows', [])):
                        if not r.get('responsible_id'):
                            GanttImportStagingManager.update_staged_row(batch, idx, 'responsible_id', resp_id_int)

        except GanttImportError as e:
            messages.error(request, e.message)

        return self.get(request, pk, batch_id)


class ProjectGanttImportConfirmView(RoleRequiredMixin, View):
    required_permission = 'projects.add'
    action_type = 'add'
    """
    Step 3: Atomic Confirmation and Idempotent ProjectTask Creation.
    Enforces transaction safety, row revalidation, non-colliding order, and audit tracking.
    """

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect(f"/login/?next={request.path}")
        return super().dispatch(request, *args, **kwargs)

    def post(self, request, pk, batch_id):
        with transaction.atomic():
            project = get_scoped_project_or_404(
                request.user,
                pk=pk,
                codename='projects.edit',
                action='edit',
                select_for_update=True
            )
            if not check_gantt_import_permission(request.user, project):
                raise PermissionDenied("You do not have permission to confirm this import.")

            batch = GanttImportStagingManager.get_staged_batch(str(batch_id), project, request.user)

            try:
                result = GanttImportExecutor.confirm_import(batch, project, request.user, request)
                messages.success(
                    request,
                    f"Successfully imported {result['imported_count']} Gantt tasks into {project.name}."
                )

                if request.headers.get('HX-Request'):
                    context = {
                        'project': project,
                        'result': result,
                        'batch': batch
                    }
                    return render(request, 'projects/partials/gantt_import_success.html', context)

                return redirect('projects:project_gantt', pk=project.pk)

            except GanttImportError as e:
                if request.headers.get('HX-Request'):
                    from django.utils.html import format_html
                    return HttpResponse(
                        format_html(
                            '<div class="p-4 text-xs font-medium text-red-700 bg-red-50 rounded-xl border border-red-200" role="alert">'
                            '<strong>Import Error:</strong> {}</div>',
                            e.message
                        ),
                        status=400
                    )
                messages.error(request, e.message)
                return redirect('projects:project_gantt_import_preview', pk=project.pk, batch_id=batch.uuid)



