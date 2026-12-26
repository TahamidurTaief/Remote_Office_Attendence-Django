import datetime
from django.core.paginator import Paginator
from django.db.models import Count, Q
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required
from django.utils import timezone
import calendar
from apps.audit.utils import get_trusted_client_ip
from apps.attendance.models import Attendance
from apps.employees.models import EmployeeProfile


from apps.accounts.engine import PermissionEngine


def check_staff_role(user):
    if not user or not user.is_authenticated:
        return False
    if not getattr(user, 'is_active', True):
        return False
    return True


@login_required
def home(request):
    if not check_staff_role(request.user):
        return redirect('accounts:login')

    from apps.attendance.views import get_employee

    employee = get_employee(request.user) or getattr(request.user, 'employee_profile', None)
    today = timezone.localdate()

    field_visits = Attendance.objects.filter(
        employee=employee,
        date=today,
        attendance_type='field_visit',
        is_expired=False
    ).order_by('-check_in_time')

    # Check if there is an active check-in
    from apps.attendance.schedule_utils import get_current_active_session_info
    session_info = get_current_active_session_info(employee)
    active_session_obj = session_info['active_session']
    unresolved_session = session_info['unresolved_session']
    pending_forgot_checkout_session = session_info['pending_forgot_checkout_session']
    rejected_forgot_checkout_reason = session_info['rejected_forgot_checkout_reason']
    active_session = bool(active_session_obj)

    total_leave_left = '0'
    pending_leave_count = 0
    pending_tasks = []
    pending_tasks_count = 0
    completed_tasks_count = 0
    total_tasks_count = 0
    progress_percent = 0
    my_expenses = []
    month_days_count = 0
    total_expenses = 0

    if employee:
        from decimal import Decimal
        from django.db.models import Sum
        from apps.leave.models import LeaveBalance, LeaveRequest, get_cached_leave_types
        from apps.employees.models import EmployeeLeaveRule

        paid_positive_total = Decimal('0.00')
        balances = {balance.leave_type_id: balance for balance in LeaveBalance.objects.filter(employee=employee, year=today.year).order_by('-pk')}
        for lt in get_cached_leave_types():
            if not lt.is_active or lt.deduction_percent >= Decimal('100.00'):
                continue
            balance = balances.get(lt.pk)
            if balance:
                rem = Decimal(str(balance.remaining_days))
            else:
                rule = EmployeeLeaveRule.objects.filter(
                    employee=employee, leave_type=lt
                ).first()
                rem = Decimal(str(rule.days_per_year if rule else lt.default_days_per_year))
            if rem > 0:
                paid_positive_total += rem

        # Format as whole or .5 days (e.g. 12, 4.5)
        rounded_half = round(float(paid_positive_total) * 2) / 2
        if rounded_half == int(rounded_half):
            total_leave_left = str(int(rounded_half))
        else:
            total_leave_left = f"{rounded_half:.1f}"

        pending_leave_count = LeaveRequest.objects.filter(employee=employee, status='pending').count()

        from apps.projects.models import ProjectTask
        emp_tasks = ProjectTask.objects.filter(responsible_person=employee)
        tasks = emp_tasks.aggregate(total=Count('pk'), completed=Count('pk', filter=Q(status='Completed')))
        total_tasks_count, completed_tasks_count = tasks['total'], tasks['completed']
        pending_tasks_qs = emp_tasks.exclude(status='Completed')
        pending_tasks_count = total_tasks_count - completed_tasks_count
        progress_percent = int((completed_tasks_count / total_tasks_count) * 100) if total_tasks_count else 0

        pending_tasks = list(
            pending_tasks_qs
            .filter(planned_finish__lte=today)
            .select_related('project')
            .order_by('planned_finish')[:3]
        )

        from apps.expense.models import Expense
        month_expenses_qs = Expense.objects.filter(
            employee=employee,
            requested_at__year=today.year,
            requested_at__month=today.month,
        )
        my_expenses = list(month_expenses_qs.order_by('-requested_at')[:5])
        exp_sum = month_expenses_qs.aggregate(total=Sum('amount'))['total'] or Decimal('0')
        total_expenses = int(exp_sum) if exp_sum == int(exp_sum) else float(exp_sum)

        month_days_count = Attendance.objects.filter(
            employee=employee,
            date__year=today.year,
            date__month=today.month,
            attendance_type='check_in',
            is_expired=False
        ).values('date').distinct().count()

    from apps.notifications.models import Notification
    unread_notifications = Notification.objects.filter(recipient=request.user, is_read=False).count()

    response = render(request, 'staff/home.html', {
        'employee': employee,
        'branch': getattr(employee, 'branch', None),
        'field_visits': field_visits,
        'is_checked_in': active_session,
        'active_session': active_session_obj,
        'unresolved_session': unresolved_session,
        'pending_forgot_checkout_session': pending_forgot_checkout_session,
        'rejected_forgot_checkout_reason': rejected_forgot_checkout_reason,
        'total_leave_left': total_leave_left,
        'pending_leave_count': pending_leave_count,
        'pending_tasks': pending_tasks,
        'pending_tasks_count': pending_tasks_count,
        'completed_tasks_count': completed_tasks_count,
        'total_tasks_count': total_tasks_count,
        'progress_percent': progress_percent,
        'my_expenses': my_expenses,
        'total_expenses': total_expenses,
        'month_days_count': month_days_count,
        'unread_notifications': unread_notifications,
        'today': today,
        'now': timezone.localtime(),
    })
    response['X-FT-Authenticated'] = '1' if request.user.is_authenticated else '0'
    return response



@login_required
def attendance_card(request):
    if not check_staff_role(request.user):
        return redirect('accounts:login')

    from apps.attendance.views import get_employee

    employee = get_employee(request.user) or getattr(request.user, 'employee_profile', None)
    today = timezone.localdate()

    # Active (unclosed) session
    from apps.attendance.schedule_utils import get_current_active_session_info
    from apps.attendance.views import get_attendance_policy
    policy = get_attendance_policy(employee)
    session_info = get_current_active_session_info(employee, policy=policy)
    active_session = session_info['active_session']
    unresolved_session = session_info['unresolved_session']
    pending_forgot_checkout_session = session_info['pending_forgot_checkout_session']
    rejected_forgot_checkout_reason = session_info['rejected_forgot_checkout_reason']

    # All completed sessions today (for history strip)
    all_sessions_today = Attendance.objects.filter(
        employee=employee,
        date=today,
        attendance_type='check_in',
        is_expired=False
    ).order_by('check_in_time')

    # Monthly stats
    now = timezone.now()
    start_date = now.replace(day=1).date()
    _, last_day = calendar.monthrange(now.year, now.month)
    end_date = now.replace(day=last_day).date()

    attendances_this_month = Attendance.objects.filter(
        employee=employee,
        date__gte=start_date,
        date__lte=end_date,
        attendance_type='check_in',
        is_expired=False
    )

    stats = {
        'present': attendances_this_month.filter(status__in=['on_time', 'late']).values('date').distinct().count(),
        'absent':  attendances_this_month.filter(status='absent').count(),
        'late':    attendances_this_month.filter(status='late').count(),
    }

    # Upcoming Holiday
    from apps.branches.models import Holiday
    next_holiday = Holiday.objects.filter(date__gte=today).order_by('date').first()

    # Pending Requests
    from apps.attendance.models import AttendanceCorrectionRequest, ForgotCheckoutRequest
    pending_correction_count = AttendanceCorrectionRequest.objects.filter(attendance__employee=employee, status='pending').count()
    pending_forgot_count = ForgotCheckoutRequest.objects.filter(attendance__employee=employee, status__in=['pending_manager', 'pending_hr']).count()

    # Shift Info
    from apps.attendance.schedule_utils import get_branch_schedule, get_effective_tracking_interval
    schedule = get_branch_schedule(employee)
    shift_info = f"{schedule.office_start_time.strftime('%I:%M %p')} - {schedule.office_end_time.strftime('%I:%M %p')}" if schedule else "Standard Shift"

    from apps.attendance.views import get_attendance_policy
    policy = get_attendance_policy(employee)

    context = {
        'employee':                 employee,
        'active_session':           active_session,
        'unresolved_session':       unresolved_session,
        'pending_forgot_checkout_session': pending_forgot_checkout_session,
        'rejected_forgot_checkout_reason': rejected_forgot_checkout_reason,
        'all_sessions_today':       all_sessions_today,
        'stats':                    stats,
        'now':                      timezone.localtime(),
        'tracking_interval':        get_effective_tracking_interval(employee),
        'next_holiday':             next_holiday,
        'pending_correction_count': pending_correction_count,
        'pending_forgot_count':     pending_forgot_count,
        'shift_info':               shift_info,
        'policy':                   policy,
    }
    return render(request, 'staff/partials/attendance_card.html', context)


@login_required
def check_in_page(request):
    if not check_staff_role(request.user):
        return redirect('accounts:login')

    from apps.attendance.views import get_employee

    employee = get_employee(request.user) or getattr(request.user, 'employee_profile', None)
    today = timezone.localdate()

    from apps.attendance.views import get_attendance_policy
    from apps.attendance.schedule_utils import get_branch_schedule, get_current_active_session_info
    policy = get_attendance_policy(employee)
    session_info = get_current_active_session_info(employee, policy=policy)
    active = session_info['active_session']
    unresolved_session = session_info['unresolved_session']
    pending_forgot_checkout_session = session_info['pending_forgot_checkout_session']
    rejected_forgot_checkout_reason = session_info['rejected_forgot_checkout_reason']

    today_attendance = Attendance.objects.filter(
        employee=employee,
        date=today,
        attendance_type='check_in',
        is_expired=False
    ).order_by('-check_in_time').first()

    # Recent attendances for the employee
    recent_attendances = Attendance.objects.filter(
        employee=employee,
        attendance_type='check_in',
        is_expired=False
    ).order_by('-date', '-check_in_time')[:5]

    from apps.notifications.models import Notification
    unread_notifications = Notification.objects.filter(recipient=request.user, is_read=False).count()

    from apps.branches.utils import resolve_employee_office, serialize_office_config
    office = resolve_employee_office(employee)
    branch = office.get('branch')
    schedule = get_branch_schedule(employee)
    if schedule:
        shift_info = f"{schedule.office_start_time.strftime('%I:%M %p')} – {schedule.office_end_time.strftime('%I:%M %p')}"
        grace_period = schedule.late_after_minutes
    else:
        shift_info = "09:00 AM – 06:00 PM"
        grace_period = 15

    response = render(request, 'staff/check_in.html', {
        'employee': employee,
        'policy': policy,
        'active_session': active,
        'unresolved_session': unresolved_session,
        'pending_forgot_checkout_session': pending_forgot_checkout_session,
        'rejected_forgot_checkout_reason': rejected_forgot_checkout_reason,
        'today_attendance': today_attendance,
        'recent_attendances': recent_attendances,
        'unread_notifications': unread_notifications,
        'shift_info': shift_info,
        'grace_period': grace_period,
        'today': today,
        'now': timezone.localtime(),
        'branch': branch,
        'office_config': serialize_office_config(office),
    })
    response['X-FT-Authenticated'] = '1' if request.user.is_authenticated else '0'
    return response


@login_required
def attendance_history(request):
    if not check_staff_role(request.user):
        return redirect('accounts:login')

    employee = getattr(request.user, 'employee_profile', None)

    month_str = request.GET.get('month')
    if month_str:
        try:
            target_date = datetime.datetime.strptime(month_str, '%Y-%m').date()
        except ValueError:
            target_date = timezone.localdate().replace(day=1)
    else:
        target_date = timezone.localdate().replace(day=1)

    start_date = target_date
    _, last_day = calendar.monthrange(target_date.year, target_date.month)
    end_date = target_date.replace(day=last_day)

    prev_month = (start_date - datetime.timedelta(days=1)).replace(day=1)
    next_month = (end_date + datetime.timedelta(days=1))

    attendances = Attendance.objects.filter(
        employee=employee,
        date__gte=start_date,
        date__lte=end_date,
        is_expired=False
    ).prefetch_related('forgot_checkout_requests', 'correction_requests').order_by('-date', '-check_in_time')

    stats = {
        'present': attendances.filter(attendance_type='check_in', status__in=['on_time', 'late']).values('date').distinct().count(),
        'absent':  attendances.filter(status='absent').count(),
        'late':    attendances.filter(attendance_type='check_in', status='late').count(),
        'field':   attendances.filter(type='field').count()
    }

    # Fetch Leave Requests
    from apps.leave.models import LeaveRequest
    leave_requests = LeaveRequest.objects.select_related('leave_type').filter(
        employee=employee,
        status__in=['pending', 'approved'],
        start_date__lte=end_date,
        end_date__gte=start_date
    )
    leave_by_date = {}
    for req in leave_requests:
        curr = req.start_date
        while curr <= req.end_date:
            leave_by_date[curr] = {
                'status': req.status,
                'leave_type_name': req.leave_type.name if req.leave_type else 'Leave'
            }
            curr += datetime.timedelta(days=1)

    # Attach leave info to real attendances and group by date
    from collections import defaultdict
    atts_by_date = defaultdict(list)
    for att in attendances:
        att.leave_info = leave_by_date.get(att.date)
        atts_by_date[att.date].append(att)

    # Build the combined list of day rows to display in the template
    combined_records = []
    today = timezone.localdate()
    curr = end_date
    while curr >= start_date:
        has_atts = curr in atts_by_date
        has_leave = curr in leave_by_date
        
        if has_atts or has_leave or curr <= today:
            if has_atts:
                for att in atts_by_date[curr]:
                    combined_records.append(att)
            else:
                placeholder = {
                    'date': curr,
                    'status': 'absent' if curr < today else 'no_attendance',
                    'check_in_time': None,
                    'check_out_time': None,
                    'total_hours': None,
                    'type': '--',
                    'is_placeholder': True,
                    'leave_info': leave_by_date.get(curr)
                }
                combined_records.append(placeholder)
        curr -= datetime.timedelta(days=1)

    from apps.attendance.models import AttendanceActivityLog
    activity_logs = AttendanceActivityLog.objects.filter(employee=employee)[:15]

    context = {
        'employee':         employee,
        'attendances':      combined_records,
        'leave_by_date':    leave_by_date,
        'stats':            stats,
        'current_month':    target_date.strftime('%B %Y'),
        'current_month_val': target_date.strftime('%Y-%m'),
        'prev_month_val':   prev_month.strftime('%Y-%m'),
        'next_month_val':   next_month.strftime('%Y-%m'),
        'activity_logs':    activity_logs,
    }

    if request.headers.get('HX-Request'):
        return render(request, 'staff/partials/attendance_list.html', context)

    return render(request, 'staff/attendance.html', context)


@login_required
def profile(request):
    if not check_staff_role(request.user):
        return redirect('accounts:login')

    employee = getattr(request.user, 'employee_profile', None)

    now = timezone.now()
    start_date = now.replace(day=1).date()
    _, last_day = calendar.monthrange(now.year, now.month)
    end_date = now.replace(day=last_day).date()

    attendances_this_month = Attendance.objects.filter(
        employee=employee,
        date__gte=start_date,
        date__lte=end_date,
        is_expired=False
    )

    stats = {
        'present': attendances_this_month.filter(attendance_type='check_in', status__in=['on_time', 'late']).values('date').distinct().count(),
        'absent':  attendances_this_month.filter(status='absent').count(),
        'late':    attendances_this_month.filter(attendance_type='check_in', status='late').count(),
        'field':   attendances_this_month.filter(type='field').count()
    }

    # Attendance history (last 30 days, paginated)
    today = timezone.localdate()
    thirty_days_ago = today - datetime.timedelta(days=30)
    attendance_history_qs = Attendance.objects.filter(
        employee=employee,
        date__gte=thirty_days_ago,
        date__lte=today,
        is_expired=False
    ).select_related('employee', 'employee__branch').order_by('-date', '-check_in_time')

    from django.core.paginator import Paginator
    paginator = Paginator(attendance_history_qs, 10)
    page_number = request.GET.get('page')
    attendance_page = paginator.get_page(page_number)

    # Leave balances (reuse existing leave logic)
    from apps.leave.models import get_cached_leave_types, LeaveBalance
    leave_types = get_cached_leave_types()
    leave_balances = []
    
    if employee:
        emp_balances = list(LeaveBalance.objects.filter(employee=employee, year=today.year).select_related('leave_type'))
        emp_rules = list(employee.leave_rules.all())
        
        for lt in leave_types:
            balance = next((b for b in emp_balances if b.leave_type_id == lt.id), None)
            if balance:
                leave_balances.append({
                    'type': lt,
                    'total': balance.total_days,
                    'used': balance.used_days,
                    'remaining': balance.remaining_days
                })
            else:
                rule = next((r for r in emp_rules if r.leave_type_id == lt.id), None)
                limit = rule.days_per_year if rule else lt.default_days_per_year
                leave_balances.append({
                    'type': lt,
                    'total': limit,
                    'used': 0,
                    'remaining': limit
                })

    # Assigned ProjectTasks
    from apps.projects.models import ProjectTask
    from django.contrib.contenttypes.models import ContentType
    from apps.notifications.models import ActivityLog
    assigned_tasks = []
    activities = []
    if employee:
        assigned_tasks = ProjectTask.objects.filter(
            responsible_person=employee
        ).select_related('project', 'project__branch').order_by('status', 'planned_finish')
        emp_task_ids = assigned_tasks.values_list('id', flat=True)
        ct_task = ContentType.objects.get_for_model(ProjectTask)
        activities = ActivityLog.objects.filter(
            target_content_type=ct_task,
            target_object_id__in=emp_task_ids
        ).select_related('actor', 'actor__employee_profile').order_by('-created_at')[:20]

    return render(request, 'staff/profile.html', {
        'employee': employee,
        'stats':    stats,
        'attendance_page': attendance_page,
        'leave_balances': leave_balances,
        'assigned_tasks': assigned_tasks,
        'activities': activities,
    })


@login_required
def field_visit_page(request):
    if not check_staff_role(request.user):
        return redirect('accounts:login')

    employee = getattr(request.user, 'employee_profile', None)
    today = timezone.localdate()
    now = timezone.localtime(timezone.now())
    branch = getattr(employee, 'branch', None) if employee else None

    recent_visits = []
    if employee:
        from apps.attendance.models import Attendance
        recent_visits = Attendance.objects.filter(
            employee=employee,
            attendance_type='field_visit'
        ).order_by('-date', '-check_in_time')[:5]

    return render(request, 'staff/field_visit.html', {
        'employee': employee,
        'branch': branch,
        'today': today,
        'now': now,
        'recent_visits': recent_visits,
        'unread_notifications': 0,
    })


@login_required
def staff_change_password(request):
    if not check_staff_role(request.user):
        return redirect('accounts:login')

    from django.contrib import messages
    from django.contrib.auth.password_validation import validate_password
    from django.core.exceptions import ValidationError
    from django.utils import timezone
    from django.contrib.sessions.models import Session
    from apps.accounts.models import UserSession
    from apps.audit.services import AuditService
    from apps.notifications.models import log_audit

    errors = {}
    if request.method == 'POST':
        current_password = request.POST.get('current_password', '')
        new_password = request.POST.get('new_password', '')
        confirm_password = request.POST.get('confirm_password', '')

        # Verify current password
        if not request.user.check_password(current_password):
            errors['current_password'] = 'Current password is incorrect.'

        # Validate new password
        if not new_password:
            errors['new_password'] = 'New password cannot be empty.'
        elif new_password != confirm_password:
            errors['confirm_password'] = 'Passwords do not match.'
        else:
            try:
                validate_password(new_password, user=request.user)
            except ValidationError as e:
                errors['new_password'] = ' '.join(e.messages)

        if not errors:
            user = request.user
            user.set_password(new_password)
            user.save()

            # Keep current session logged in
            from django.contrib.auth import update_session_auth_hash
            old_session_key = request.session.session_key
            update_session_auth_hash(request, user)
            current_session_key = request.session.session_key

            if old_session_key and current_session_key and old_session_key != current_session_key:
                UserSession.objects.filter(user=user, session_key=old_session_key).update(session_key=current_session_key)

            # Security audit log
            AuditService.log_event(
                actor=user,
                action="password_change",
                instance=user,
                module="staff",
                object_type="CustomUser",
                object_id=str(user.pk),
                object_label=user.email or user.phone,
                reason="Staff member updated account password",
                request=request
            )
            client_ip = get_trusted_client_ip(request) or None
            log_audit(user, 'password_change', target=user, summary="Staff member updated account password", ip=client_ip)

            # Revoke other device sessions
            now = timezone.now()
            other_sessions = UserSession.objects.filter(user=user, is_active=True).exclude(session_key=current_session_key)
            if old_session_key:
                other_sessions = other_sessions.exclude(session_key=old_session_key)

            for sess in other_sessions:
                sess.is_active = False
                sess.logout_time = now
                sess.save(update_fields=['is_active', 'logout_time'])
                if sess.session_key:
                    Session.objects.filter(session_key=sess.session_key).delete()

            messages.success(request, 'Password changed successfully. Other active sessions have been logged out.')
            return redirect('staff:profile')

        # Return with errors
        return render(request, 'staff/change_password.html', {'errors': errors})

    return render(request, 'staff/change_password.html')


def check_manager_role(user):
    from apps.accounts.permissions import user_can_access_my_projects
    return user_can_access_my_projects(user)


@login_required
def my_projects(request):
    if not check_manager_role(request.user):
        from django.core.exceptions import PermissionDenied
        raise PermissionDenied("Only managers or admins can access this page.")

    from apps.projects.models import Project, ProjectTask
    from apps.employees.models import EmployeeProfile

    if request.user.is_superuser:
        projects = Project.objects.all().order_by('name')
    else:
        employee = getattr(request.user, 'employee_profile', None)
        if not employee:
            projects = Project.objects.none()
        else:
            projects = Project.objects.filter(project_managers=employee).order_by('name')

    projects = Paginator(projects, 12).get_page(request.GET.get('page'))
    people = {}
    for project_id, person_id in ProjectTask.objects.filter(project__in=list(projects), responsible_person__isnull=False).order_by().values_list('project_id', 'responsible_person_id').distinct():
        people.setdefault(project_id, set()).add(person_id)
    names = list(EmployeeProfile.objects.filter(pk__in=set().union(*people.values())).order_by('full_name'))
    for project in projects:
        project.assigned_employees = [person for person in names if person.pk in people.get(project.pk, ())]

    return render(request, 'staff/projects/my_projects.html', {
        'projects': projects,
        'page_obj': projects,
    })


@login_required
def my_project_detail(request, project_id):
    if not check_manager_role(request.user):
        from django.core.exceptions import PermissionDenied
        raise PermissionDenied("Only managers or admins can access this page.")

    from apps.projects.models import Project, ProjectTask
    from django.contrib.contenttypes.models import ContentType
    from apps.notifications.models import ActivityLog
    project = get_object_or_404(Project, pk=project_id)

    if not request.user.is_superuser:
        employee = getattr(request.user, 'employee_profile', None)
        if not employee or not project.project_managers.filter(id=employee.id).exists():
            from django.core.exceptions import PermissionDenied
            raise PermissionDenied("You are not the manager of this project.")

    tasks = project.tasks.all().select_related('responsible_person').order_by('order')

    # Fetch assigned employees for the team roster card
    from django.db.models import Q
    from apps.employees.models import EmployeeProfile
    assigned_employees = EmployeeProfile.objects.filter(
        Q(is_active=True) & (
            Q(managed_projects=project) |
            Q(site_engineer_projects=project) |
            Q(member_projects=project)
        )
    ).distinct().order_by('full_name')

    for emp in assigned_employees:
        emp.project_tasks = project.tasks.filter(responsible_person=emp).order_by('order')

    task_ids = project.tasks.values_list('id', flat=True)
    ct_task = ContentType.objects.get_for_model(ProjectTask)
    activities = ActivityLog.objects.filter(
        target_content_type=ct_task,
        target_object_id__in=task_ids
    ).select_related('actor', 'actor__employee_profile').order_by('-created_at')[:20]

    from apps.projects.services.status import aggregate_task_counts
    counts = aggregate_task_counts(project.tasks.all())

    return render(request, 'staff/projects/my_project_detail.html', {
        'project': project,
        'tasks': tasks,
        'assigned_employees': assigned_employees,
        'activities': activities,
        **counts,
    })


@login_required
def my_project_add_task(request, project_id):
    if not check_manager_role(request.user):
        from django.core.exceptions import PermissionDenied
        raise PermissionDenied("Only managers or admins can access this page.")

    from apps.projects.models import Project, ProjectTask
    from apps.employees.models import EmployeeProfile
    project = get_object_or_404(Project, pk=project_id)

    if not request.user.is_superuser:
        employee = getattr(request.user, 'employee_profile', None)
        if not employee or not project.project_managers.filter(id=employee.id).exists():
            from django.core.exceptions import PermissionDenied
            raise PermissionDenied("You are not the manager of this project.")

    from django.db.models import Q
    eligible_employees = EmployeeProfile.objects.filter(
        Q(is_active=True) & (
            Q(managed_projects=project) |
            Q(site_engineer_projects=project) |
            Q(member_projects=project)
        )
    ).distinct().order_by('full_name')

    from django.contrib import messages

    if request.method == 'POST':
        activity = request.POST.get('activity', '').strip()
        responsible_person_id = request.POST.get('responsible_person', '')
        points_str = request.POST.get('points', '10')
        planned_start_str = request.POST.get('planned_start', '')
        planned_finish_str = request.POST.get('planned_finish', '')
        remarks = request.POST.get('remarks', '').strip()
        assignment_attachments = request.FILES.getlist('assignment_attachments')

        errors = {}
        if not activity:
            errors['activity'] = 'Activity description is required.'

        responsible_person = None
        if responsible_person_id:
            try:
                responsible_person = eligible_employees.get(pk=responsible_person_id)
            except EmployeeProfile.DoesNotExist:
                errors['responsible_person'] = 'Selected employee is not eligible or active.'

        try:
            points = int(points_str)
            if points < 0:
                errors['points'] = 'Points cannot be negative.'
        except ValueError:
            errors['points'] = 'Invalid number format for points.'

        planned_start = None
        planned_finish = None
        if planned_start_str:
            try:
                planned_start = datetime.datetime.strptime(planned_start_str, '%Y-%m-%d').date()
            except ValueError:
                errors['planned_start'] = 'Invalid date format.'

        if planned_finish_str:
            try:
                planned_finish = datetime.datetime.strptime(planned_finish_str, '%Y-%m-%d').date()
            except ValueError:
                errors['planned_finish'] = 'Invalid date format.'

        if planned_start and planned_finish and planned_finish < planned_start:
            errors['planned_finish'] = 'Planned finish date cannot be before planned start date.'

        for attachment in assignment_attachments:
            from django.core.exceptions import ValidationError
            from apps.projects.models import validate_task_attachment
            try:
                validate_task_attachment(attachment)
            except ValidationError as e:
                errors['assignment_attachment'] = f"File {attachment.name} validation failed: {e.message}"

        if not errors:
            from django.db.models import Max
            max_order = project.tasks.aggregate(Max('order'))['order__max'] or 0
            
            task = ProjectTask.objects.create(
                project=project,
                order=max_order + 1,
                activity=activity,
                responsible_person=responsible_person,
                planned_start=planned_start,
                planned_finish=planned_finish,
                points=points,
                remarks=remarks,
                status='Not Started',
            )
            if assignment_attachments:
                from apps.projects.models import TaskAttachment
                for index, attachment in enumerate(assignment_attachments):
                    if index == 0:
                        task.assignment_attachment = attachment
                        task.save(update_fields=['assignment_attachment'])
                    TaskAttachment.objects.create(
                        task=task,
                        file=attachment,
                        attachment_type='assignment'
                    )
            project.recalculate_progress()
            
            # Send notification email if assignee exists
            if task.responsible_person and task.responsible_person.user:
                from apps.notifications.dispatch import log_activity
                subject = f"New Task Assigned: {task.activity}"
                notif_msg = f"You have been assigned to task '{task.activity}' for project '{project.name}'."
                message_text = (
                    f"Hello {task.responsible_person.full_name},\n\n"
                    f"You have been assigned to the following task in project '{project.name}':\n"
                    f"Task: {task.activity}\n"
                    f"Planned: {task.planned_start or '—'} to {task.planned_finish or '—'}\n"
                    f"Status: {task.status}\n\n"
                )
                if task.assignment_attachment:
                    message_text += f"See attached reference file: {task.assignment_attachment.url}\n\n"
                message_text += "Regards,\nFieldTrack System"

                log_activity(
                    actor=request.user,
                    verb='task_assigned',
                    target=task,
                    metadata={
                        'title': subject,
                        'message': notif_msg,
                        'email_subject': subject,
                        'email_message': message_text,
                        'notif_type': 'task_assigned'
                    },
                    notify_users=[task.responsible_person.user],
                    email_also=True
                )
            
            messages.success(request, f"Task '{activity}' added successfully.")
            return redirect('staff:my_project_detail', project_id=project.id)
        
        return render(request, 'staff/projects/add_task_form.html', {
            'project': project,
            'employees': eligible_employees,
            'errors': errors,
            'data': request.POST,
        })

    return render(request, 'staff/projects/add_task_form.html', {
        'project': project,
        'employees': eligible_employees,
    })


@login_required
def my_project_edit_task(request, task_id):
    if not check_manager_role(request.user):
        from django.core.exceptions import PermissionDenied
        raise PermissionDenied("Only managers or admins can access this page.")

    from apps.projects.models import Project, ProjectTask
    from apps.employees.models import EmployeeProfile
    from django.contrib import messages

    task = get_object_or_404(ProjectTask, pk=task_id)
    project = task.project

    if not request.user.is_superuser:
        employee = getattr(request.user, 'employee_profile', None)
        if not employee or not project.project_managers.filter(id=employee.id).exists():
            from django.core.exceptions import PermissionDenied
            raise PermissionDenied("You are not the manager of this project.")

    from django.db.models import Q
    eligible_employees = EmployeeProfile.objects.filter(
        Q(is_active=True) & (
            Q(managed_projects=project) |
            Q(site_engineer_projects=project) |
            Q(member_projects=project)
        )
    ).distinct().order_by('full_name')

    if request.method == 'POST':
        activity = request.POST.get('activity', '').strip()
        responsible_person_id = request.POST.get('responsible_person', '')
        points_str = request.POST.get('points', '10')
        planned_start_str = request.POST.get('planned_start', '')
        planned_finish_str = request.POST.get('planned_finish', '')
        remarks = request.POST.get('remarks', '').strip()
        status = request.POST.get('status', 'Not Started')
        progress_percent_str = request.POST.get('progress_percent', '0')
        assignment_attachments = request.FILES.getlist('assignment_attachments')

        errors = {}
        if not activity:
            errors['activity'] = 'Activity description is required.'

        responsible_person = None
        if responsible_person_id:
            try:
                responsible_person = eligible_employees.get(pk=responsible_person_id)
            except EmployeeProfile.DoesNotExist:
                errors['responsible_person'] = 'Selected employee is not eligible or active.'

        try:
            points = int(points_str)
            if points < 0:
                errors['points'] = 'Points cannot be negative.'
        except ValueError:
            errors['points'] = 'Invalid number format for points.'

        planned_start = None
        planned_finish = None
        if planned_start_str:
            try:
                planned_start = datetime.datetime.strptime(planned_start_str, '%Y-%m-%d').date()
            except ValueError:
                errors['planned_start'] = 'Invalid date format.'

        if planned_finish_str:
            try:
                planned_finish = datetime.datetime.strptime(planned_finish_str, '%Y-%m-%d').date()
            except ValueError:
                errors['planned_finish'] = 'Invalid date format.'

        if planned_start and planned_finish and planned_finish < planned_start:
            errors['planned_finish'] = 'Planned finish date cannot be before planned start date.'

        try:
            progress_percent = int(progress_percent_str)
            if progress_percent < 0 or progress_percent > 100:
                errors['progress_percent'] = 'Progress must be between 0 and 100.'
        except ValueError:
            errors['progress_percent'] = 'Invalid number format for progress.'

        for attachment in assignment_attachments:
            from django.core.exceptions import ValidationError
            from apps.projects.models import validate_task_attachment
            try:
                validate_task_attachment(attachment)
            except ValidationError as e:
                errors['assignment_attachment'] = f"File {attachment.name} validation failed: {e.message}"

        if not errors:
            old_resp = task.responsible_person
            
            task.activity = activity
            task.responsible_person = responsible_person
            task.points = points
            task.planned_start = planned_start
            task.planned_finish = planned_finish
            task.remarks = remarks
            
            task.progress_percent = progress_percent
            from apps.projects.services.task_status import apply_task_status
            if progress_percent == 100:
                target_status = 'Completed'
            elif status == 'Completed':
                target_status = 'In Progress'
            else:
                target_status = status

            if assignment_attachments:
                from apps.projects.models import TaskAttachment
                for index, attachment in enumerate(assignment_attachments):
                    if index == 0 and not task.assignment_attachment:
                        task.assignment_attachment = attachment
                    TaskAttachment.objects.create(
                        task=task,
                        file=attachment,
                        attachment_type='assignment'
                    )

            apply_task_status(
                task,
                target_status,
                actor=request.user,
                progress_percent=progress_percent if progress_percent < 100 else None,
            )

            # Send notification email if assignee changed
            if task.responsible_person and task.responsible_person != old_resp and task.responsible_person.user:
                from apps.notifications.dispatch import log_activity
                subject = f"Task Assigned: {task.activity}"
                notif_msg = f"You have been assigned to task '{task.activity}' for project '{project.name}'."
                message_text = (
                    f"Hello {task.responsible_person.full_name},\n\n"
                    f"You have been assigned to the following task in project '{project.name}':\n"
                    f"Task: {task.activity}\n"
                    f"Planned: {task.planned_start or '—'} to {task.planned_finish or '—'}\n"
                    f"Status: {task.status}\n\n"
                )
                if task.assignment_attachment:
                    message_text += f"See attached reference file: {task.assignment_attachment.url}\n\n"
                message_text += "Regards,\nFieldTrack System"

                log_activity(
                    actor=request.user,
                    verb='task_assigned',
                    target=task,
                    metadata={
                        'title': subject,
                        'message': notif_msg,
                        'email_subject': subject,
                        'email_message': message_text,
                        'notif_type': 'task_assigned'
                    },
                    notify_users=[task.responsible_person.user],
                    email_also=True
                )

            messages.success(request, f"Task '{activity}' updated successfully.")
            return redirect(f"/staff/my-projects/{project.id}/#task-row-{task.id}")

        form_data = {
            'activity': activity,
            'responsible_person': responsible_person_id,
            'points': points,
            'planned_start': planned_start_str,
            'planned_finish': planned_finish_str,
            'remarks': remarks,
            'status': status,
            'progress_percent': progress_percent,
        }
        return render(request, 'staff/projects/edit_task_form.html', {
            'project': project,
            'task': task,
            'employees': eligible_employees,
            'errors': errors,
            'data': form_data,
        })

    # GET request: populate data dictionary with task values
    form_data = {
        'activity': task.activity,
        'responsible_person': task.responsible_person.id if task.responsible_person else '',
        'points': task.points,
        'planned_start': task.planned_start.strftime('%Y-%m-%d') if task.planned_start else '',
        'planned_finish': task.planned_finish.strftime('%Y-%m-%d') if task.planned_finish else '',
        'remarks': task.remarks,
        'status': task.status,
        'progress_percent': task.progress_percent,
    }
    return render(request, 'staff/projects/edit_task_form.html', {
        'project': project,
        'task': task,
        'employees': eligible_employees,
        'data': form_data,
    })


@login_required
def my_project_delete_task(request, task_id):
    if not check_manager_role(request.user):
        from django.core.exceptions import PermissionDenied
        raise PermissionDenied("Only managers or admins can access this page.")

    from apps.projects.models import Project, ProjectTask
    from django.contrib import messages

    task = get_object_or_404(ProjectTask, pk=task_id)
    project = task.project

    if not request.user.is_superuser:
        employee = getattr(request.user, 'employee_profile', None)
        if not employee or not project.project_managers.filter(id=employee.id).exists():
            from django.core.exceptions import PermissionDenied
            raise PermissionDenied("You are not the manager of this project.")

    task_activity = task.activity
    task.delete()
    project.recalculate_progress()
    messages.success(request, f"Task '{task_activity}' deleted successfully.")
    return redirect('staff:my_project_detail', project_id=project.id)


@login_required
def my_tasks(request):
    if not check_staff_role(request.user):
        return redirect('accounts:login')

    employee = getattr(request.user, 'employee_profile', None)
    from apps.projects.scoping import get_scoped_project_task_queryset
    from apps.accounts.models import DataScope

    scoped_base = get_scoped_project_task_queryset(request.user, action='view').select_related(
        'project', 'project__branch'
    ).prefetch_related('attachments').order_by('status', 'planned_finish')

    if employee:
        tasks = scoped_base.filter(responsible_person=employee)
    elif request.user.is_superuser or (
        PermissionEngine.evaluate(request.user, 'projects.view').allowed
        and PermissionEngine.get_effective_scope(request.user, 'projects.view') in (DataScope.GLOBAL, DataScope.COMPANY)
    ):
        tasks = scoped_base
    else:
        tasks = scoped_base.none()

    status_filter = request.GET.get('status', 'pending')

    if status_filter == 'pending':
        tasks = tasks.exclude(status='Completed')
    elif status_filter == 'completed':
        tasks = tasks.filter(status='Completed')

    page = Paginator(tasks, 20).get_page(request.GET.get('page'))
    return render(request, 'staff/my_tasks.html', {
        'employee': employee,
        'assigned_tasks': page,
        'page_obj': page,
        'status_filter': status_filter,
    })
