from django.shortcuts import render, redirect, get_object_or_404
from django.http import JsonResponse
from django.urls import reverse_lazy, reverse
from django.views.generic import CreateView, UpdateView, DeleteView, View
from django.utils import timezone
from django.db.models import Q
from collections import defaultdict
from functools import lru_cache
import calendar as pycal
from datetime import date, datetime, timedelta

from apps.accounts.mixins import RoleRequiredMixin
from .models import ScheduleEvent
from .forms import ScheduleEventForm

# Aggregation imports
from apps.projects.models import ProjectTask, DailyProgressLog
from apps.leave.models import LeaveRequest
from apps.branches.models import Holiday, Branch
from apps.notifications.models import Notification
from apps.notifications.dispatch import send_email_notification

_CALENDAR_FIELDS = ('id', 'title', 'source_type', 'category_label', 'time_str')
_CALENDAR_DETAILS = ('id', 'title', 'source_type', 'category_label', 'edit_url', 'time_str', 'description', 'assigned_employees', 'project_name')
_CALENDAR_SHOWN = 3  # events of one kind that a day shows; the rest and all details are asked for when the day is opened


def _compact_calendar_data(weeks_data):
    """Month data for the browser: the first events of each kind and how many there are, with styles referenced by index."""
    styles, days, grid = [], {}, []
    for week in weeks_data:
        for day in week:
            grid.append({
                'date_str': day['date_str'], 'date_formatted': day['date_formatted'], 'num': day['day_num'], 'month': day['date'].strftime('%b') if day['day_num'] == 1 else '',
                'short': f"{day['date']:%a, %b} {day['day_num']}", 'current': day['is_current_month'], 'today': day['is_today'],
                'holiday': 'gov' if day['has_gov_holiday'] else 'office' if day['has_office_holiday'] else '',
            })
            items, counts = [], defaultdict(int)
            for event in day['all_events']:
                counts[event['source_type']] += 1
                if counts[event['source_type']] <= _CALENDAR_SHOWN:
                    items.append(_calendar_item(event, _CALENDAR_FIELDS, styles))
            if items:
                days[day['date_str']] = {'items': items, 'counts': counts}
    return {'styles': styles, 'days': days, 'grid': grid}


def _calendar_item(event, fields, styles):
    style = [event['color_classes'], event['dot_color_class']]
    if style not in styles:
        styles.append(style)
    return {**{field: str(event[field]) for field in fields if event.get(field)}, 'style': styles.index(style)}


class CalendarMonthView(RoleRequiredMixin, View):
    required_permission = 'schedule.view'
    action_type = 'view'

    def get(self, request, *args, **kwargs):
        today = timezone.localdate()
        
        # Get query parameters
        year_str = request.GET.get('year')
        month_str = request.GET.get('month')
        
        try:
            year = int(year_str) if year_str else today.year
            month = int(month_str) if month_str else today.month
            
            # Bound month between 1 and 12
            if month < 1 or month > 12:
                month = today.month
                year = today.year
        except (ValueError, TypeError):
            year = today.year
            month = today.month

        # Generate month grid using python calendar
        cal = pycal.Calendar(firstweekday=6) # 6 = Sunday
        try:
            weeks = cal.monthdatescalendar(year, month)
        except pycal.IllegalMonthError:
            year = today.year
            month = today.month
            weeks = cal.monthdatescalendar(year, month)

        start_date = weeks[0][0]
        end_date = weeks[-1][-1]

        # Canonical identity resolution
        from apps.accounts.engine import PermissionEngine
        from apps.accounts.rbac_models import DataScope

        profile = None
        master_emp = None
        canonical_branch = None
        canonical_dept_name = None

        if request.user.is_authenticated:
            if hasattr(request.user, 'employee_profile') and request.user.employee_profile:
                profile = request.user.employee_profile
            master_emp = getattr(request.user, 'employee_master', None)
            if not profile and master_emp and hasattr(master_emp, 'legacy_profile') and master_emp.legacy_profile:
                profile = master_emp.legacy_profile
            if not profile:
                from apps.employees.hr_resolver import get_canonical_employee
                canonical_emp = get_canonical_employee(request.user)
                if canonical_emp:
                    if hasattr(canonical_emp, 'employee_profile'):
                        profile = canonical_emp.employee_profile
                    elif hasattr(canonical_emp, 'legacy_profile') and canonical_emp.legacy_profile:
                        profile = canonical_emp.legacy_profile
                    from apps.employees.models import EmployeeProfile
                    if isinstance(canonical_emp, EmployeeProfile):
                        profile = canonical_emp
            if not master_emp and profile and getattr(profile, 'master_employee', None):
                master_emp = profile.master_employee

            if profile and getattr(profile, 'canonical_branch', None):
                canonical_branch = profile.canonical_branch
            elif master_emp and getattr(master_emp, 'branch', None):
                canonical_branch = master_emp.branch
            elif profile and getattr(profile, 'branch', None):
                canonical_branch = profile.branch

            if profile and getattr(profile, 'canonical_department', None):
                canonical_dept_name = profile.canonical_department
            elif master_emp and getattr(master_emp, 'department', None):
                canonical_dept_name = master_emp.department.name

        user_branch = canonical_branch

        # Determine effective scope of schedule.view
        scope = None
        if request.user.is_authenticated:
            if request.user.is_superuser:
                scope = DataScope.GLOBAL
            else:
                eval_view = PermissionEngine.evaluate(request.user, 'schedule.view', action_type='view')
                if eval_view.allowed:
                    scope = eval_view.data_scope

        is_global = request.user.is_superuser or scope in (DataScope.GLOBAL, DataScope.COMPANY)

        # UI actions (manage/edit) never widen data scoping
        res_manage = PermissionEngine.evaluate(request.user, 'schedule.manage')
        is_admin_or_manager = request.user.is_superuser or res_manage.allowed
        is_admin = request.user.is_superuser or (
            PermissionEngine.evaluate(request.user, 'schedule.edit').allowed and
            PermissionEngine.get_effective_scope(request.user, 'schedule.edit') == DataScope.GLOBAL
        )

        def _get_team_context():
            from apps.employees.models import EmployeeProfile
            from apps.projects.models import Project
            if not request.user.is_authenticated:
                return EmployeeProfile.objects.none(), Project.objects.none()

            managed_projs = Project.objects.filter(
                Q(project_managers=profile) | Q(created_by=request.user)
            ) if profile else Project.objects.filter(created_by=request.user)

            team_q = (
                Q(master_employee__reporting_manager__user=request.user) |
                Q(site_engineer_projects__in=managed_projs) |
                Q(assigned_tasks__project__in=managed_projs)
            )
            if profile:
                team_q |= Q(pk=profile.pk)

            resolved_m = master_emp or (getattr(profile, 'master_employee', None) if profile else None)
            if resolved_m:
                team_q |= Q(master_employee__reporting_manager=resolved_m)
                try:
                    from apps.employees.hierarchy_services import OrgHierarchyService
                    sub_ids = list(OrgHierarchyService.get_all_subordinates(resolved_m).values_list('id', flat=True))
                    if sub_ids:
                        team_q |= Q(master_employee_id__in=sub_ids)
                except Exception:
                    pass

            team_emps = EmployeeProfile.objects.filter(team_q).distinct()
            q_proj = Q(created_by=request.user)
            if profile:
                q_proj |= (
                    Q(project_managers=profile) |
                    Q(site_engineers=profile) |
                    Q(project_members=profile)
                )
            team_projs = Project.objects.filter(q_proj).distinct()
            return team_emps, team_projs

        # 1. Holidays
        holidays_base = Holiday.objects.filter(date__range=(start_date, end_date))
        if is_global:
            holidays_qs = holidays_base
        elif scope == DataScope.BRANCH:
            if canonical_branch:
                holidays_qs = holidays_base.filter(Q(branch__isnull=True) | Q(branch=canonical_branch))
            else:
                holidays_qs = holidays_base.filter(branch__isnull=True)
        elif scope in (DataScope.DEPARTMENT, DataScope.TEAM, DataScope.OWN):
            if canonical_branch:
                holidays_qs = holidays_base.filter(Q(branch__isnull=True) | Q(branch=canonical_branch))
            else:
                holidays_qs = holidays_base.filter(branch__isnull=True)
        else:
            holidays_qs = Holiday.objects.none()

        # 2. Manual Schedule Events
        events_base = ScheduleEvent.objects.filter(date__range=(start_date, end_date))
        if is_global:
            events_qs = events_base
        elif scope == DataScope.BRANCH:
            if canonical_branch:
                branch_events_q = Q(project__branch=canonical_branch) | (
                    Q(project__isnull=True) & (
                        Q(assigned_to__branch=canonical_branch) |
                        Q(assigned_to__master_employee__branch=canonical_branch) |
                        Q(created_by__employee_profile__branch=canonical_branch) |
                        Q(created_by__employee_master__branch=canonical_branch)
                    )
                )
                events_qs = events_base.filter(branch_events_q).distinct()
            else:
                events_qs = ScheduleEvent.objects.none()
        elif scope == DataScope.DEPARTMENT:
            if canonical_dept_name:
                dept_events_q = (
                    Q(assigned_to__department=canonical_dept_name) |
                    Q(assigned_to__master_employee__department__name=canonical_dept_name) |
                    Q(created_by__employee_profile__department=canonical_dept_name) |
                    Q(created_by__employee_master__department__name=canonical_dept_name)
                )
                events_qs = events_base.filter(dept_events_q).distinct()
            else:
                events_qs = ScheduleEvent.objects.none()
        elif scope == DataScope.TEAM:
            team_emps, team_projs = _get_team_context()
            team_events_q = (
                Q(assigned_to__in=team_emps) |
                Q(project__in=team_projs) |
                Q(created_by=request.user)
            )
            events_qs = events_base.filter(team_events_q).distinct()
        elif scope == DataScope.OWN:
            own_events_q = Q(created_by=request.user)
            if profile:
                own_events_q |= Q(assigned_to=profile)
            events_qs = events_base.filter(own_events_q).distinct()
        else:
            events_qs = ScheduleEvent.objects.none()

        # 3. Project Tasks
        tasks_base = ProjectTask.objects.filter(
            Q(planned_start__range=(start_date, end_date)) |
            Q(planned_finish__range=(start_date, end_date))
        )
        if is_global:
            tasks_qs = tasks_base
        elif scope == DataScope.BRANCH:
            if canonical_branch:
                branch_tasks_q = Q(project__branch=canonical_branch) | (
                    Q(project__isnull=True) & (
                        Q(responsible_person__branch=canonical_branch) |
                        Q(responsible_person__master_employee__branch=canonical_branch)
                    )
                )
                tasks_qs = tasks_base.filter(branch_tasks_q).distinct()
            else:
                tasks_qs = ProjectTask.objects.none()
        elif scope == DataScope.DEPARTMENT:
            if canonical_dept_name:
                dept_tasks_q = (
                    Q(responsible_person__department=canonical_dept_name) |
                    Q(responsible_person__master_employee__department__name=canonical_dept_name)
                )
                tasks_qs = tasks_base.filter(dept_tasks_q).distinct()
            else:
                tasks_qs = ProjectTask.objects.none()
        elif scope == DataScope.TEAM:
            team_emps, team_projs = _get_team_context()
            team_tasks_q = (
                Q(responsible_person__in=team_emps) |
                Q(project__in=team_projs)
            )
            tasks_qs = tasks_base.filter(team_tasks_q).distinct()
        elif scope == DataScope.OWN:
            if profile:
                tasks_qs = tasks_base.filter(responsible_person=profile)
            else:
                tasks_qs = ProjectTask.objects.none()
        else:
            tasks_qs = ProjectTask.objects.none()

        # 4. Approved Leaves
        leaves_base = LeaveRequest.objects.filter(
            status='approved',
            start_date__lte=end_date,
            end_date__gte=start_date
        )
        if is_global:
            leaves_qs = leaves_base
        elif scope == DataScope.BRANCH:
            if canonical_branch:
                branch_leaves_q = (
                    Q(employee__branch=canonical_branch) |
                    Q(employee__master_employee__branch=canonical_branch)
                )
                leaves_qs = leaves_base.filter(branch_leaves_q).distinct()
            else:
                leaves_qs = LeaveRequest.objects.none()
        elif scope == DataScope.DEPARTMENT:
            if canonical_dept_name:
                dept_leaves_q = (
                    Q(employee__department=canonical_dept_name) |
                    Q(employee__master_employee__department__name=canonical_dept_name)
                )
                leaves_qs = leaves_base.filter(dept_leaves_q).distinct()
            else:
                leaves_qs = LeaveRequest.objects.none()
        elif scope == DataScope.TEAM:
            team_emps, _ = _get_team_context()
            leaves_qs = leaves_base.filter(employee__in=team_emps).distinct()
        elif scope == DataScope.OWN:
            if profile:
                leaves_qs = leaves_base.filter(employee=profile)
            else:
                leaves_qs = LeaveRequest.objects.none()
        else:
            leaves_qs = LeaveRequest.objects.none()

        # 5. Daily Progress Logs
        logs_base = DailyProgressLog.objects.filter(date__range=(start_date, end_date))
        if is_global:
            logs_qs = logs_base
        elif scope == DataScope.BRANCH:
            if canonical_branch:
                branch_logs_q = Q(project__branch=canonical_branch) | (
                    Q(project__isnull=True) & (
                        Q(logged_by__employee_profile__branch=canonical_branch) |
                        Q(logged_by__employee_master__branch=canonical_branch)
                    )
                )
                logs_qs = logs_base.filter(branch_logs_q).distinct()
            else:
                logs_qs = DailyProgressLog.objects.none()
        elif scope == DataScope.DEPARTMENT:
            if canonical_dept_name:
                dept_logs_q = (
                    Q(logged_by__employee_profile__department=canonical_dept_name) |
                    Q(logged_by__employee_master__department__name=canonical_dept_name)
                )
                logs_qs = logs_base.filter(dept_logs_q).distinct()
            else:
                logs_qs = DailyProgressLog.objects.none()
        elif scope == DataScope.TEAM:
            team_emps, team_projs = _get_team_context()
            team_logs_q = (
                Q(project__in=team_projs) |
                Q(logged_by=request.user) |
                Q(logged_by__employee_profile__in=team_emps)
            )
            logs_qs = logs_base.filter(team_logs_q).distinct()
        elif scope == DataScope.OWN:
            logs_qs = logs_base.filter(logged_by=request.user)
        else:
            logs_qs = DailyProgressLog.objects.none()

        # Guard against parameter-based widening
        filter_branch_id = request.GET.get('branch_id') or request.GET.get('branch')
        if filter_branch_id:
            try:
                b_id = int(filter_branch_id)
                if is_global:
                    holidays_qs = holidays_qs.filter(Q(branch__isnull=True) | Q(branch_id=b_id))
                    events_qs = events_qs.filter(
                        Q(project__branch_id=b_id) |
                        (Q(project__isnull=True) & (
                            Q(assigned_to__branch_id=b_id) |
                            Q(created_by__employee_profile__branch_id=b_id)
                        ))
                    )
                    tasks_qs = tasks_qs.filter(
                        Q(project__branch_id=b_id) |
                        (Q(project__isnull=True) & Q(responsible_person__branch_id=b_id))
                    )
                    leaves_qs = leaves_qs.filter(
                        Q(employee__branch_id=b_id) |
                        Q(employee__master_employee__branch_id=b_id)
                    )
                    logs_qs = logs_qs.filter(
                        Q(project__branch_id=b_id) |
                        (Q(project__isnull=True) & Q(logged_by__employee_profile__branch_id=b_id))
                    )
                elif scope == DataScope.BRANCH and canonical_branch and b_id != canonical_branch.id:
                    holidays_qs = holidays_qs.none()
                    events_qs = events_qs.none()
                    tasks_qs = tasks_qs.none()
                    leaves_qs = leaves_qs.none()
                    logs_qs = logs_qs.none()
            except (ValueError, TypeError):
                pass

        filter_emp_id = request.GET.get('employee_id') or request.GET.get('employee')
        if filter_emp_id:
            try:
                emp_id = int(filter_emp_id)
                events_qs = events_qs.filter(assigned_to__id=emp_id)
                tasks_qs = tasks_qs.filter(responsible_person__id=emp_id)
                leaves_qs = leaves_qs.filter(employee__id=emp_id)
            except (ValueError, TypeError):
                pass

        filter_proj_id = request.GET.get('project_id') or request.GET.get('project')
        if filter_proj_id:
            try:
                proj_id = int(filter_proj_id)
                events_qs = events_qs.filter(project_id=proj_id)
                tasks_qs = tasks_qs.filter(project_id=proj_id)
                logs_qs = logs_qs.filter(project_id=proj_id)
            except (ValueError, TypeError):
                pass

        holidays = holidays_qs.select_related('branch')
        events = events_qs.prefetch_related('assigned_to', 'assigned_to__user', 'project')
        tasks = tasks_qs.prefetch_related('project', 'responsible_person')  # few of each for many tasks
        leaves = leaves_qs.select_related('employee', 'employee__user', 'leave_type')
        logs = logs_qs.select_related('project')

        # Group all items by date
        events_by_date = defaultdict(list)
        edit_url = lru_cache(None)(lambda pk: reverse('schedule:edit', args=[pk]))
        project_url = lru_cache(None)(lambda pk: reverse('projects:project_detail', args=[pk]))

        # Add holidays
        for hol in holidays:
            is_gov = hol.branch is None
            source_type = 'gov_holiday' if is_gov else 'office_holiday'
            title = f"{'Govt: ' if is_gov else 'Office: '}{hol.name}"
            color_classes = (
                'bg-rose-50 dark:bg-rose-950/30 text-rose-700 dark:text-rose-300 border-rose-200/50 dark:border-rose-800/40 hover:bg-rose-100 dark:hover:bg-rose-900/40'
                if is_gov else
                'bg-amber-50 dark:bg-amber-950/30 text-amber-700 dark:text-amber-300 border-amber-200/50 dark:border-amber-800/40 hover:bg-amber-100 dark:hover:bg-amber-900/40'
            )
            dot_color_class = 'bg-rose-500' if is_gov else 'bg-amber-500'
            category_label = 'Government Holiday' if is_gov else f"Office Holiday ({hol.branch.name if hol.branch else 'All Branches'})"
            events_by_date[hol.date].append({
                'id': f"holiday_{hol.pk}",
                'title': title,
                'raw_title': hol.name,
                'description': f"{category_label} scheduled on {hol.date.strftime('%B %d, %Y')}.",
                'source_type': source_type,
                'category_label': category_label,
                'edit_url': '',
                'time_str': 'All Day',
                'date_str': hol.date.strftime('%Y-%m-%d'),
                'project_name': hol.branch.name if hol.branch else 'Public / Nationwide',
                'assigned_employees': 'All employees' if is_gov else f"Branch {hol.branch.name if hol.branch else ''}",
                'color_classes': color_classes,
                'dot_color_class': dot_color_class,
                'is_all_day': True,
                'time_obj': datetime.min.time(),
            })

        # Add manual events
        for event in events:
            time_str = event.start_time.strftime('%I:%M %p') if event.start_time else ""
            assigned_names = [emp.full_name for emp in event.assigned_to.all()]
            project_name = event.project.name if event.project else "None"
            events_by_date[event.date].append({
                'id': f"event_{event.pk}",
                'title': event.title,
                'raw_title': event.title,
                'description': event.description or "No description provided.",
                'source_type': 'manual_event',
                'category_label': f"Event: {event.event_type}",
                'edit_url': edit_url(event.pk),
                'time_str': time_str or "All Day",
                'date_str': event.date.strftime('%Y-%m-%d'),
                'assigned_employees': ", ".join(assigned_names) if assigned_names else "None",
                'project_name': project_name,
                'color_classes': event.color_classes,
                'dot_color_class': event.dot_color_class,
                'is_all_day': event.start_time is None,
                'time_obj': event.start_time or datetime.min.time(),
            })

        # Add project tasks
        for task in tasks:
            proj_name = task.project.name if task.project else "Unassigned / General Task"
            proj_detail_url = project_url(task.project_id) if task.project else ""
            resp_person = task.responsible_person.full_name if task.responsible_person else "Unassigned"
            start_date_str = task.planned_start.strftime('%d/%m/%Y') if task.planned_start else "—"
            finish_date_str = task.planned_finish.strftime('%d/%m/%Y') if task.planned_finish else "—"
            
            if task.planned_start and start_date <= task.planned_start <= end_date:
                title = f"Start: {proj_name} - {task.activity} ({task.status})"
                events_by_date[task.planned_start].append({
                    'id': f"task_start_{task.pk}",
                    'title': title,
                    'raw_title': task.activity,
                    'source_type': 'task_deadline',
                    'category_label': f"Task Start ({task.status})",
                    'edit_url': '',
                    'time_str': 'All Day',
                    'project_name': proj_name,
                    'project_url': proj_detail_url,
                    'responsible_person': resp_person,
                    'status': task.status,
                    'planned_dates': f"Planned: {start_date_str} to {finish_date_str}",
                    'color_classes': 'bg-indigo-50 dark:bg-indigo-950/30 text-indigo-700 dark:text-indigo-300 border-indigo-200/50 dark:border-indigo-800/40 hover:bg-indigo-100 dark:hover:bg-indigo-900/40',
                    'dot_color_class': 'bg-indigo-500',
                    'is_all_day': True,
                    'time_obj': datetime.min.time(),
                })
            if task.planned_finish and start_date <= task.planned_finish <= end_date:
                if task.planned_finish != task.planned_start:
                    title = f"Finish: {proj_name} - {task.activity} ({task.status})"
                    events_by_date[task.planned_finish].append({
                        'id': f"task_finish_{task.pk}",
                        'title': title,
                        'raw_title': task.activity,
                        'source_type': 'task_deadline',
                        'category_label': f"Task Finish ({task.status})",
                        'edit_url': '',
                        'time_str': 'All Day',
                        'project_name': proj_name,
                        'project_url': proj_detail_url,
                        'responsible_person': resp_person,
                        'status': task.status,
                        'planned_dates': f"Planned: {start_date_str} to {finish_date_str}",
                        'color_classes': 'bg-indigo-50 dark:bg-indigo-950/30 text-indigo-700 dark:text-indigo-300 border-indigo-200/50 dark:border-indigo-800/40 hover:bg-indigo-100 dark:hover:bg-indigo-900/40',
                        'dot_color_class': 'bg-indigo-500',
                        'is_all_day': True,
                        'time_obj': datetime.min.time(),
                    })

        # Add leaves (can span multiple days)
        for leave in leaves:
            curr_day = max(start_date, leave.start_date)
            limit_day = min(end_date, leave.end_date)
            while curr_day <= limit_day:
                title = f"Out: {leave.employee.full_name} ({leave.leave_type.name})"
                events_by_date[curr_day].append({
                    'id': f"leave_{leave.pk}_{curr_day.strftime('%Y%m%d')}",
                    'title': title,
                    'raw_title': f"{leave.employee.full_name} - {leave.leave_type.name}",
                    'source_type': 'leave',
                    'category_label': f"Leave ({leave.status.capitalize()})",
                    'edit_url': '',
                    'time_str': 'All Day',
                    'employee_name': leave.employee.full_name,
                    'leave_type': leave.leave_type.name,
                    'date_range': f"{leave.start_date.strftime('%d/%m/%Y')} to {leave.end_date.strftime('%d/%m/%Y')}",
                    'status': leave.status.capitalize(),
                    'color_classes': 'bg-purple-50 dark:bg-purple-950/30 text-purple-700 dark:text-purple-300 border-purple-200/50 dark:border-purple-800/40 hover:bg-purple-100 dark:hover:bg-purple-900/40',
                    'dot_color_class': 'bg-purple-500',
                    'is_all_day': True,
                    'time_obj': datetime.min.time(),
                })
                curr_day += timedelta(days=1)

        # Add daily progress logs
        for log in logs:
            title = f"Log: {log.project.name} ({log.supervisor_name})"
            events_by_date[log.date].append({
                'id': f"log_{log.pk}",
                'title': title,
                'raw_title': f"Log: {log.project.name}",
                'source_type': 'progress_log',
                'category_label': "Progress Log",
                'edit_url': '',
                'time_str': 'All Day',
                'project_name': log.project.name,
                'supervisor_name': log.supervisor_name,
                'planned_work': log.planned_work,
                'completed_work': log.completed_work,
                'manpower_count': log.manpower_count or 0,
                'color_classes': 'bg-teal-50 dark:bg-teal-950/30 text-teal-700 dark:text-teal-300 border-teal-200/50 dark:border-teal-800/40 hover:bg-teal-100 dark:hover:bg-teal-900/40',
                'dot_color_class': 'bg-teal-500',
                'is_all_day': True,
                'time_obj': datetime.min.time(),
            })

        # Sort each day's events: all-day / holidays first, then by time, then by title
        for day in events_by_date:
            events_by_date[day] = sorted(
                events_by_date[day],
                key=lambda x: (
                    0 if x['source_type'] in ('gov_holiday', 'office_holiday') else (1 if x['is_all_day'] else 2),
                    x['time_obj'],
                    x['title']
                )
            )

        # Build day-by-day weeks structures
        weeks_data = []
        for week in weeks:
            week_data = []
            for day in week:
                day_events = events_by_date[day]
                day_holidays = [e for e in day_events if e['source_type'] in ('gov_holiday', 'office_holiday')]
                has_holiday = len(day_holidays) > 0
                has_gov_holiday = any(e['source_type'] == 'gov_holiday' for e in day_holidays)
                has_office_holiday = any(e['source_type'] == 'office_holiday' for e in day_holidays)

                # Day cell styling for Google Calendar-style full day prominence:
                day_tint_class = ""
                day_badge_class = ""
                badge_label = ""
                if has_gov_holiday:
                    day_tint_class = "bg-rose-50/70 dark:bg-rose-950/25 border-rose-200/60 dark:border-rose-900/40"
                    day_badge_class = "bg-rose-600 text-white font-bold"
                    badge_label = "Govt Holiday"
                elif has_office_holiday:
                    day_tint_class = "bg-amber-50/70 dark:bg-amber-950/25 border-amber-200/60 dark:border-amber-900/40"
                    day_badge_class = "bg-amber-600 text-white font-bold"
                    badge_label = "Office Holiday"

                week_data.append({
                    'date': day,
                    'date_str': day.strftime('%Y-%m-%d'),
                    'date_formatted': day.strftime('%B %d, %Y'),
                    'day_num': day.day,
                    'is_current_month': day.month == month,
                    'is_today': day == today,
                    'all_events': day_events,
                    'holidays': day_holidays,
                    'has_holiday': has_holiday,
                    'has_gov_holiday': has_gov_holiday,
                    'has_office_holiday': has_office_holiday,
                    'day_tint_class': day_tint_class,
                    'day_badge_class': day_badge_class,
                    'badge_label': badge_label,
                    'events_count': len(day_events),
                })
            weeks_data.append(week_data)

        if request.GET.get('day'):  # one day was opened: everything about it
            styles = []
            events = next((day['all_events'] for week in weeks_data for day in week if day['date_str'] == request.GET['day']), [])
            items = [_calendar_item(event, _CALENDAR_DETAILS, styles) for event in events]
            return JsonResponse({'events': items, 'styles': styles})

        calendar_data = _compact_calendar_data(weeks_data)

        # Compute next/prev months
        if month == 1:
            prev_month = 12
            prev_year = year - 1
        else:
            prev_month = month - 1
            prev_year = year

        if month == 12:
            next_month = 1
            next_year = year + 1
        else:
            next_month = month + 1
            next_year = year

        month_name = pycal.month_name[month]

        from apps.accounts.rbac_models import DataScope
        is_admin = request.user.is_superuser or (PermissionEngine.evaluate(request.user, 'schedule.edit').allowed and PermissionEngine.get_effective_scope(request.user, 'schedule.edit') == DataScope.GLOBAL)

        context = {
            'weeks_data': weeks_data,
            'calendar_data': calendar_data,
            'current_year': year,
            'current_month': month,
            'month_name': month_name,
            'prev_year': prev_year,
            'prev_month': prev_month,
            'next_year': next_year,
            'next_month': next_month,
            'today': today,
            'is_admin': is_admin,
            'is_admin_or_manager': is_admin_or_manager,
            'user_branch': user_branch,
        }

        if request.headers.get('HX-Request') and (
            request.GET.get('partial') == 'true' or
            request.headers.get('HX-Target') == 'calendar-view-container' or
            not request.headers.get('HX-Boosted')
        ):
            return render(request, 'schedule/partials/calendar_content.html', context)

        return render(request, 'schedule/calendar_month.html', context)


class ShiftScheduleView(RoleRequiredMixin, View):
    required_permission = 'schedule.view'
    action_type = 'view'

    def get(self, request, *args, **kwargs):
        from apps.branches.models import OfficeSchedule, Branch
        from apps.attendance.models import AttendancePolicy
        from apps.accounts.engine import PermissionEngine

        is_admin_or_manager = (
            request.user.is_superuser or
            PermissionEngine.evaluate(request.user, 'schedule.manage').allowed or
            PermissionEngine.evaluate(request.user, 'schedule.edit').allowed
        )
        from apps.accounts.rbac_models import DataScope
        is_admin = request.user.is_superuser or (PermissionEngine.evaluate(request.user, 'schedule.edit').allowed and PermissionEngine.get_effective_scope(request.user, 'schedule.edit') == DataScope.GLOBAL)

        user_branch = None
        if request.user.is_authenticated:
            master_emp = getattr(request.user, 'employee_master', None)
            if master_emp:
                user_branch = getattr(master_emp, 'branch', None)
            if not user_branch:
                profile = getattr(request.user, 'employee_profile', None)
                if profile:
                    user_branch = getattr(profile, 'branch', None)

        branches_qs = Branch.objects.filter(is_active=True).order_by('name')

        # Branch resolution:
        selected_branch = None
        selected_branch_id = request.GET.get('branch_id')

        if is_admin:
            if selected_branch_id:
                try:
                    selected_branch = branches_qs.filter(id=int(selected_branch_id)).first()
                except (ValueError, TypeError):
                    selected_branch = None
            if not selected_branch:
                selected_branch = user_branch or branches_qs.first()
            selectable_branches = branches_qs
        else:
            # Manager, Staff & Employee: strict isolation to their own branch
            selected_branch = user_branch
            selectable_branches = [user_branch] if user_branch else []

        schedules_list = []
        if selected_branch:
            schedule = OfficeSchedule.objects.filter(branch=selected_branch).first()
            if not schedule:
                # Ensure default schedule exists
                schedule, _ = OfficeSchedule.objects.get_or_create(
                    branch=selected_branch,
                    defaults={
                        'working_days': ['saturday', 'sunday', 'monday', 'tuesday', 'wednesday', 'thursday']
                    }
                )
            policy = AttendancePolicy.objects.filter(branch=selected_branch).first()
            manage_url = reverse('admin_panel:schedule_settings') if is_admin else ""
            schedules_list.append({
                'branch': selected_branch,
                'schedule': schedule,
                'policy': policy,
                'manage_url': manage_url
            })

        manage_schedule_url = reverse('admin_panel:schedule_settings') if is_admin else ""

        context = {
            'branches': selectable_branches,
            'selected_branch': selected_branch,
            'schedules_list': schedules_list,
            'is_admin': is_admin,
            'is_admin_or_manager': is_admin_or_manager,
            'manage_schedule_url': manage_schedule_url,
            'user_branch': user_branch,
        }

        if request.headers.get('HX-Request') and (
            request.GET.get('partial') == 'true' or
            request.headers.get('HX-Target') == 'shift-schedule-view-container' or
            not request.headers.get('HX-Boosted')
        ):
            return render(request, 'schedule/partials/shift_schedule_content.html', context)

        return render(request, 'schedule/shift_schedule.html', context)



def _resolve_user_canonical_identity(user):
    """
    Resolves canonical employee, master record, branch, and department.
    Fails closed if identity cannot be resolved.
    """
    profile = None
    master_emp = None
    canonical_branch = None
    canonical_dept_name = None

    if user and user.is_authenticated:
        if hasattr(user, 'employee_profile') and user.employee_profile:
            profile = user.employee_profile
        master_emp = getattr(user, 'employee_master', None)
        if not profile and master_emp and hasattr(master_emp, 'legacy_profile') and master_emp.legacy_profile:
            profile = master_emp.legacy_profile
        if not profile:
            from apps.employees.hr_resolver import get_canonical_employee
            canonical_emp = get_canonical_employee(user)
            if canonical_emp:
                if hasattr(canonical_emp, 'employee_profile'):
                    profile = canonical_emp.employee_profile
                elif hasattr(canonical_emp, 'legacy_profile') and canonical_emp.legacy_profile:
                    profile = canonical_emp.legacy_profile
                from apps.employees.models import EmployeeProfile
                if isinstance(canonical_emp, EmployeeProfile):
                    profile = canonical_emp
        if not master_emp and profile and getattr(profile, 'master_employee', None):
            master_emp = profile.master_employee

        if profile and getattr(profile, 'canonical_branch', None):
            canonical_branch = profile.canonical_branch
        elif master_emp and getattr(master_emp, 'branch', None):
            canonical_branch = master_emp.branch
        elif profile and getattr(profile, 'branch', None):
            canonical_branch = profile.branch

        if profile and getattr(profile, 'canonical_department', None):
            canonical_dept_name = profile.canonical_department
        elif master_emp and getattr(master_emp, 'department', None):
            canonical_dept_name = master_emp.department.name

    return {
        'profile': profile,
        'master_emp': master_emp,
        'canonical_branch': canonical_branch,
        'canonical_dept_name': canonical_dept_name,
    }


def _get_effective_schedule_scope(user, permission_code):
    """
    Evaluates dynamic RBAC permission and returns effective DataScope.
    Never falls back to schedule.view or schedule.manage.
    """
    if not user or not user.is_authenticated:
        return None
    if user.is_superuser:
        from apps.accounts.rbac_models import DataScope
        return DataScope.GLOBAL

    from apps.accounts.engine import PermissionEngine
    action_type = 'view'
    if permission_code == 'schedule.add':
        action_type = 'add'
    elif permission_code == 'schedule.edit':
        action_type = 'edit'
    elif permission_code == 'schedule.delete':
        action_type = 'delete'
    elif permission_code == 'schedule.manage':
        action_type = 'manage'

    eval_res = PermissionEngine.evaluate(user, permission_code, action_type=action_type)
    if eval_res.allowed:
        return eval_res.data_scope
    return None


def _get_team_context_for_user(user, identity=None):
    from apps.employees.models import EmployeeProfile
    from apps.projects.models import Project
    if not user or not user.is_authenticated:
        return EmployeeProfile.objects.none(), Project.objects.none()

    if identity is None:
        identity = _resolve_user_canonical_identity(user)
    profile = identity['profile']
    master_emp = identity['master_emp']

    managed_projs = Project.objects.filter(
        Q(project_managers=profile) | Q(created_by=user)
    ) if profile else Project.objects.filter(created_by=user)

    team_q = (
        Q(master_employee__reporting_manager__user=user) |
        Q(site_engineer_projects__in=managed_projs) |
        Q(assigned_tasks__project__in=managed_projs)
    )
    if profile:
        team_q |= Q(pk=profile.pk)

    resolved_m = master_emp or (getattr(profile, 'master_employee', None) if profile else None)
    if resolved_m:
        team_q |= Q(master_employee__reporting_manager=resolved_m)
        try:
            from apps.employees.hierarchy_services import OrgHierarchyService
            sub_ids = list(OrgHierarchyService.get_all_subordinates(resolved_m).values_list('id', flat=True))
            if sub_ids:
                team_q |= Q(master_employee_id__in=sub_ids)
        except Exception:
            pass

    team_emps = EmployeeProfile.objects.filter(team_q).distinct()
    q_proj = Q(created_by=user)
    if profile:
        q_proj |= (
            Q(project_managers=profile) |
            Q(site_engineers=profile) |
            Q(project_members=profile)
        )
    team_projs = Project.objects.filter(q_proj).distinct()
    return team_emps, team_projs


def get_scoped_employee_queryset_for_schedule(user, scope, identity=None):
    from apps.accounts.rbac_models import DataScope
    from apps.employees.models import EmployeeProfile

    if not user or not user.is_authenticated or scope is None:
        return EmployeeProfile.objects.none()

    base = EmployeeProfile.objects.filter(is_active=True)

    if user.is_superuser or scope in (DataScope.GLOBAL, DataScope.COMPANY):
        return base

    if identity is None:
        identity = _resolve_user_canonical_identity(user)
    profile = identity['profile']
    canonical_branch = identity['canonical_branch']
    canonical_dept_name = identity['canonical_dept_name']

    if scope == DataScope.BRANCH:
        if not canonical_branch:
            return EmployeeProfile.objects.none()
        return base.filter(
            Q(branch=canonical_branch) | Q(master_employee__branch=canonical_branch)
        ).distinct()

    if scope == DataScope.DEPARTMENT:
        if not canonical_dept_name:
            return EmployeeProfile.objects.none()
        return base.filter(
            Q(department=canonical_dept_name) | Q(master_employee__department__name=canonical_dept_name)
        ).distinct()

    if scope == DataScope.TEAM:
        team_emps, _ = _get_team_context_for_user(user, identity)
        return team_emps.filter(is_active=True)

    if scope == DataScope.OWN:
        if profile and profile.is_active:
            return base.filter(pk=profile.pk)
        return EmployeeProfile.objects.none()

    return EmployeeProfile.objects.none()


def get_scoped_project_queryset_for_schedule(user, scope, identity=None):
    from apps.accounts.rbac_models import DataScope
    from apps.projects.models import Project

    if not user or not user.is_authenticated or scope is None:
        return Project.objects.none()

    base = Project.objects.exclude(status='Completed')

    if user.is_superuser or scope in (DataScope.GLOBAL, DataScope.COMPANY):
        return base

    if identity is None:
        identity = _resolve_user_canonical_identity(user)
    profile = identity['profile']
    canonical_branch = identity['canonical_branch']
    canonical_dept_name = identity['canonical_dept_name']

    if scope == DataScope.BRANCH:
        if not canonical_branch:
            return Project.objects.none()
        return base.filter(branch=canonical_branch)

    if scope == DataScope.DEPARTMENT:
        if not canonical_dept_name:
            return Project.objects.none()
        from apps.employees.models import EmployeeProfile
        dept_emps = EmployeeProfile.objects.filter(
            Q(department=canonical_dept_name) | Q(master_employee__department__name=canonical_dept_name)
        )
        return base.filter(
            Q(project_managers__in=dept_emps) |
            Q(site_engineers__in=dept_emps) |
            Q(project_members__in=dept_emps) |
            Q(created_by__employee_profile__in=dept_emps) |
            Q(created_by__employee_master__department__name=canonical_dept_name)
        ).distinct()

    if scope == DataScope.TEAM:
        _, team_projs = _get_team_context_for_user(user, identity)
        return base.filter(pk__in=team_projs.values_list('pk', flat=True))

    if scope == DataScope.OWN:
        q_proj = Q(created_by=user)
        if profile:
            q_proj |= (
                Q(project_managers=profile) |
                Q(site_engineers=profile) |
                Q(project_members=profile)
            )
        return base.filter(q_proj).distinct()

    return Project.objects.none()


def get_scoped_event_queryset_for_schedule(user, permission_code):
    from apps.accounts.rbac_models import DataScope
    from apps.employees.models import EmployeeProfile
    from apps.projects.models import Project
    from .models import ScheduleEvent
    from django.db.models import Exists, OuterRef, Q

    if not user or not user.is_authenticated:
        return ScheduleEvent.objects.none()

    if user.is_superuser:
        return ScheduleEvent.objects.all()

    scope = _get_effective_schedule_scope(user, permission_code)
    if scope is None:
        return ScheduleEvent.objects.none()

    if scope in (DataScope.GLOBAL, DataScope.COMPANY):
        return ScheduleEvent.objects.all()

    identity = _resolve_user_canonical_identity(user)
    profile = identity['profile']
    canonical_branch = identity['canonical_branch']
    canonical_dept_name = identity['canonical_dept_name']

    events_base = ScheduleEvent.objects.all()
    has_assignees = Exists(ScheduleEvent.assigned_to.through.objects.filter(scheduleevent_id=OuterRef('pk')))

    if scope == DataScope.BRANCH:
        if not canonical_branch:
            return ScheduleEvent.objects.none()

        # 1. Project containment: if project exists, it must belong to user's branch
        events_base = events_base.filter(Q(project__isnull=True) | Q(project__branch=canonical_branch))

        # 2. Assignee full-containment: every assigned employee must belong to user's branch
        out_of_branch_emps = EmployeeProfile.objects.exclude(
            Q(branch=canonical_branch) | Q(master_employee__branch=canonical_branch)
        )
        events_base = events_base.exclude(assigned_to__in=out_of_branch_emps)

        # 3. Creator fallback: for event without project or assignees, creator must be in user's branch
        creator_in_branch = (
            Q(created_by__employee_profile__branch=canonical_branch) |
            Q(created_by__employee_master__branch=canonical_branch)
        )
        events_base = events_base.exclude(Q(project__isnull=True) & ~has_assignees & ~creator_in_branch)

        return events_base.distinct()

    if scope == DataScope.DEPARTMENT:
        if not canonical_dept_name:
            return ScheduleEvent.objects.none()

        # 1. Project containment: if project exists, it must belong to department
        dept_projs = get_scoped_project_queryset_for_schedule(user, DataScope.DEPARTMENT, identity)
        events_base = events_base.filter(Q(project__isnull=True) | Q(project__in=dept_projs))

        # 2. Assignee full-containment: every assigned employee must belong to user's department
        out_of_dept_emps = EmployeeProfile.objects.exclude(
            Q(department=canonical_dept_name) | Q(master_employee__department__name=canonical_dept_name)
        )
        events_base = events_base.exclude(assigned_to__in=out_of_dept_emps)

        # 3. Creator fallback: for event without project or assignees, creator must be in user's department
        creator_in_dept = (
            Q(created_by__employee_profile__department=canonical_dept_name) |
            Q(created_by__employee_master__department__name=canonical_dept_name)
        )
        events_base = events_base.exclude(Q(project__isnull=True) & ~has_assignees & ~creator_in_dept)

        return events_base.distinct()

    if scope == DataScope.TEAM:
        team_emps, team_projs = _get_team_context_for_user(user, identity)
        if not team_emps.exists() and not team_projs.exists() and not profile:
            return ScheduleEvent.objects.none()

        # 1. Project containment: if project exists, it must be in user's team projects
        events_base = events_base.filter(Q(project__isnull=True) | Q(project__in=team_projs))

        # 2. Assignee full-containment: every assigned employee must be in user's team
        out_of_team_emps = EmployeeProfile.objects.exclude(pk__in=team_emps.values('pk'))
        events_base = events_base.exclude(assigned_to__in=out_of_team_emps)

        # 3. Creator fallback: for event without project or assignees, creator must be in user's team
        creator_in_team = Q(created_by=user) | Q(created_by__employee_profile__in=team_emps)
        events_base = events_base.exclude(Q(project__isnull=True) & ~has_assignees & ~creator_in_team)

        return events_base.distinct()

    if scope == DataScope.OWN:
        if not profile:
            return ScheduleEvent.objects.none()

        # 1. Project containment: if project exists, user must be manager/member/creator
        own_projs_q = (
            Q(created_by=user) |
            Q(project_managers=profile) |
            Q(site_engineers=profile) |
            Q(project_members=profile)
        )
        events_base = events_base.filter(Q(project__isnull=True) | Q(project__in=Project.objects.filter(own_projs_q)))

        # 2. Assignee full-containment: every assigned employee must be the user's profile
        out_of_own_emps = EmployeeProfile.objects.exclude(pk=profile.pk)
        events_base = events_base.exclude(assigned_to__in=out_of_own_emps)

        # 3. Creator fallback: for event without project or assignees, creator must be the user
        creator_is_user = Q(created_by=user)
        events_base = events_base.exclude(Q(project__isnull=True) & ~has_assignees & ~creator_is_user)

        return events_base.distinct()

    return ScheduleEvent.objects.none()


def _notify_assigned_employees(event, employee_iterable):
    from django.db import transaction

    notifications = []
    email_payloads = []
    seen_user_ids = set()
    seen_emails = set()

    event_title = str(event.title)
    event_date_str = event.date.strftime('%d/%m/%Y')
    event_desc = str(event.description or 'No description')

    for employee in employee_iterable:
        user = getattr(employee, 'user', None)
        if not user:
            continue

        if user.pk not in seen_user_ids:
            seen_user_ids.add(user.pk)
            notifications.append(
                Notification(
                    recipient=user,
                    employee=employee,
                    title=f"New Event: {event_title}"[:200],
                    message=f"You have been assigned to event '{event_title}' scheduled on {event_date_str}.",
                    notif_type='schedule_event'
                )
            )

        recipient_email = (user.email or '').strip()
        if recipient_email and recipient_email not in seen_emails:
            seen_emails.add(recipient_email)
            emp_name = str(getattr(employee, 'full_name', '') or 'Employee')
            subject = f"Assigned to Event: {event_title}"
            body = (
                f"Hello {emp_name},\n\n"
                f"You have been assigned to the following event:\n"
                f"Title: {event_title}\n"
                f"Date: {event_date_str}\n"
                f"Description: {event_desc}\n\n"
                f"Regards,\nFieldTrack System"
            )
            email_payloads.append((recipient_email, subject, body))

    if notifications:
        Notification.objects.bulk_create(notifications)

    if email_payloads:
        payloads_tuple = tuple(email_payloads)

        def _dispatch_assignment_emails(payloads=payloads_tuple):
            for email_addr, subj, msg in payloads:
                send_email_notification(email_addr, subj, msg)

        transaction.on_commit(_dispatch_assignment_emails)


class ScheduleEventCreateView(RoleRequiredMixin, CreateView):
    required_permission = 'schedule.add'
    action_type = 'add'
    model = ScheduleEvent
    form_class = ScheduleEventForm
    template_name = 'schedule/event_form.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()

        if not request.user.is_superuser:
            scope = _get_effective_schedule_scope(request.user, 'schedule.add')
            if scope is None:
                return self.handle_no_permission()
            from apps.accounts.rbac_models import DataScope
            identity = _resolve_user_canonical_identity(request.user)
            if scope == DataScope.BRANCH and not identity['canonical_branch']:
                return self.handle_no_permission()
            if scope == DataScope.DEPARTMENT and not identity['canonical_dept_name']:
                return self.handle_no_permission()
            if scope == DataScope.OWN and not identity['profile']:
                return self.handle_no_permission()

        return super().dispatch(request, *args, **kwargs)

    def get_initial(self):
        initial = super().get_initial()
        date_str = self.request.GET.get('date')
        if date_str:
            try:
                initial['date'] = datetime.strptime(date_str, '%Y-%m-%d').date()
            except ValueError:
                pass
        return initial

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['user'] = self.request.user
        kwargs['scope_permission'] = 'schedule.add'
        return kwargs

    def form_valid(self, form):
        from django.db import transaction
        with transaction.atomic():
            form.instance.created_by = self.request.user
            response = super().form_valid(form)

            # Notify assigned employees
            employees = self.object.assigned_to.select_related('user').all()
            _notify_assigned_employees(self.object, employees)

            return response

    def get_success_url(self):
        return f"{reverse('schedule:month_view')}?year={self.object.date.year}&month={self.object.date.month}"


class ScheduleEventUpdateView(RoleRequiredMixin, UpdateView):
    required_permission = 'schedule.edit'
    action_type = 'edit'
    model = ScheduleEvent
    form_class = ScheduleEventForm
    template_name = 'schedule/event_form.html'

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()

        if not request.user.is_superuser:
            scope = _get_effective_schedule_scope(request.user, 'schedule.edit')
            if scope is None:
                return self.handle_no_permission()
            from apps.accounts.rbac_models import DataScope
            identity = _resolve_user_canonical_identity(request.user)
            if scope == DataScope.BRANCH and not identity['canonical_branch']:
                return self.handle_no_permission()
            if scope == DataScope.DEPARTMENT and not identity['canonical_dept_name']:
                return self.handle_no_permission()
            if scope == DataScope.OWN and not identity['profile']:
                return self.handle_no_permission()

        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        return get_scoped_event_queryset_for_schedule(
            self.request.user,
            permission_code='schedule.edit'
        )

    def get_form_kwargs(self):
        kwargs = super().get_form_kwargs()
        kwargs['user'] = self.request.user
        kwargs['scope_permission'] = 'schedule.edit'
        return kwargs

    def post(self, request, *args, **kwargs):
        raw_version = request.POST.get('version')
        try:
            if raw_version is None or raw_version == '':
                raise ValueError("Missing version")
            int(raw_version)
        except (ValueError, TypeError):
            self.object = self.get_object()
            form = self.get_form()
            form.add_error(None, "A valid event version is required.")
            return self.form_invalid(form)
        return super().post(request, *args, **kwargs)

    def form_valid(self, form):
        from django.db import transaction
        from django.core.exceptions import ValidationError
        from django.http import Http404

        raw_version = self.request.POST.get('version')
        try:
            if raw_version is None or raw_version == '':
                raise ValueError("Missing version")
            submitted_version = int(raw_version)
        except (ValueError, TypeError):
            form.add_error(None, "A valid event version is required.")
            return self.form_invalid(form)

        try:
            with transaction.atomic():
                locked_event = (
                    self.get_queryset()
                    .select_for_update()
                    .filter(pk=self.kwargs['pk'])
                    .first()
                )
                if not locked_event:
                    raise Http404("Event not found or unauthorized.")

                if submitted_version != locked_event.version:
                    form.add_error(
                        None,
                        "The event was modified by another user concurrently. Please reload and try again."
                    )
                    return self.form_invalid(form)

                original_date = locked_event.date
                original_start_time = locked_event.start_time
                original_assignee_ids = set(
                    locked_event.assigned_to.values_list('id', flat=True)
                )

                from django.forms.models import construct_instance
                construct_instance(form, locked_event, form._meta.fields, form._meta.exclude)
                form.instance = locked_event
                response = super().form_valid(form)

                if (self.object.date != original_date) or (self.object.start_time != original_start_time):
                    self.get_queryset().filter(pk=self.object.pk).update(reminder_sent_at=None)
                    self.object.reminder_sent_at = None

                new_assignees_qs = self.object.assigned_to.all()
                if original_assignee_ids:
                    new_assignees_qs = new_assignees_qs.exclude(id__in=original_assignee_ids)
                new_assignees = list(new_assignees_qs.select_related('user'))

                if new_assignees:
                    _notify_assigned_employees(self.object, new_assignees)

                return response
        except ValidationError as e:
            form.add_error(None, e)
            return self.form_invalid(form)

    def get_success_url(self):
        if getattr(self, 'object', None) and getattr(self.object, 'date', None):
            return f"{reverse('schedule:month_view')}?year={self.object.date.year}&month={self.object.date.month}"
        return reverse('schedule:month_view')


class ScheduleEventDeleteView(RoleRequiredMixin, DeleteView):
    required_permission = 'schedule.delete'
    action_type = 'delete'
    model = ScheduleEvent

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return self.handle_no_permission()

        if not request.user.is_superuser:
            scope = _get_effective_schedule_scope(request.user, 'schedule.delete')
            if scope is None:
                return self.handle_no_permission()
            from apps.accounts.rbac_models import DataScope
            identity = _resolve_user_canonical_identity(request.user)
            if scope == DataScope.BRANCH and not identity['canonical_branch']:
                return self.handle_no_permission()
            if scope == DataScope.DEPARTMENT and not identity['canonical_dept_name']:
                return self.handle_no_permission()
            if scope == DataScope.OWN and not identity['profile']:
                return self.handle_no_permission()

        return super().dispatch(request, *args, **kwargs)

    def get_queryset(self):
        return get_scoped_event_queryset_for_schedule(
            self.request.user,
            permission_code='schedule.delete'
        )

    def post(self, request, *args, **kwargs):
        return self.delete(request, *args, **kwargs)

    def delete(self, request, *args, **kwargs):
        from django.db import transaction
        from django.contrib import messages
        from django.http import Http404

        raw_version = request.POST.get('version')
        try:
            if raw_version is None or raw_version == '':
                raise ValueError("Missing version")
            submitted_version = int(raw_version)
        except (ValueError, TypeError):
            messages.error(request, "A valid event version is required to delete.")
            return redirect(self.get_success_url())

        with transaction.atomic():
            locked_event = (
                self.get_queryset()
                .select_for_update()
                .filter(pk=self.kwargs['pk'])
                .first()
            )
            if not locked_event:
                raise Http404("Event not found or unauthorized.")

            if submitted_version != locked_event.version:
                messages.error(
                    request,
                    "The event was modified by another user concurrently. Delete cancelled."
                )
                self.object = locked_event
                return redirect(self.get_success_url())

            self.object = locked_event
            success_url = self.get_success_url()
            locked_event.delete()
            return redirect(success_url)

    def get_success_url(self):
        if getattr(self, 'object', None) and getattr(self.object, 'date', None):
            return f"{reverse('schedule:month_view')}?year={self.object.date.year}&month={self.object.date.month}"
        return reverse('schedule:month_view')
