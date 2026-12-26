import csv
import json
import calendar as cal_mod
from datetime import datetime, date as _date, timedelta
from collections import defaultdict
from fieldtrack.hx import hx
from fieldtrack.redirects import came_from
from fieldtrack.spreadsheets import csv_writer, save_workbook
from django.urls import reverse
from django.shortcuts import render, redirect, get_object_or_404
from django.http import HttpResponse, HttpResponseForbidden, JsonResponse
from django.views.decorators.http import require_POST
from django.utils import timezone
from django.db import models
from django.db.models import Count, Q, Prefetch
from django.core.paginator import Paginator
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from dateutil.relativedelta import relativedelta
from reportlab.lib.pagesizes import A4
from reportlab.lib import colors
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import inch
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
from apps.audit.utils import get_trusted_client_ip
from apps.accounts.mixins import AdminRequiredMixin, ManageRecordsMixin, RoleRequiredMixin
from apps.accounts.permissions import has_perm_cached
from apps.accounts.rbac_models import DataScope
from django.views.generic import TemplateView, ListView, View, FormView, DetailView, CreateView
from apps.attendance.models import Attendance
from apps.attendance.schedule_utils import (
    _get_canonical_branch_id,
    calculate_attendance_status,
    calculate_early_checkout,
    calculate_overtime,
    filter_employees_by_canonical_branch,
)
from apps.employees.models import EmployeeProfile, EmployeeLocationSync
from apps.branches.models import Branch, OfficeSchedule
from apps.leave.models import LeaveType, LeaveBalance, LeaveRequest, get_cached_leave_types
from .forms import ManualAttendanceForm
from apps.attendance.scoping import (
    get_historical_scoped_employee_queryset, get_scoped_employee_or_404,
    get_scoped_employee_queryset, is_company_wide, permission_scope,
)

def admin_required(view_func):
    from functools import wraps
    from django.http import HttpResponseForbidden
    from django.contrib.auth.decorators import login_required
    from django.core.exceptions import PermissionDenied

    @wraps(view_func)
    @login_required
    def _wrapped(request, *args, **kwargs):
        from apps.accounts.engine import PermissionEngine
        if not (request.user.is_superuser or PermissionEngine.evaluate(request.user, 'accounts.view').allowed or PermissionEngine.evaluate(request.user, 'dashboard.view').allowed):
            if request.headers.get('HX-Request'):
                from django.template.loader import render_to_string
                content = render_to_string(
                    'cotton/permission_denied_hx.html',
                    {'message': 'You do not have permission to access this administrative resource.'},
                    request=request
                )
                resp = HttpResponseForbidden(content, content_type='text/html')
                resp['HX-Reswap'] = 'none'
                return resp
            raise PermissionDenied("Admins only.")
        return view_func(request, *args, **kwargs)
    return _wrapped

class AdminLiveAttendanceView(AdminRequiredMixin, TemplateView):
    """Company-wide live attendance board for authorized admins and managers."""
    required_permission = 'attendance.view'
    action_type = 'view'
    template_name = 'admin_panel/attendance/live_attendance.html'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from django.db.models import OuterRef, Subquery
        from apps.attendance.models import AttendanceLocation, AttendancePolicy
        from apps.attendance.schedule_utils import (
            _SCHEDULE_REQUEST_CACHE,
            get_branch_schedule,
            is_session_open_for_event,
            resolve_employee_holiday,
            schedule_request_cache,
        )
        from apps.branches.models import Holiday
        from apps.branches.utils import is_within_geofence

        with schedule_request_cache():
            scoped_employees = list(
                get_scoped_employee_queryset(
                    self.request.user, permission_code='attendance.view', action='view'
                )
                .select_related(
                    'branch',
                    'branch__schedule',
                    'master_employee',
                    'master_employee__branch',
                    'master_employee__branch__schedule',
                )
                .order_by('full_name', 'employee_id')
            )

            today = timezone.localdate()
            now = timezone.localtime()
            emp_ids = [e.id for e in scoped_employees]
            emp_by_id = {e.id: e for e in scoped_employees}

            # Preload AttendancePolicy and today's Holiday records in O(1) queries
            policies = list(AttendancePolicy.objects.all())
            req_cache = _SCHEDULE_REQUEST_CACHE.get()
            if req_cache is not None:
                req_cache['all_policies_loaded'] = True
                req_cache['policies'][None] = next((p for p in policies if p.branch_id is None), None)
                for p in policies:
                    if p.branch_id is not None:
                        req_cache['policies'][p.branch_id] = p

            holidays_today = list(Holiday.objects.filter(date=today))
            branch_holidays = defaultdict(set)
            global_holidays = set()
            for h in holidays_today:
                if h.branch_id:
                    branch_holidays[h.branch_id].add(h.date)
                else:
                    global_holidays.add(h.date)

            open_sessions_by_emp = defaultdict(list)
            today_sessions_by_emp = defaultdict(list)

            if emp_ids:
                leave_emp_ids = set(
                    LeaveRequest.objects.filter(
                        employee_id__in=emp_ids,
                        status='approved',
                        start_date__lte=today,
                        end_date__gte=today,
                    ).values_list('employee_id', flat=True)
                )

                att_rows = (
                    Attendance.objects.filter(
                        employee_id__in=emp_ids,
                        attendance_type='check_in',
                        is_expired=False,
                    )
                    .filter(Q(date=today) | Q(check_out_time__isnull=True))
                    .order_by('-check_in_time', '-id')
                )
                for att in att_rows:
                    if att.check_out_time is None:
                        open_sessions_by_emp[att.employee_id].append(att)
                    if att.date == today:
                        today_sessions_by_emp[att.employee_id].append(att)

                latest_sync_ids = [
                    sid for sid in (
                        EmployeeProfile.objects.filter(id__in=emp_ids)
                        .annotate(
                            latest_sync_id=Subquery(
                                EmployeeLocationSync.objects.filter(
                                    employee_id=OuterRef('pk')
                                ).order_by('-timestamp', '-id').values('id')[:1]
                            )
                        )
                        .values_list('latest_sync_id', flat=True)
                    ) if sid
                ]
                syncs_by_emp = {
                    s.employee_id: s
                    for s in EmployeeLocationSync.objects.filter(id__in=latest_sync_ids)
                } if latest_sync_ids else {}

                active_open_sess_ids = []
                active_open_by_emp = {}
                missed_open_by_emp = {}
                for eid, open_list in open_sessions_by_emp.items():
                    emp_obj = emp_by_id[eid]
                    for sess in open_list:
                        if is_session_open_for_event(sess, now, employee=emp_obj, local_today=today):
                            if eid not in active_open_by_emp:
                                active_open_by_emp[eid] = sess
                                active_open_sess_ids.append(sess.id)
                        elif eid not in missed_open_by_emp:
                            missed_open_by_emp[eid] = sess

                ci_loc_ids = [
                    lid for lid in (
                        Attendance.objects.filter(id__in=active_open_sess_ids)
                        .annotate(
                            latest_ci_loc_id=Subquery(
                                AttendanceLocation.objects.filter(
                                    attendance_id=OuterRef('pk'),
                                    event='check_in',
                                    is_expired=False,
                                    latitude__isnull=False,
                                    longitude__isnull=False,
                                ).order_by('-timestamp', '-id').values('id')[:1]
                            )
                        )
                        .values_list('latest_ci_loc_id', flat=True)
                    ) if lid
                ] if active_open_sess_ids else []
                ci_locs_by_att = {
                    loc.attendance_id: loc
                    for loc in AttendanceLocation.objects.filter(id__in=ci_loc_ids)
                } if ci_loc_ids else {}
            else:
                leave_emp_ids = set()
                syncs_by_emp = {}
                ci_locs_by_att = {}
                active_open_by_emp = {}
                missed_open_by_emp = {}

            checked_in_count = 0
            checked_out_count = 0
            missed_checkout_count = 0
            off_today_count = 0
            not_yet_in_count = 0
            live_rows = []

            for emp in scoped_employees:
                master = getattr(emp, 'master_employee', None)
                branch = (
                    getattr(master, 'branch', None)
                    if (master and getattr(master, 'branch_id', None))
                    else getattr(emp, 'branch', None)
                )
                active_open_sess = active_open_by_emp.get(emp.id)
                missed_open_sess = missed_open_by_emp.get(emp.id)
                today_sess = today_sessions_by_emp.get(emp.id, [])

                if active_open_sess:
                    status_key = 'checked_in'
                    checked_in_count += 1
                    check_in_dt = active_open_sess.check_in_time
                    elapsed_hours = max(0.0, (now - check_in_dt).total_seconds() / 3600.0) if check_in_dt else 0.0
                    hours_so_far = f"{elapsed_hours:.2f}"
                    sync = syncs_by_emp.get(emp.id)
                    ci_loc = ci_locs_by_att.get(active_open_sess.id)
                    if sync and (not check_in_dt or sync.timestamp >= check_in_dt):
                        chosen = sync
                    else:
                        chosen = ci_loc or sync
                elif missed_open_sess:
                    status_key = 'missed_checkout'
                    missed_checkout_count += 1
                    check_in_dt = missed_open_sess.check_in_time
                    hours_so_far = None
                    chosen = None
                elif today_sess:
                    status_key = 'checked_out'
                    checked_out_count += 1
                    check_in_dt = today_sess[0].check_in_time
                    total_hrs = sum(float(s.total_hours or 0) for s in today_sess)
                    hours_so_far = f"{total_hrs:.2f}"
                    chosen = syncs_by_emp.get(emp.id)
                else:
                    schedule = get_branch_schedule(emp)
                    is_holiday = resolve_employee_holiday(
                        emp,
                        today,
                        schedule=schedule,
                        branch_holidays=branch_holidays,
                        global_holidays=global_holidays,
                    )
                    if emp.id in leave_emp_ids or is_holiday:
                        status_key = 'off_today'
                        off_today_count += 1
                    else:
                        status_key = 'not_yet_in'
                        not_yet_in_count += 1
                    check_in_dt = None
                    hours_so_far = None
                    chosen = None

                if chosen and chosen.latitude is not None and chosen.longitude is not None:
                    last_location_time = chosen.timestamp
                    if branch:
                        within_geofence, _ = is_within_geofence(
                            float(chosen.latitude), float(chosen.longitude), branch
                        )
                    else:
                        within_geofence = None
                else:
                    last_location_time = None
                    within_geofence = None

                live_rows.append({
                    'employee_id': emp.employee_id,
                    'full_name': emp.full_name,
                    'branch_name': branch.name if branch else 'Not assigned',
                    'status_key': status_key,
                    'check_in_time': check_in_dt,
                    'hours_so_far': hours_so_far,
                    'last_location_time': last_location_time,
                    'is_within_geofence': within_geofence,
                })

        context.update({
            'checked_in_count': checked_in_count,
            'checked_out_count': checked_out_count,
            'missed_checkout_count': missed_checkout_count,
            'off_today_count': off_today_count,
            'not_yet_in_count': not_yet_in_count,
            'live_rows': live_rows,
            'page_obj': Paginator(live_rows, 40).get_page(self.request.GET.get('page')),
            'total_employees': len(scoped_employees),
            'live_locations_url': '/attendance/live-locations/',
        })
        return context


class AdminAttendanceListView(AdminRequiredMixin, ListView):
    required_permission = 'attendance.view'
    action_type = 'view'
    model = Attendance
    template_name = 'admin_panel/admin_attendance.html'
    context_object_name = 'attendances'
    paginate_by = 20

    def visible_employees(self, include_inactive=False):
        return get_scoped_employee_queryset(
            self.request.user, 'attendance.view', 'view', include_inactive=include_inactive)

    def absent_records(self, **filters):
        if not is_company_wide(permission_scope(self.request.user, 'attendance.view')):
            filters['allowed_employee_ids'] = set(self.visible_employees(include_inactive=True).values_list('pk', flat=True))
        return get_absent_records(**filters)

    def get_queryset(self):
        date_from = self.request.GET.get('date_from')
        date_to = self.request.GET.get('date_to')
        emp_id = self.request.GET.get('employee')
        branch_id = self.request.GET.get('branch')
        att_type = self.request.GET.get('type')
        status = self.request.GET.get('status')

        records_of = self.visible_employees(include_inactive=True)

        if status == 'absent':
            return [r for r in self.absent_records(
                date_from=date_from,
                date_to=date_to,
                employee_id=emp_id,
                branch_id=branch_id
            ) if r.status == 'absent']
        elif status == 'on_leave':
            return [r for r in self.absent_records(
                date_from=date_from,
                date_to=date_to,
                employee_id=emp_id,
                branch_id=branch_id
            ) if r.status == 'on_leave']

        queryset = super().get_queryset().filter(is_expired=False, employee__in=records_of).select_related(
            'employee',
            'employee__branch',
            'employee__user',
            'employee__master_employee',
            'employee__master_employee__department',
            'employee__master_employee__designation',
        )

        if date_from:
            queryset = queryset.filter(date__gte=date_from)
        if date_to:
            queryset = queryset.filter(date__lte=date_to)
        if emp_id:
            queryset = queryset.filter(employee_id=emp_id)
        if branch_id:
            queryset = filter_employees_by_canonical_branch(queryset, branch_id, prefix='employee__')
        if att_type:
            queryset = queryset.filter(type=att_type)
        if status:
            if status == 'present':
                queryset = queryset.filter(status__in=['on_time', 'late'])
            else:
                queryset = queryset.filter(status=status)

        return queryset.order_by('-date', '-check_in_time')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)

        date_from = self.request.GET.get('date_from')
        date_to = self.request.GET.get('date_to')
        emp_id = self.request.GET.get('employee')
        branch_id = self.request.GET.get('branch')
        att_type = self.request.GET.get('type')
        status = self.request.GET.get('status')

        records_of = self.visible_employees(include_inactive=True)

        # Build base queryset for counting (excluding status filter)
        base_qs = Attendance.objects.filter(is_expired=False, employee__in=records_of).select_related('employee', 'employee__branch')
        if date_from:
            base_qs = base_qs.filter(date__gte=date_from)
        if date_to:
            base_qs = base_qs.filter(date__lte=date_to)
        if emp_id:
            base_qs = base_qs.filter(employee_id=emp_id)
        if branch_id:
            base_qs = filter_employees_by_canonical_branch(base_qs, branch_id, prefix='employee__')
        if att_type:
            base_qs = base_qs.filter(type=att_type)

        # Count Field and base count
        base_aggs = base_qs.aggregate(
            total_field=Count('id', filter=Q(type='field')),
            total_count=Count('id'),
            present_count=Count('id', filter=Q(attendance_type='check_in')),
            late_count=Count('id', filter=Q(attendance_type='check_in', status='late')),
        )
        total_present = base_qs.filter(
            attendance_type='check_in'
        ).values('employee_id', 'date').distinct().count()

        total_late = base_qs.filter(
            attendance_type='check_in', status='late'
        ).values('employee_id', 'date').distinct().count()

        total_field = base_aggs['total_field']

        # Count Absent / On Leave (using the helper)
        absent_records = self.absent_records(
            date_from=date_from,
            date_to=date_to,
            employee_id=emp_id,
            branch_id=branch_id
        )
        total_absent = sum(1 for r in absent_records if r.status == 'absent')
        total_on_leave = sum(1 for r in absent_records if r.status == 'on_leave')

        # Determine total_records based on active status filter
        if status == 'absent':
            total_records = total_absent
        elif status == 'on_leave':
            total_records = total_on_leave
        elif status == 'present':
            total_records = base_aggs['present_count']
        elif status == 'late':
            total_records = base_aggs['late_count']
        else:
            total_records = base_aggs['total_count']

        context['total_records'] = total_records
        context['total_present'] = total_present
        context['total_absent'] = total_absent
        context['total_on_leave'] = total_on_leave
        context['total_late'] = total_late
        context['total_field'] = total_field

        employees = self.visible_employees()
        context['employees'] = list(employees.only('id', 'full_name').order_by('full_name'))
        if is_company_wide(permission_scope(self.request.user, 'attendance.view')):
            from apps.branches.utils import get_cached_branches
            context['branches'] = get_cached_branches()
        else:
            context['branches'] = Branch.objects.filter(
                Q(pk__in=employees.values('branch_id')) | Q(pk__in=employees.values('master_employee__branch_id'))).order_by('name')

        get_copy = self.request.GET.copy()
        if 'page' in get_copy:
            del get_copy['page']
        context['query_string'] = get_copy.urlencode()

        # Attach Leave Balance (remaining days, per leave type) as visible info
        year = timezone.localdate().year
        if date_from:
            try:
                year = datetime.strptime(date_from, '%Y-%m-%d').year
            except ValueError:
                pass

        page_attendances = context['attendances']
        employee_ids = {
            getattr(att, 'employee_id', getattr(getattr(att, 'employee', None), 'id', None))
            for att in page_attendances
        }
        employee_ids.discard(None)

        leave_types = get_cached_leave_types()
        balances_qs = LeaveBalance.objects.filter(employee_id__in=employee_ids, year=year).select_related('leave_type')

        balances_by_emp = defaultdict(list)
        for bal in balances_qs:
            balances_by_emp[bal.employee_id].append({
                'type': bal.leave_type,
                'remaining': bal.remaining_days,
                'total': bal.total_days
            })

        for emp_id in employee_ids:
            emp_bals = balances_by_emp[emp_id]
            existing_types = {b['type'].id for b in emp_bals}
            for lt in leave_types:
                if lt.id not in existing_types:
                    emp_bals.append({
                        'type': lt,
                        'remaining': lt.default_days_per_year,
                        'total': lt.default_days_per_year
                    })

        for att in page_attendances:
            att_emp_id = getattr(att, 'employee_id', getattr(getattr(att, 'employee', None), 'id', None))
            att.leave_balances = balances_by_emp.get(att_emp_id, [])

        return context

class ExportAttendanceCSVView(AdminRequiredMixin, View):
    required_permission = 'attendance.export'
    action_type = 'export'

    def get(self, request, *args, **kwargs):
        date_single = request.GET.get('date')
        date_from = request.GET.get('date_from') or date_single
        date_to = request.GET.get('date_to') or date_single
        emp_id = request.GET.get('employee')
        branch_id = request.GET.get('branch')
        att_type = request.GET.get('type') or request.GET.get('attendance_type')
        status = request.GET.get('status')

        today = timezone.localdate()
        try:
            date_from_obj = datetime.strptime(date_from, '%Y-%m-%d').date() if date_from else today
        except (ValueError, TypeError):
            date_from_obj = today
        try:
            date_to_obj = datetime.strptime(date_to, '%Y-%m-%d').date() if date_to else date_from_obj
        except (ValueError, TypeError):
            date_to_obj = date_from_obj

        scoped_employees = get_scoped_employee_queryset(
            request.user, permission_code='attendance.export', action='export'
        )
        from apps.attendance import reporting_service
        data = reporting_service.get_daily_report_data(
            start_date=date_from_obj,
            end_date=date_to_obj,
            employee_id=emp_id or None,
            branch_id=branch_id or None,
            employee_queryset=scoped_employees,
            status=status or None,
            attendance_type=att_type or None,
        )
        records = data['rows']

        export_format = request.GET.get('format', 'excel')

        if export_format in ('excel', 'xlsx'):
            import openpyxl
            from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
            from openpyxl.utils import get_column_letter

            wb = openpyxl.Workbook()
            ws = wb.active
            ws.title = "Attendance Report"
            ws.views.sheetView[0].showGridLines = True

            # Styling definitions
            header_fill = PatternFill(start_color="1877F2", end_color="1877F2", fill_type="solid")
            header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
            title_font = Font(name="Calibri", size=16, bold=True, color="1E293B")
            subtitle_font = Font(name="Calibri", size=10, italic=True, color="64748B")
            regular_font = Font(name="Calibri", size=10, color="0F172A")
            center_align = Alignment(horizontal="center", vertical="center")
            left_align = Alignment(horizontal="left", vertical="center")
            right_align = Alignment(horizontal="right", vertical="center")
            thin_border = Border(
                left=Side(style='thin', color='E2E8F0'),
                right=Side(style='thin', color='E2E8F0'),
                top=Side(style='thin', color='E2E8F0'),
                bottom=Side(style='thin', color='E2E8F0')
            )

            # Title block
            ws.merge_cells('A1:K1')
            ws['A1'] = "FieldTrack — Comprehensive Attendance Report"
            ws['A1'].font = title_font
            ws['A1'].alignment = left_align

            from apps.attendance.reporting_service import BD_TZ
            ws.merge_cells('A2:K2')
            ws['A2'] = f"Generated on: {timezone.localtime(timezone.now(), BD_TZ).strftime('%d %B %Y, %I:%M %p')} (Asia/Dhaka) | Filter: {date_from_obj} to {date_to_obj}"
            ws['A2'].font = subtitle_font
            ws['A2'].alignment = left_align

            # Headers
            headers = ['SN', 'Date', 'Employee ID', 'Employee Name', 'Branch', 'Check In', 'Check Out', 'Hours Worked', 'Type', 'Status', 'Notes / Location']
            ws.row_dimensions[4].height = 26
            for col_num, header_title in enumerate(headers, 1):
                cell = ws.cell(row=4, column=col_num, value=header_title)
                cell.fill = header_fill
                cell.font = header_font
                cell.alignment = center_align
                cell.border = thin_border

            # Data rows (authoritative employee-day rows)
            row_idx = 5
            for idx, r in enumerate(records, 1):
                emp = r['employee']
                ci = r['check_in']
                cis = r['check_in_sessions'] or []
                fvs = r['field_visits'] or []
                in_val = r['check_in_time_str'] if (r.get('check_in_time') and r.get('check_in_time_str')) else '—'
                out_val = '—' if (r.get('is_open_session') or not r.get('check_out_time')) else (
                    r['check_out_time_str'] or '—'
                )
                branch_name = emp.branch.name if getattr(emp, 'branch', None) else 'Unassigned'
                hours_val = float(r.get('total_hours') or 0.0)
                if cis and fvs:
                    type_display = 'Check In / Field Visit'
                elif cis:
                    type_display = ci.get_type_display() if hasattr(ci, 'get_type_display') else 'Office'
                elif fvs:
                    type_display = 'Field Visit'
                else:
                    type_display = r['status_display']

                loc_str = r['location'].address if r.get('location') and hasattr(r['location'], 'address') else ''
                note_str = r.get('notes') or loc_str or ''

                ws.row_dimensions[row_idx].height = 20
                row_data = [
                    (idx, center_align),
                    (str(r['date']), center_align),
                    (emp.employee_id or '', center_align),
                    (emp.full_name or '', left_align),
                    (branch_name, left_align),
                    (in_val, center_align),
                    (out_val, center_align),
                    (hours_val, right_align),
                    (type_display, center_align),
                    (r['status_display'], center_align),
                    (note_str, left_align),
                ]
                for col_idx, (val, align) in enumerate(row_data, 1):
                    c = ws.cell(row=row_idx, column=col_idx, value=val)
                    c.font = regular_font
                    c.alignment = align
                    c.border = thin_border
                row_idx += 1

            for col in ws.columns:
                max_len = 0
                col_letter = get_column_letter(col[0].column)
                for cell in col:
                    if cell.row < 4:
                        continue
                    val_str = str(cell.value or '')
                    if len(val_str) > max_len:
                        max_len = len(val_str)
                ws.column_dimensions[col_letter].width = max(max_len + 4, 12)

            response = HttpResponse(
                content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
            )
            response['Content-Disposition'] = f'attachment; filename="attendance_report_{timezone.localdate()}.xlsx"'
            save_workbook(wb, response)
            return response

        # Fallback to CSV format
        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = f'attachment; filename="attendance_export_{timezone.localdate()}.csv"'

        writer = csv_writer(response)
        writer.writerow(['SN', 'Date', 'Employee ID', 'Employee Name', 'Branch', 'Check In', 'Check Out', 'Hours', 'Type', 'Status', 'Note'])

        for idx, r in enumerate(records, 1):
            emp = r['employee']
            ci = r['check_in']
            cis = r['check_in_sessions'] or []
            fvs = r['field_visits'] or []
            in_val = r['check_in_time_str'] if (r.get('check_in_time') and r.get('check_in_time_str')) else '—'
            out_val = '—' if (r.get('is_open_session') or not r.get('check_out_time')) else (
                r['check_out_time_str'] or '—'
            )
            branch_name = emp.branch.name if getattr(emp, 'branch', None) else 'Unassigned'
            if cis and fvs:
                type_display = 'Check In / Field Visit'
            elif cis:
                type_display = ci.get_type_display() if hasattr(ci, 'get_type_display') else 'Office'
            elif fvs:
                type_display = 'Field Visit'
            else:
                type_display = r['status_display']

            writer.writerow([
                idx,
                r['date'],
                emp.employee_id or '',
                emp.full_name or '',
                branch_name,
                in_val,
                out_val,
                f"{r['total_hours']:.2f}" if r['total_hours'] > 0 else '',
                type_display,
                r['status_display'],
                r.get('notes') or ''
            ])

        return response

def get_visible_attendance_or_403(user, queryset, pk):
    attendance = get_object_or_404(queryset, pk=pk)
    if not get_scoped_employee_queryset(user, 'attendance.view', 'view', include_inactive=True).filter(pk=attendance.employee_id).exists():
        raise PermissionDenied('This attendance record is outside your data scope.')
    return attendance


class ManualEntryView(AdminRequiredMixin, ManageRecordsMixin, FormView):
    required_permission = 'attendance.add'
    action_type = 'add'
    template_name = 'admin_panel/manual_entry.html'
    form_class = ManualAttendanceForm
    success_url = '/admin-panel/attendance/'

    def form_valid(self, form):
        from apps.attendance.services import recalculate_session

        att = form.save(commit=False)
        if not att.attendance_type:
            att.attendance_type = 'check_in'
        recalculate_session(att)

        reason = form.cleaned_data.get('admin_override_reason')
        if reason:
            att.note = f"Admin Override: {reason}"

        att.save()
        messages.success(self.request, "Manual attendance record added successfully.")
        return super().form_valid(form)

class AttendanceDetailView(RoleRequiredMixin, DetailView):
    required_permission = 'attendance.view'
    action_type = 'view'
    model = Attendance
    template_name = 'admin_panel/attendance_detail.html'
    context_object_name = 'attendance'

    def dispatch(self, request, *args, **kwargs):
        from apps.accounts.engine import PermissionEngine
        if not (request.user.is_superuser or PermissionEngine.evaluate(request.user, 'attendance.view').allowed):
            from django.http import HttpResponseForbidden
            return HttpResponseForbidden("Unauthorized to view attendance details.")
        return super().dispatch(request, *args, **kwargs)

    def get_object(self, queryset=None):
        return get_visible_attendance_or_403(self.request.user, self.get_queryset(), self.kwargs['pk'])

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        attendance = self.object
        employee = attendance.employee
        locations = attendance.locations.all().order_by('timestamp')

        # Date range for today in BST timezone
        tz = timezone.get_current_timezone()
        today = attendance.date

        # Start and end datetimes for today
        start_dt = timezone.make_aware(datetime.combine(today, datetime.min.time()), tz)
        end_dt = timezone.make_aware(datetime.combine(today, datetime.max.time()), tz)

        time_from = self.request.GET.get('time_from')
        time_to = self.request.GET.get('time_to')

        if time_from:
            try:
                tf = datetime.strptime(time_from, '%H:%M').time()
                start_dt = timezone.make_aware(datetime.combine(today, tf), tz)
            except ValueError:
                pass
        if time_to:
            try:
                tt = datetime.strptime(time_to, '%H:%M').time()
                end_dt = timezone.make_aware(datetime.combine(today, tt), tz)
            except ValueError:
                pass

        syncs = EmployeeLocationSync.objects.filter(
            employee=employee,
            timestamp__range=(start_dt, end_dt)
        ).order_by('timestamp')

        context['location_syncs'] = syncs
        context['locations'] = locations
        context['first_location'] = locations.first()
        context['last_location'] = locations.last()
        context['time_from'] = time_from or ''
        context['time_to'] = time_to or ''
        return context


class AttendanceLocationsView(AdminRequiredMixin, View):
    required_permission = 'attendance.view'
    action_type = 'view'
    def get(self, request, pk):
        attendance = get_visible_attendance_or_403(request.user, Attendance.objects.all(), pk)
        locations = attendance.locations.all().order_by('timestamp')
        return render(request, 'admin_panel/partials/location_timeline.html', {
            'locations': locations,
        })


class SyntheticAttendance:
    def __init__(self, employee, date, status='absent', note='Absent'):
        self.id = None
        self.employee = employee
        self.date = date
        self.check_in_time = None
        self.check_out_time = None
        self.total_hours = None
        self.photo = None
        self.attendance_type = ''  # empty to prevent showing check-in/out badges
        self.type = 'office'
        self.status = status
        self.is_early_checkout = False
        self.note = note

    def get_type_display(self):
        return 'Office'

    def get_status_display(self):
        if self.status == 'on_leave':
            return 'On Leave'
        return 'Absent'


def get_absent_records(date_from=None, date_to=None, employee_id=None, branch_id=None, employee_queryset=None, allowed_employee_ids=None):
    """
    Computes absent and unpunched approved-leave SyntheticAttendance records
    directly from canonical get_daily_report_data rows.
    """
    today = timezone.localdate()

    if date_from:
        if isinstance(date_from, str):
            try:
                start_date = datetime.strptime(date_from, '%Y-%m-%d').date()
            except ValueError:
                start_date = today
        else:
            start_date = date_from
    else:
        start_date = today

    if date_to:
        if isinstance(date_to, str):
            try:
                end_date = datetime.strptime(date_to, '%Y-%m-%d').date()
            except ValueError:
                end_date = start_date
        else:
            end_date = date_to
    else:
        end_date = start_date

    # Ensure start_date <= end_date
    if start_date > end_date:
        start_date, end_date = end_date, start_date

    from apps.attendance.reporting_service import get_daily_report_data

    report = get_daily_report_data(
        start_date=start_date,
        end_date=end_date,
        employee_id=employee_id,
        branch_id=branch_id,
        employee_queryset=employee_queryset,
        allowed_employee_ids=allowed_employee_ids,
    )

    on_leave_emp_ids = {
        row['employee'].id
        for row in report['rows']
        if row.get('status') == 'on_leave'
    }
    leave_notes = {}
    if on_leave_emp_ids:
        for req in LeaveRequest.objects.filter(
            employee_id__in=on_leave_emp_ids,
            status='approved',
            start_date__lte=end_date,
            end_date__gte=start_date,
        ).select_related('leave_type'):
            s_date = max(req.start_date, start_date)
            e_date = min(req.end_date, end_date)
            curr = s_date
            while curr <= e_date:
                leave_notes[(req.employee_id, curr)] = f"On Leave - {req.leave_type.name}"
                curr += timedelta(days=1)

    synthetic_records = []
    for row in report['rows']:
        emp = row['employee']
        curr_date = row['date']
        day_calc = row.get('day_calc') or {}
        if day_calc.get('schedule_state') == 'pending_shift':
            continue
        if row.get('is_absent') and row.get('status') == 'absent':
            synthetic_records.append(SyntheticAttendance(emp, curr_date, status='absent', note="Absent"))
        elif row.get('status') == 'on_leave':
            synthetic_records.append(
                SyntheticAttendance(
                    emp,
                    curr_date,
                    status='on_leave',
                    note=leave_notes.get((emp.id, curr_date), "On Leave"),
                )
            )

    # Sort: employee name ascending, date descending
    synthetic_records.sort(key=lambda x: x.employee.full_name)
    synthetic_records.sort(key=lambda x: x.date, reverse=True)
    return synthetic_records


def get_unified_deductions(date_from=None, date_to=None, employee_id=None, branch_id=None, leave_type_id=None, employee_queryset=None):
    from apps.attendance.models import AttendanceAbsentLog
    from apps.leave.models import LeaveRequest
    from apps.employees.models import EmployeeProfile
    from datetime import datetime, timedelta

    # 1. Fetch relevant active employees
    if employee_queryset is not None:
        employees = employee_queryset.filter(is_active=True)
    else:
        employees = EmployeeProfile.objects.filter(is_active=True)
    if employee_id:
        employees = employees.filter(id=employee_id)
    if branch_id:
        employees = filter_employees_by_canonical_branch(employees, branch_id)
    employees = {emp.id: emp for emp in employees.select_related('branch__schedule', 'master_employee__branch__schedule', 'user')}

    valid_employee_ids = list(employees.keys())
    if not valid_employee_ids:
        return []

    # 2. Query AttendanceAbsentLog
    absent_logs = AttendanceAbsentLog.objects.filter(employee_id__in=valid_employee_ids).select_related('leave_type_deducted')

    if date_from and date_from != "":
        d_from = datetime.strptime(date_from, '%Y-%m-%d').date() if isinstance(date_from, str) else date_from
        absent_logs = absent_logs.filter(date__gte=d_from)
    else:
        d_from = None

    if date_to and date_to != "":
        d_to = datetime.strptime(date_to, '%Y-%m-%d').date() if isinstance(date_to, str) else date_to
        absent_logs = absent_logs.filter(date__lte=d_to)
    else:
        d_to = None

    if leave_type_id:
        absent_logs = absent_logs.filter(leave_type_deducted_id=leave_type_id)

    deductions = []

    # Add absent logs to list
    for log in absent_logs:
        emp = employees.get(log.employee_id)
        if emp:
            deductions.append({
                'employee': emp,
                'date': log.date,
                'leave_type_deducted': log.leave_type_deducted,
                'branch': emp.branch,
                'source_type': 'absent_log',
                'record_id': log.id,
                'leave_request': None,
            })

    # 3. Query approved LeaveRequest
    leave_requests = LeaveRequest.objects.filter(
        employee_id__in=valid_employee_ids,
        status='approved'
    ).select_related('leave_type', 'reviewed_by')

    if d_from:
        leave_requests = leave_requests.filter(end_date__gte=d_from)
    if d_to:
        leave_requests = leave_requests.filter(start_date__lte=d_to)
    if leave_type_id:
        leave_requests = leave_requests.filter(leave_type_id=leave_type_id)

    from apps.attendance.schedule_utils import resolve_employee_holiday

    leave_requests = [req for req in leave_requests if req.employee_id in employees]
    branch_holidays, global_holidays, schedules = _build_leave_holiday_context(leave_requests, employees.values(), d_from, d_to)
    for req in leave_requests:
        emp = employees.get(req.employee_id)
        if not emp:
            continue

        schedule = schedules[emp.id]

        s_date = req.start_date
        if d_from:
            s_date = max(s_date, d_from)

        e_date = req.end_date
        if d_to:
            e_date = min(e_date, d_to)

        curr = s_date
        while curr <= e_date:
            if not resolve_employee_holiday(emp, curr, schedule=schedule, branch_holidays=branch_holidays, global_holidays=global_holidays):
                deductions.append({
                    'employee': emp,
                    'date': curr,
                    'leave_type_deducted': req.leave_type,
                    'branch': emp.branch,
                    'source_type': 'leave_request',
                    'record_id': req.id,
                    'leave_request': req,
                })
            curr += timedelta(days=1)

    # Sort unified list: date descending, employee name ascending
    deductions.sort(key=lambda x: x['employee'].full_name)
    deductions.sort(key=lambda x: x['date'], reverse=True)
    return deductions


def _build_calendar_weeks(year, month, att_by_date=None, schedule=None, leave_dates=None, day_calcs=None, employee=None):
    """
    Build calendar week rows for a month.
    Uses canonical employee-day calculation if day_calcs is provided or calculates consistently.
    Colors: green=on_time, amber=late, red=absent, purple=field_visit_only, blue=on_leave, gray=holiday/off_day, future=future
    """
    from apps.attendance.schedule_utils import resolve_employee_holiday
    cal_mod.setfirstweekday(cal_mod.SATURDAY)
    weeks = []
    today = timezone.localdate()
    for week in cal_mod.monthcalendar(year, month):
        row = []
        for idx, day in enumerate(week):
            if day == 0:
                row.append(None)
                continue
            d = _date(year, month, day)
            if day_calcs and d in day_calcs:
                dc = day_calcs[d]
                row.append({
                    'day': day,
                    'date': d,
                    'date_str': d.strftime('%Y-%m-%d'),
                    'check_in': dc.get('check_in'),
                    'has_fv': dc.get('field_visit_count', 0) > 0,
                    'is_weekend': dc.get('is_holiday', False),
                    'is_late': dc.get('is_late', False),
                    'color': dc.get('calendar_color', 'gray'),
                })
            else:
                day_atts = att_by_date.get(d, []) if att_by_date else []
                from apps.attendance.reporting_service import calculate_employee_day
                is_hol = resolve_employee_holiday(employee, d, schedule=schedule)
                is_ol = bool(leave_dates and d in leave_dates)
                dc = calculate_employee_day(employee, d, day_atts, schedule=schedule, is_holiday=is_hol, is_on_leave=is_ol, today=today)
                row.append({
                    'day': day,
                    'date': d,
                    'date_str': d.strftime('%Y-%m-%d'),
                    'check_in': dc.get('check_in'),
                    'has_fv': dc.get('field_visit_count', 0) > 0,
                    'is_weekend': dc.get('is_holiday', False),
                    'is_late': dc.get('is_late', False),
                    'color': dc.get('calendar_color', 'gray'),
                })
        weeks.append(row)
    return weeks


def _filter_qs_by_request(qs, request, scoped_employees=None):
    """Apply shared GET filters (date/date_from/date_to/employee/branch)."""
    qs = qs.filter(is_expired=False)
    date_single = request.GET.get('date', '')
    date_from   = request.GET.get('date_from', '')
    date_to     = request.GET.get('date_to', '')
    emp         = request.GET.get('employee', '')
    branch      = request.GET.get('branch', '')

    if scoped_employees is not None:
        authorized_emp_ids = list(scoped_employees.values_list('id', flat=True))
        qs = qs.filter(employee_id__in=authorized_emp_ids)
    else:
        # Enforce Manager branch limits
        eval_res = PermissionEngine.evaluate(request.user, 'reports.view')
        can_view_all = getattr(request.user, 'role', '') != 'manager' and (request.user.is_superuser or eval_res.scope == DataScope.GLOBAL)
        role_name = 'admin' if can_view_all else 'manager'
        profile = getattr(request.user, 'employee_profile', None)

        if not can_view_all and role_name == 'manager':
            canon_branch_id = _get_canonical_branch_id(profile) if profile else None
            branch = str(canon_branch_id) if canon_branch_id else None
        elif not can_view_all:
            branch = None

    if date_single:
        qs = qs.filter(date=date_single)
    else:
        if date_from:
            qs = qs.filter(date__gte=date_from)
        if date_to:
            qs = qs.filter(date__lte=date_to)
    if emp:
        qs = qs.filter(employee_id=emp)
    if branch:
        qs = filter_employees_by_canonical_branch(qs, branch, prefix='employee__')
    return qs


# ─────────────────────────────────────────────────────────────────
# REPORT VIEWS
# ─────────────────────────────────────────────────────────────────

class ReportsMainView(AdminRequiredMixin, TemplateView):
    required_permission = 'reports.view'
    action_type = 'view'
    template_name = 'admin_panel/reports/main.html'

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        from django.db.models import Count
        from django.db.models.functions import ExtractHour
        from apps.admin_panel.analytics_service import get_attendance_analytics
        from apps.attendance import reporting_service

        today = timezone.localdate()
        thirty_days_ago = today - timedelta(days=30)

        # 1. Total headcount & employee selector
        scoped_employees = get_scoped_employee_queryset(self.request.user, permission_code='reports.view', action='view')
        employees = ctx['employees'] = list(scoped_employees.only('id', 'full_name', 'employee_id').order_by('full_name'))
        authorized_emp_ids = [employee.pk for employee in employees]
        total_employees = len(authorized_emp_ids)

        # 2. Canonical employee-day analytics (shared with attendance dashboard & reports)
        analytics = get_attendance_analytics(
            self.request.user,
            {'range': 'custom', 'start_date': thirty_days_ago.isoformat(), 'end_date': today.isoformat()},
            compare=False,  # this page shows no earlier period, which cost as much as the shown one
        )
        summary = analytics['analytics_summary']

        ctx['avg_attendance_rate'] = summary['attendance_rate']
        ctx['avg_work_hours'] = summary['avg_work_hours']
        ctx['on_time_rate'] = summary['on_time_rate']
        ctx['total_employees_count'] = total_employees
        ctx['review_needed_count'] = summary.get('total_review_needed', 0)
        ctx['history_unavailable_count'] = summary.get('total_history_unavailable', 0)

        # 3. Daily Attendance Trend for Chart (Last 15 days from canonical daily_series)
        daily_series = summary.get('daily_series', [])
        ctx['attendance_trend'] = [
            {
                'date': entry['date'],
                'present': entry['present'],
                'late': entry['late'],
            }
            for entry in daily_series[-15:]
        ]

        # 4. Peak check-in hours breakdown
        checkins_30d = Attendance.objects.filter(
            employee_id__in=authorized_emp_ids,
            date__range=(thirty_days_ago, today),
            attendance_type='check_in',
            is_expired=False
        )
        hour_qs = checkins_30d.annotate(
            hour=ExtractHour('check_in_time')
        ).values('hour').annotate(count=Count('id')).order_by('hour')

        hour_breakdown = {h: 0 for h in range(7, 14)}
        for entry in hour_qs:
            h = entry['hour']
            if h is not None and 7 <= h <= 13:
                hour_breakdown[h] = entry['count']

        ctx['hour_breakdown'] = [{'hour': f"{h:02d}:00", 'count': count} for h, count in hour_breakdown.items()]

        # 5. Department comparison (canonical employee-day present & late)
        dept_stats = []
        for _, d_info in (summary.get('dept_stats') or {}).items():
            tot = d_info['present']
            late_c = d_info.get('late', 0)
            ot_rate = round(((tot - late_c) / tot * 100), 1) if tot > 0 else None
            dept_stats.append({
                'name': d_info['name'],
                'on_time_pct': ot_rate,
                'total': tot,
            })
        dept_stats.sort(key=lambda x: x['total'], reverse=True)
        ctx['dept_stats'] = dept_stats[:5]

        # 6. Today Summary using canonical get_daily_report_data
        daily_today = reporting_service.get_daily_report_data(
            report_date=today,
            employee_queryset=scoped_employees,
        )
        ctx['today_present_count'] = daily_today['present']
        ctx['today_late_count'] = daily_today['late']

        recent_logs = Attendance.objects.filter(
            employee_id__in=authorized_emp_ids,
            is_expired=False
        ).select_related('employee', 'employee__branch', 'employee__user', 'employee__master_employee').prefetch_related('locations').order_by('-date', '-check_in_time')[:20]

        recent_list = []
        for a in recent_logs:
            loc = next((l for l in a.locations.all() if l.event == 'check_in'), None) if a.attendance_type == 'check_in' else None
            recent_list.append({
                'id': a.id,
                'employee': a.employee,
                'date': a.date,
                'check_in_time': a.check_in_time,
                'check_out_time': a.check_out_time,
                'total_hours': a.total_hours,
                'type': a.get_type_display(),
                'status': a.status,
                'status_display': a.get_status_display(),
                'location': loc.address if (loc and loc.address) else (a.employee.branch.name if (a.employee and a.employee.branch) else '—'),
                'note': a.note or '',
            })
        ctx['recent_records'] = recent_list
        ctx['today_date'] = today

        # 9. Leave KPIs for current month
        from apps.leave.models import LeaveRequest
        m_start = today.replace(day=1)
        _, m_last_day = cal_mod.monthrange(today.year, today.month)
        m_end = today.replace(day=m_last_day)

        approved_leaves_month = LeaveRequest.objects.filter(
            employee_id__in=authorized_emp_ids,
            status='approved',
            start_date__lte=m_end,
            end_date__gte=m_start
        )
        total_leave_days_month = sum(
            (min(req.end_date, m_end) - max(req.start_date, m_start)).days + 1
            for req in approved_leaves_month
        )

        ctx['leave_approved_days_month'] = total_leave_days_month
        ctx['leave_pending_count'] = LeaveRequest.objects.filter(
            employee_id__in=authorized_emp_ids,
            status__in=['pending', 'manager_approved']
        ).count()

        top_leave_type_obj = LeaveRequest.objects.filter(
            employee_id__in=authorized_emp_ids,
            start_date__lte=m_end,
            end_date__gte=m_start
        ).values('leave_type__name').annotate(count=Count('id')).order_by('-count').first()

        ctx['top_leave_type'] = top_leave_type_obj['leave_type__name'] if top_leave_type_obj else "None"

        return ctx


class DailyReportView(AdminRequiredMixin, View):
    required_permission = 'reports.view'
    action_type = 'view'
    template_name = 'admin_panel/reports/daily.html'

    def get(self, request):
        date_str = request.GET.get('date', '')
        date_from_str = request.GET.get('date_from', '') or date_str
        date_to_str = request.GET.get('date_to', '') or date_str
        today = timezone.localdate()

        try:
            start_date = datetime.strptime(date_from_str, '%Y-%m-%d').date() if date_from_str else today
        except (ValueError, TypeError):
            start_date = today
        try:
            end_date = datetime.strptime(date_to_str, '%Y-%m-%d').date() if date_to_str else start_date
        except (ValueError, TypeError):
            end_date = start_date
        if start_date > end_date:
            start_date, end_date = end_date, start_date

        emp_id       = request.GET.get('employee', '')
        branch_id    = request.GET.get('branch', '')
        status_param = request.GET.get('status', '')
        type_param   = request.GET.get('type', '') or request.GET.get('attendance_type', '')

        scoped_employees = get_historical_scoped_employee_queryset(
            request.user, start_date=start_date, end_date=end_date, permission_code='reports.view', action='view'
        )

        eval_res = PermissionEngine.evaluate(request.user, 'reports.view', action_type='view')
        if eval_res.data_scope in (DataScope.GLOBAL, DataScope.COMPANY):
            branches = Branch.objects.all().order_by('name')
        else:
            auth_branch_ids = scoped_employees.filter(branch_id__isnull=False).values_list('branch_id', flat=True).distinct()
            branches = Branch.objects.filter(id__in=auth_branch_ids).order_by('name')

        selector_employees = scoped_employees.only('id', 'full_name').order_by('full_name')

        from apps.attendance import reporting_service
        data = reporting_service.get_daily_report_data(
            start_date=start_date,
            end_date=end_date,
            employee_id=emp_id or None,
            branch_id=branch_id or None,
            employee_queryset=scoped_employees,
            status=status_param or None,
            attendance_type=type_param or None,
        )

        page_number = request.GET.get('page', 1)
        paginator = Paginator(data['rows'], 15)
        page_obj = paginator.get_page(page_number)

        return render(request, self.template_name, {
            'report_date':       start_date,
            'date_from':         start_date,
            'date_to':           end_date,
            'is_date_range':     start_date != end_date,
            'page_obj':          page_obj,
            'rows':              page_obj.object_list,
            'present':           data['present'],
            'absent':            data['absent'],
            'late':              data['late'],
            'field_total':       data['field_total'],
            'total_hours':       data['total_hours'],
            'employees':         selector_employees,
            'branches':          branches,
            'selected_employee': emp_id,
            'selected_branch':   branch_id,
            'selected_status':   status_param,
            'selected_type':     type_param,
        })


class MonthlyReportView(AdminRequiredMixin, View):
    required_permission = 'reports.view'
    action_type = 'view'
    template_name = 'admin_panel/reports/monthly.html'

    def get(self, request):
        today = timezone.localdate()
        try:
            year  = int(request.GET.get('year',  today.year))
            month = int(request.GET.get('month', today.month))
        except (ValueError, TypeError):
            year, month = today.year, today.month
        month = max(1, min(12, month))

        emp_id    = request.GET.get('employee', '')
        branch_id = request.GET.get('branch', '')
        status_param = request.GET.get('status', '')
        type_param = request.GET.get('type', '') or request.GET.get('attendance_type', '')

        from datetime import date
        import calendar as cal_mod
        month_start = date(year, month, 1)
        month_end = date(year, month, cal_mod.monthrange(year, month)[1])
        scoped_employees = get_historical_scoped_employee_queryset(
            request.user, start_date=month_start, end_date=month_end, permission_code='reports.view', action='view'
        )

        eval_res = PermissionEngine.evaluate(request.user, 'reports.view', action_type='view')
        if eval_res.data_scope in (DataScope.GLOBAL, DataScope.COMPANY):
            branches = Branch.objects.only('id', 'name').order_by('name')
        else:
            auth_branch_ids = scoped_employees.filter(branch_id__isnull=False).values_list('branch_id', flat=True).distinct()
            branches = Branch.objects.filter(id__in=auth_branch_ids).only('id', 'name').order_by('name')

        selector_employees = scoped_employees.only('id', 'full_name').order_by('full_name')
        page = request.GET.get('page', 1)

        from apps.attendance import reporting_service

        data = reporting_service.get_monthly_report_data(
            year=year,
            month=month,
            employee_id=emp_id or None,
            branch_id=branch_id or None,
            employee_queryset=scoped_employees,
            status=status_param or None,
            attendance_type=type_param or None,
            page=page,
            page_size=30,
        )
        page_obj = data['page_obj']

        prev_y, prev_m = (year, month - 1) if month > 1 else (year - 1, 12)
        next_y, next_m = (year, month + 1) if month < 12 else (year + 1, 1)

        return render(request, self.template_name, {
            'year': year, 'month': month,
            'month_name':        cal_mod.month_name[month],
            'working_days':      data['working_days'],
            'working_days_label': data.get('working_days_label', 'Target days'),
            'month_start':       date(year, month, 1),
            'month_end':         date(year, month, data['days_in_month']),
            'page_obj':          page_obj,
            'rows':              page_obj.object_list,
            'total_present':     data['total_present'],
            'total_absent':      data['total_absent'],
            'total_on_leave':    data['total_on_leave'],
            'total_late':        data['total_late'],
            'total_field':       data['total_field'],
            'total_overtime':    data.get('total_overtime', '0h'),
            'avg_att_pct':       data['avg_att_pct'],
            'all_days':          data.get('all_days', []),
            'employees':         selector_employees,
            'branches':          branches,
            'selected_employee': emp_id,
            'selected_branch':   branch_id,
            'selected_status':   status_param,
            'selected_type':     type_param,
            'prev_m': prev_m, 'prev_y': prev_y,
            'next_m': next_m, 'next_y': next_y,
        })


def format_hours_minutes(total_hours_val):
    if not total_hours_val:
        return "0 min"
    total_minutes = int(round(float(total_hours_val) * 60))
    if total_minutes == 0:
        return "0 min"
    hours = total_minutes // 60
    minutes = total_minutes % 60

    if hours == 0:
        return f"{minutes} min"
    elif minutes == 0:
        return f"{hours}h"
    else:
        return f"{hours}h {minutes}m"

def format_minutes(total_minutes):
    if not total_minutes or total_minutes == 0:
        return "0 min"
    hours = total_minutes // 60
    minutes = total_minutes % 60
    if hours == 0:
        return f"{minutes} min"
    elif minutes == 0:
        return f"{hours}h"
    else:
        return f"{hours}h {minutes}m"


class EmployeeReportView(AdminRequiredMixin, View):
    required_permission = 'reports.view'
    action_type = 'view'
    template_name = 'admin_panel/reports/employee_report.html'

    def get(self, request, pk, year=None, month=None):
        import datetime as dt_mod
        employee = get_scoped_employee_or_404(request.user, pk=pk, permission_code='reports.view', action='view')
        today = timezone.localdate()
        if not year or not month:
            try:
                year  = int(request.GET.get('year',  today.year))
                month = int(request.GET.get('month', today.month))
            except (ValueError, TypeError):
                year, month = today.year, today.month
        month = max(1, min(12, month))

        from apps.attendance import reporting_service
        data = reporting_service.get_monthly_report_data(
            year=year,
            month=month,
            employee_id=employee.id,
            allowed_employee_ids={employee.id}
        )

        emp_row = data['rows'][0] if data['rows'] else {
            'present': 0, 'absent': 0, 'on_leave': 0, 'late': 0,
            'field_visits': 0, 'total_hours': 0.0, 'att_pct': 0.0,
            'day_calcs': {},
        }

        from apps.attendance.schedule_utils import get_employee_weekly_working_days
        schedule = reporting_service.OptimizedSchedule(employee)
        working_day_set = get_employee_weekly_working_days(employee, schedule=schedule)

        cal_mod.setfirstweekday(cal_mod.SATURDAY)
        first_wd = cal_mod.firstweekday()
        weekday_headers = [
            {
                'label': cal_mod.day_abbr[(first_wd + idx) % 7],
                'is_working_day': cal_mod.day_name[(first_wd + idx) % 7].lower() in working_day_set,
            }
            for idx in range(7)
        ]
        working_day_labels = [
            cal_mod.day_name[idx].title()
            for idx in range(7)
            if cal_mod.day_name[idx].lower() in working_day_set
        ]
        off_day_labels = [
            cal_mod.day_name[idx].title()
            for idx in range(7)
            if cal_mod.day_name[idx].lower() not in working_day_set
        ]

        all_days = data['all_days']
        table_rows = []
        for d in all_days:
            dc = emp_row['day_calcs'].get(d)
            if not dc:
                continue
            ci = dc['check_in']
            fv = dc['field_visits']
            latest_co = dc.get('last_departure')
            is_early_co = bool(latest_co and calculate_early_checkout(latest_co, schedule, session_date=d))
            ot_min = dc['overtime_minutes']

            cis = dc.get('check_in_sessions', [])
            all_notes = [s.note.strip() for s in (cis or []) + (fv or []) if getattr(s, 'note', None) and s.note.strip()]
            seen_n = set()
            notes_str = " | ".join(n for n in all_notes if not (n in seen_n or seen_n.add(n)))
            is_incomplete = bool(dc.get('is_incomplete_total') or dc.get('is_open_session') or dc.get('needs_review') or dc.get('history_unavailable'))
            hrs_val = float(dc.get('total_hours') or 0.0)
            if is_incomplete:
                total_hours_str = f"{format_hours_minutes(hrs_val)} (Incomplete)" if hrs_val > 0 else "0.00h (Incomplete)"
            else:
                total_hours_str = format_hours_minutes(hrs_val) if hrs_val > 0 else ''

            table_rows.append({
                'date': d,
                'check_in': ci,
                'check_in_sessions': cis,
                'field_visits': fv,
                'field_visit_times': dc.get('field_visit_times', []),
                'field_visit_time_str': dc.get('field_visit_time_str', '—'),
                'first_arrival': dc.get('first_arrival'),
                'last_departure': dc.get('last_departure'),
                'is_open_session': dc.get('is_open_session', False),
                'is_missing_checkout': dc.get('is_missing_checkout', False),
                'is_incomplete_total': is_incomplete,
                'needs_review': dc.get('needs_review', False),
                'needs_time_review': dc.get('needs_time_review', False),
                'checkout_needs_review': dc.get('checkout_needs_review', False),
                'has_auto_closed_checkout': dc.get('has_auto_closed_checkout', False),
                'has_corrected_checkout': dc.get('has_corrected_checkout', False),
                'checkout_provenance': dc.get('checkout_provenance', 'none'),
                'has_leave_conflict': dc.get('has_leave_conflict', False),
                'check_in_time_str': dc.get('check_in_time_str', '—'),
                'check_out_time_str': dc.get('check_out_time_str', ''),
                'total_hours': hrs_val,
                'is_weekend': dc['is_holiday'],
                'is_late': dc['is_late'],
                'is_early_checkout': is_early_co,
                'status': dc['status'],
                'status_display': dc['status_display'],
                'overtime_minutes': ot_min,
                'overtime_str': format_minutes(ot_min) if ot_min > 0 else '',
                'total_hours_str': total_hours_str,
                'notes': notes_str,
            })

        early_checkouts = sum(1 for r in table_rows if r['is_early_checkout'])

        calendar_weeks = []
        for week in cal_mod.monthcalendar(year, month):
            week_row = []
            for idx, day_num in enumerate(week):
                if day_num == 0:
                    week_row.append(None)
                    continue
                d = dt_mod.date(year, month, day_num)
                dc = emp_row['day_calcs'].get(d)
                week_row.append({
                    'day': day_num,
                    'date': d,
                    'date_str': d.strftime('%Y-%m-%d'),
                    'check_in': dc['check_in'] if dc else None,
                    'has_fv': (dc['field_visit_count'] > 0) if dc else False,
                    'is_weekend': dc['is_holiday'] if dc else False,
                    'is_late': dc['is_late'] if dc else False,
                    'color': dc['calendar_color'] if dc else 'gray',
                })
            calendar_weeks.append(week_row)

        from apps.projects.models import Project
        connected_projects = Project.objects.filter(
            models.Q(project_managers=employee) |
            models.Q(site_engineers=employee) |
            models.Q(project_members=employee)
        ).distinct()

        completed_projects_count = connected_projects.filter(status='Completed').count()
        in_progress_projects_count = connected_projects.filter(status='In Progress').count()

        prev_y, prev_m = (year, month - 1) if month > 1 else (year - 1, 12)
        next_y, next_m = (year, month + 1) if month < 12 else (year + 1, 1)

        ot_display = data['employee_stats'].get(employee.id, {}).get('overtime_display', '-')

        return render(request, self.template_name, {
            'employee':        employee,
            'schedule':        schedule,
            'year': year, 'month': month,
            'month_name':      cal_mod.month_name[month],
            'weekday_headers': weekday_headers,
            'working_day_labels': working_day_labels,
            'off_day_labels':  off_day_labels,
            'calendar_weeks':  calendar_weeks,
            'present':         emp_row['present'],
            'absent':          emp_row['absent'],
            'on_leave':        emp_row['on_leave'],
            'late':            emp_row['late'],
            'early_checkouts': early_checkouts,
            'field_visits':    emp_row['field_visits'],
            'total_hours':     format_hours_minutes(emp_row['total_hours']),
            'overtime_hours':  ot_display,
            'att_pct':         emp_row['att_pct'],
            'table_rows':      table_rows,
            'connected_projects': connected_projects,
            'completed_projects_count': completed_projects_count,
            'in_progress_projects_count': in_progress_projects_count,
            'prev_m': prev_m, 'prev_y': prev_y,
            'next_m': next_m, 'next_y': next_y,
        })


class EmployeeDayDetailView(AdminRequiredMixin, View):
    required_permission = 'reports.view'
    action_type = 'view'
    def get(self, request, pk, date_str):
        employee = get_scoped_employee_or_404(request.user, pk=pk, permission_code='reports.view', action='view')
        try:
            day = datetime.strptime(date_str, '%Y-%m-%d').date()
        except ValueError:
            return HttpResponse('Invalid date', status=400)

        from apps.attendance.reporting_service import (
            format_bd_timestamp,
            get_daily_report_data,
        )
        data = get_daily_report_data(
            report_date=day,
            employee_id=employee.id,
            allowed_employee_ids={employee.id},
        )
        row = data['rows'][0] if data.get('rows') else {}
        day_calc = row.get('day_calc', {})
        ci_sessions = day_calc.get('check_in_sessions', [])
        fv_list = day_calc.get('field_visits', [])
        ci = ci_sessions[0] if ci_sessions else None

        resolutions = day_calc.get('session_resolutions', [])
        for idx, s in enumerate(ci_sessions):
            res = resolutions[idx] if idx < len(resolutions) else {}
            eff_co = res.get('effective_check_out_time')
            s.effective_check_out_time = eff_co
            s.checkout_provenance = res.get('provenance', 'open')
            s.formatted_in = format_bd_timestamp(s.check_in_time, with_seconds=True) if s.check_in_time else '—'
            s.formatted_out = format_bd_timestamp(eff_co, with_seconds=True) if eff_co else '—'
            locs = list(s.locations.all())
            s.ci_loc = next((l for l in locs if l.event == 'check_in'), None)
            s.co_loc = next((l for l in locs if l.event == 'check_out'), None)

        ci_loc = ci_sessions[0].ci_loc if ci_sessions else None
        last_co_session = max(
            (s for s in ci_sessions if s.effective_check_out_time is not None),
            key=lambda s: s.effective_check_out_time,
            default=None,
        )
        co_loc = last_co_session.co_loc if last_co_session else None

        for fv in fv_list:
            fv.formatted_time = format_bd_timestamp(fv.check_in_time, with_seconds=True) if getattr(fv, 'check_in_time', None) else '—'

        is_open_session = bool(day_calc.get('is_open_session', False))
        needs_review = bool(day_calc.get('needs_review', False))
        effective_total_hours = day_calc.get('total_hours', 0.0)
        ot_minutes = day_calc.get('overtime_minutes', 0)
        overtime_str = f"{ot_minutes // 60}h {ot_minutes % 60}m" if ot_minutes > 0 and not is_open_session else ""

        return render(request, 'admin_panel/reports/partials/day_detail.html', {
            'employee':                 employee,
            'day':                      day,
            'day_calc':                 day_calc,
            'check_in':                 ci,
            'check_in_sessions':        ci_sessions,
            'is_open_session':          is_open_session,
            'is_missing_checkout':      bool(day_calc.get('is_missing_checkout', False)),
            'is_incomplete_total':      bool(day_calc.get('is_incomplete_total', False)),
            'needs_review':             needs_review,
            'needs_time_review':        bool(day_calc.get('needs_time_review', False)),
            'time_check_sessions':      [s for s in (ci_sessions + fv_list) if getattr(s, 'needs_time_review', False)],
            'checkout_needs_review':    bool(day_calc.get('checkout_needs_review', False)),
            'has_auto_closed_checkout': bool(day_calc.get('has_auto_closed_checkout', False)),
            'has_corrected_checkout':   bool(day_calc.get('has_corrected_checkout', False)),
            'checkout_provenance':      day_calc.get('checkout_provenance', 'none'),
            'checkout_provenance_display': day_calc.get('checkout_provenance_display', '—'),
            'checkout_approval_ref':    day_calc.get('checkout_approval_ref', ''),
            'status':                   day_calc.get('status', ''),
            'status_display':           day_calc.get('status_display', '—'),
            'check_in_time_str':        day_calc.get('check_in_time_str', '—'),
            'check_out_time_str':       day_calc.get('check_out_time_str') or '—',
            'effective_total_hours':    effective_total_hours,
            'overtime_str':             overtime_str,
            'ci_loc':                   ci_loc,
            'co_loc':                   co_loc,
            'field_visits':             fv_list,
            'field_visit_times':        day_calc.get('field_visit_times', []),
            'field_visit_time_str':     day_calc.get('field_visit_time_str', '—'),
        })


# ─────────────────────────────────────────────────────────────────
# LEAVE REPORT VIEWS & EXPORTS
# ─────────────────────────────────────────────────────────────────

class LeaveMonthlyReportView(AdminRequiredMixin, View):
    required_permission = 'reports.view'
    action_type = 'view'
    template_name = 'admin_panel/reports/leave_monthly.html'

    def get(self, request):
        from apps.leave.models import LeaveRequest, LeaveType, LeaveBalance
        from apps.leave.views import get_scoped_employee_queryset, get_scoped_leave_requests, get_effective_leave_scope
        from apps.accounts.rbac_models import DataScope
        import datetime as dt_mod

        today = timezone.localdate()
        try:
            year = int(request.GET.get('year', today.year))
            month = int(request.GET.get('month', today.month))
        except (ValueError, TypeError):
            year, month = today.year, today.month
        month = max(1, min(12, month))

        emp_id = request.GET.get('employee', '')
        branch_id = request.GET.get('branch', '')

        _, last_day = cal_mod.monthrange(year, month)
        month_start = dt_mod.date(year, month, 1)
        month_end = dt_mod.date(year, month, last_day)

        base_employees = get_scoped_employee_queryset(request.user, permission_code='reports.view')
        scope = get_effective_leave_scope(request.user, permission_code='reports.view')
        is_global = request.user.is_superuser or scope in (DataScope.GLOBAL, DataScope.COMPANY)

        employees = (
            base_employees.filter(is_active=True)
            .select_related('branch').order_by('full_name')
        )
        if emp_id:
            employees = employees.filter(id=emp_id)
        if is_global and branch_id:
            employees = filter_employees_by_canonical_branch(employees, branch_id)

        leave_types = list(LeaveType.objects.all().order_by('name'))

        leave_requests_qs = get_scoped_leave_requests(request.user, permission_code='reports.view').filter(
            start_date__lte=month_end,
            end_date__gte=month_start
        ).select_related('employee', 'leave_type')

        if emp_id:
            leave_requests_qs = leave_requests_qs.filter(employee_id=emp_id)
        if is_global and branch_id:
            leave_requests_qs = filter_employees_by_canonical_branch(leave_requests_qs, branch_id, prefix='employee__')

        leave_requests = list(leave_requests_qs)

        emp_ids = [e.id for e in employees]
        balances_qs = LeaveBalance.objects.filter(employee_id__in=emp_ids, year=year).select_related('leave_type')
        balances_map = defaultdict(dict)
        for b in balances_qs:
            balances_map[b.employee_id][b.leave_type_id] = b

        rows = []
        total_approved_days = 0
        total_pending_requests = 0

        for emp in employees:
            emp_reqs = [r for r in leave_requests if r.employee_id == emp.id]
            approved_reqs = [r for r in emp_reqs if r.status == 'approved']
            pending_reqs = [r for r in emp_reqs if r.status in ['pending', 'manager_approved']]

            type_days = {}
            emp_approved_days = 0
            for lt in leave_types:
                type_approved = [r for r in approved_reqs if r.leave_type_id == lt.id]
                days_taken = 0
                for r in type_approved:
                    s_date = max(r.start_date, month_start)
                    e_date = min(r.end_date, month_end)
                    days_taken += (e_date - s_date).days + 1
                type_days[lt.id] = days_taken
                emp_approved_days += days_taken

            emp_balances = []
            for lt in leave_types:
                bal_obj = balances_map[emp.id].get(lt.id)
                rem = bal_obj.remaining_days if bal_obj else lt.default_days_per_year
                tot = bal_obj.total_days if bal_obj else lt.default_days_per_year
                emp_balances.append({
                    'leave_type': lt,
                    'remaining': rem,
                    'total': tot
                })

            rows.append({
                'employee': emp,
                'type_days': type_days,
                'total_approved_days': emp_approved_days,
                'pending_count': len(pending_reqs),
                'approved_count': len(approved_reqs),
                'total_requests': len(emp_reqs),
                'balances': emp_balances
            })

            total_approved_days += emp_approved_days
            total_pending_requests += len(pending_reqs)

        prev_y, prev_m = (year, month - 1) if month > 1 else (year - 1, 12)
        next_y, next_m = (year, month + 1) if month < 12 else (year + 1, 1)

        from django.core.paginator import Paginator
        page = request.GET.get('page', 1)
        paginator = Paginator(rows, 30)
        page_obj = paginator.get_page(page)

        return render(request, self.template_name, {
            'year': year,
            'month': month,
            'month_name': cal_mod.month_name[month],
            'month_start': month_start,
            'month_end': month_end,
            'page_obj': page_obj,
            'rows': page_obj.object_list,
            'leave_types': leave_types,
            'total_approved_days': total_approved_days,
            'total_pending_requests': total_pending_requests,
            'employees': base_employees.filter(is_active=True).order_by('full_name'),
            'branches': Branch.objects.all() if is_global else (Branch.objects.filter(pk=request.user.employee_profile.branch_id) if hasattr(request.user, 'employee_profile') and request.user.employee_profile and request.user.employee_profile.branch_id else Branch.objects.none()),
            'selected_employee': emp_id,
            'selected_branch': branch_id,
            'prev_m': prev_m, 'prev_y': prev_y,
            'next_m': next_m, 'next_y': next_y,
        })


class LeaveEmployeeReportView(AdminRequiredMixin, View):
    required_permission = 'reports.view'
    action_type = 'view'
    template_name = 'admin_panel/reports/leave_employee.html'

    def get(self, request, pk, year=None, month=None):
        from apps.leave.models import LeaveRequest, LeaveType, LeaveBalance
        from apps.leave.views import get_scoped_employee_queryset, get_scoped_leave_requests
        from django.core.exceptions import PermissionDenied
        from django.http import Http404
        import datetime as dt_mod

        scoped_emps = get_scoped_employee_queryset(request.user, permission_code='reports.view')
        employee = scoped_emps.select_related('branch', 'user').filter(pk=pk).first()
        if not employee:
            if EmployeeProfile.objects.filter(pk=pk).exists():
                raise PermissionDenied("You do not have permission to view this employee's leave report.")
            raise Http404("Employee profile not found.")

        today = timezone.localdate()

        if not year or not month:
            try:
                year = int(request.GET.get('year', today.year))
                month = int(request.GET.get('month', today.month))
            except (ValueError, TypeError):
                year, month = today.year, today.month
        month = max(1, min(12, month))

        _, last_day = cal_mod.monthrange(year, month)
        month_start = dt_mod.date(year, month, 1)
        month_end = dt_mod.date(year, month, last_day)

        requests_qs = get_scoped_leave_requests(request.user, permission_code='reports.view').filter(
            employee=employee
        ).select_related('leave_type', 'reviewed_by').order_by('-start_date')

        month_requests = requests_qs.filter(
            start_date__lte=month_end,
            end_date__gte=month_start
        )

        leave_types = list(LeaveType.objects.all().order_by('name'))
        balances_qs = LeaveBalance.objects.filter(employee=employee, year=year).select_related('leave_type')
        balances_dict = {b.leave_type_id: b for b in balances_qs}

        leave_balances = []
        for lt in leave_types:
            bal = balances_dict.get(lt.id)
            total = bal.total_days if bal else lt.default_days_per_year
            used = bal.used_days if bal else 0
            rem = bal.remaining_days if bal else lt.default_days_per_year
            leave_balances.append({
                'leave_type': lt,
                'total_days': total,
                'used_days': used,
                'remaining_days': rem,
            })

        approved_count = requests_qs.filter(status='approved').count()
        pending_count = requests_qs.filter(status__in=['pending', 'manager_approved']).count()
        total_approved_days = sum(r.number_of_days for r in requests_qs.filter(status='approved'))

        prev_y, prev_m = (year, month - 1) if month > 1 else (year - 1, 12)
        next_y, next_m = (year, month + 1) if month < 12 else (year + 1, 1)

        return render(request, self.template_name, {
            'employee': employee,
            'year': year,
            'month': month,
            'month_name': cal_mod.month_name[month],
            'leave_requests': list(requests_qs[:50]),
            'month_requests': list(month_requests),
            'leave_balances': leave_balances,
            'approved_count': approved_count,
            'pending_count': pending_count,
            'total_approved_days': total_approved_days,
            'employees': scoped_emps.filter(is_active=True).order_by('full_name'),
            'prev_m': prev_m, 'prev_y': prev_y,
            'next_m': next_m, 'next_y': next_y,
        })


def _build_leave_holiday_context(leave_reqs, employees=None, d_from=None, d_to=None):
    """Preload Holiday sets and OptimizedSchedule instances for leave export calculations."""
    from apps.attendance.models import AttendancePolicy
    from apps.attendance.reporting_service import OptimizedSchedule
    from apps.branches.models import Holiday

    emp_map = {}
    for emp in (employees or []):
        emp_map[emp.id] = emp
    for req in leave_reqs:
        if req.employee_id not in emp_map and req.employee:
            emp_map[req.employee_id] = req.employee

    min_date = d_from
    max_date = d_to
    for req in leave_reqs:
        s_d = max(req.start_date, d_from) if d_from else req.start_date
        e_d = min(req.end_date, d_to) if d_to else req.end_date
        if min_date is None or s_d < min_date:
            min_date = s_d
        if max_date is None or e_d > max_date:
            max_date = e_d

    branch_holidays = defaultdict(set)
    global_holidays = set()
    if min_date and max_date and min_date <= max_date:
        for h in Holiday.objects.filter(date__gte=min_date, date__lte=max_date):
            if h.branch_id:
                branch_holidays[h.branch_id].add(h.date)
            else:
                global_holidays.add(h.date)

    policies = list(AttendancePolicy.objects.all())
    policies_by_branch = {p.branch_id: p for p in policies if p.branch_id is not None}
    global_policy = next((p for p in policies if p.branch_id is None), None)
    schedule_map = {
        eid: OptimizedSchedule(emp, policies_by_branch, global_policy)
        for eid, emp in emp_map.items()
    }
    return branch_holidays, global_holidays, schedule_map


class ExportLeaveReportCSVView(AdminRequiredMixin, View):
    required_permission = 'reports.export'
    action_type = 'export'
    def get(self, request):
        from apps.leave.models import LeaveRequest
        from apps.leave.views import get_scoped_leave_requests, get_effective_leave_scope
        from apps.accounts.rbac_models import DataScope
        from datetime import datetime, timedelta
        from django.db.models import Q
        from apps.branches.models import Holiday

        date_from = request.GET.get('date_from')
        date_to = request.GET.get('date_to')
        emp_id = request.GET.get('employee')
        branch_id = request.GET.get('branch')
        status = request.GET.get('status')
        leave_type_id = request.GET.get('leave_type')

        scope = get_effective_leave_scope(request.user, permission_code='reports.export')
        is_global = request.user.is_superuser or scope in (DataScope.GLOBAL, DataScope.COMPANY)

        qs = get_scoped_leave_requests(request.user, permission_code='reports.export').select_related(
            'employee', 'employee__branch', 'employee__branch__schedule', 'employee__master_employee__branch__schedule', 'leave_type', 'reviewed_by'
        ).order_by('-start_date')

        if date_from:
            qs = qs.filter(end_date__gte=date_from)
        if date_to:
            qs = qs.filter(start_date__lte=date_to)
        if emp_id:
            qs = qs.filter(employee_id=emp_id)
        if is_global and branch_id:
            qs = filter_employees_by_canonical_branch(qs, branch_id, prefix='employee__')
        if status:
            qs = qs.filter(status=status)
        if leave_type_id:
            qs = qs.filter(leave_type_id=leave_type_id)

        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = f'attachment; filename="leave_report_{timezone.localdate()}.csv"'

        writer = csv_writer(response)
        writer.writerow([
            'SN', 'Employee', 'Employee ID', 'Branch', 'Leave Type',
            'Start Date', 'End Date', 'Days', 'Status', 'Reason', 'Reviewed By'
        ])

        # Clamping and parsing helper
        d_from = None
        d_to = None
        if date_from:
            try:
                d_from = datetime.strptime(date_from, '%Y-%m-%d').date()
            except ValueError:
                pass
        if date_to:
            try:
                d_to = datetime.strptime(date_to, '%Y-%m-%d').date()
            except ValueError:
                pass

        leave_reqs = list(qs)
        branch_holidays, global_holidays, schedule_map = _build_leave_holiday_context(
            leave_reqs, d_from=d_from, d_to=d_to
        )
        from apps.attendance.schedule_utils import count_employee_working_days

        for idx, req in enumerate(leave_reqs, 1):
            rev_by = req.reviewed_by.get_full_name() or req.reviewed_by.email if req.reviewed_by else '—'
            branch = req.employee.branch.name if req.employee.branch else '—'

            # Clamp dates to selected range
            s_date = max(req.start_date, d_from) if d_from else req.start_date
            e_date = min(req.end_date, d_to) if d_to else req.end_date

            days_count = count_employee_working_days(
                req.employee,
                s_date,
                e_date,
                schedule=schedule_map.get(req.employee_id),
                branch_holidays=branch_holidays,
                global_holidays=global_holidays,
            )

            writer.writerow([
                idx,
                req.employee.full_name,
                req.employee.employee_id,
                branch,
                req.leave_type.name,
                req.start_date,
                req.end_date,
                days_count,
                req.get_status_display(),
                req.reason or '',
                rev_by
            ])
        return response


class ExportLeaveReportPDFView(AdminRequiredMixin, View):
    required_permission = 'reports.export'
    action_type = 'export'
    def get(self, request):
        from apps.leave.models import LeaveRequest
        from apps.leave.views import get_scoped_leave_requests, get_effective_leave_scope
        from apps.accounts.rbac_models import DataScope
        from datetime import datetime, timedelta
        from django.db.models import Q
        from apps.branches.models import Holiday

        date_from = request.GET.get('date_from')
        date_to = request.GET.get('date_to')
        emp_id = request.GET.get('employee')
        branch_id = request.GET.get('branch')
        status = request.GET.get('status')
        leave_type_id = request.GET.get('leave_type')

        scope = get_effective_leave_scope(request.user, permission_code='reports.export')
        is_global = request.user.is_superuser or scope in (DataScope.GLOBAL, DataScope.COMPANY)

        qs = get_scoped_leave_requests(request.user, permission_code='reports.export').select_related(
            'employee', 'employee__branch', 'employee__branch__schedule', 'employee__master_employee__branch__schedule', 'leave_type'
        ).order_by('-start_date')

        if date_from:
            qs = qs.filter(end_date__gte=date_from)
        if date_to:
            qs = qs.filter(start_date__lte=date_to)
        if emp_id:
            qs = qs.filter(employee_id=emp_id)
        if is_global and branch_id:
            qs = filter_employees_by_canonical_branch(qs, branch_id, prefix='employee__')
        if status:
            qs = qs.filter(status=status)
        if leave_type_id:
            qs = qs.filter(leave_type_id=leave_type_id)

        response = HttpResponse(content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="leave_report_{timezone.localdate()}.pdf"'

        doc = SimpleDocTemplate(
            response, pagesize=A4, rightMargin=30, leftMargin=30, topMargin=30, bottomMargin=30
        )
        styles = getSampleStyleSheet()
        elements = []

        elements.append(Paragraph('FieldTrack — Leave Management Report', styles['Title']))
        elements.append(Paragraph(
            f'Generated: {timezone.localtime(timezone.now()).strftime("%d %b %Y, %I:%M %p")}',
            styles['Normal']
        ))
        elements.append(Spacer(1, 14))

        header = ['SN', 'Employee', 'Emp ID', 'Leave Type', 'Start Date', 'End Date', 'Days', 'Status']
        data = [header]

        # Clamping and parsing helper
        d_from = None
        d_to = None
        if date_from:
            try:
                d_from = datetime.strptime(date_from, '%Y-%m-%d').date()
            except ValueError:
                pass
        if date_to:
            try:
                d_to = datetime.strptime(date_to, '%Y-%m-%d').date()
            except ValueError:
                pass

        leave_reqs = list(qs)
        branch_holidays, global_holidays, schedule_map = _build_leave_holiday_context(
            leave_reqs, d_from=d_from, d_to=d_to
        )
        from apps.attendance.schedule_utils import count_employee_working_days

        for idx, req in enumerate(leave_reqs, 1):
            s_date = max(req.start_date, d_from) if d_from else req.start_date
            e_date = min(req.end_date, d_to) if d_to else req.end_date

            days_count = count_employee_working_days(
                req.employee,
                s_date,
                e_date,
                schedule=schedule_map.get(req.employee_id),
                branch_holidays=branch_holidays,
                global_holidays=global_holidays,
            )

            data.append([
                str(idx),
                req.employee.full_name,
                req.employee.employee_id,
                req.leave_type.name,
                str(req.start_date),
                str(req.end_date),
                str(days_count),
                req.get_status_display(),
            ])

        table = Table(data, colWidths=[25, 110, 55, 80, 65, 65, 35, 65], repeatRows=1)
        table.setStyle(TableStyle([
            ('BACKGROUND', (0, 0), (-1, 0), colors.HexColor('#4F46E5')),
            ('TEXTCOLOR', (0, 0), (-1, 0), colors.white),
            ('FONTNAME', (0, 0), (-1, 0), 'Helvetica-Bold'),
            ('FONTSIZE', (0, 0), (-1, 0), 9),
            ('ALIGN', (0, 0), (-1, 0), 'CENTER'),
            ('TOPPADDING', (0, 0), (-1, 0), 7),
            ('BOTTOMPADDING', (0, 0), (-1, 0), 7),
            ('FONTNAME', (0, 1), (-1, -1), 'Helvetica'),
            ('FONTSIZE', (0, 1), (-1, -1), 8),
            ('ALIGN', (0, 1), (-1, -1), 'CENTER'),
            ('VALIGN', (0, 0), (-1, -1), 'MIDDLE'),
            ('TOPPADDING', (0, 1), (-1, -1), 5),
            ('BOTTOMPADDING', (0, 1), (-1, -1), 5),
            ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#F9FAFB')]),
            ('GRID', (0, 0), (-1, -1), 0.4, colors.HexColor('#E5E7EB')),
            ('BOX', (0, 0), (-1, -1), 0.8, colors.HexColor('#D1D5DB')),
        ]))
        elements.append(table)
        doc.build(elements)
        return response


def export_leave_monthly_xlsx(request):
    from apps.accounts.engine import PermissionEngine
    eval_res = PermissionEngine.evaluate(request.user, 'reports.export', action_type='export')
    if not eval_res.allowed and not request.user.is_superuser:
        return HttpResponseForbidden("Access Denied")

    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment
    from apps.leave.models import LeaveRequest, LeaveType
    import datetime as dt_mod

    today = timezone.localdate()
    try:
        year = int(request.GET.get('year', today.year))
        month = int(request.GET.get('month', today.month))
    except (ValueError, TypeError):
        year, month = today.year, today.month

    emp_id = request.GET.get('employee', '')
    branch_id = request.GET.get('branch', '')

    _, last_day = cal_mod.monthrange(year, month)
    month_start = dt_mod.date(year, month, 1)
    month_end = dt_mod.date(year, month, last_day)

    from apps.leave.views import get_scoped_employee_queryset, get_scoped_leave_requests, get_effective_leave_scope
    from apps.accounts.rbac_models import DataScope

    scope = get_effective_leave_scope(request.user, permission_code='reports.export')
    is_global = request.user.is_superuser or scope in (DataScope.GLOBAL, DataScope.COMPANY)

    base_employees = get_scoped_employee_queryset(request.user, permission_code='reports.export').filter(
        is_active=True
    ).select_related('branch__schedule', 'master_employee__branch__schedule').order_by('full_name')
    employees = base_employees
    if emp_id:
        employees = employees.filter(id=emp_id)
    if is_global and branch_id:
        employees = filter_employees_by_canonical_branch(employees, branch_id)
    employees_list = list(employees)

    leave_types = list(LeaveType.objects.all().order_by('name'))
    base_leave_requests = get_scoped_leave_requests(request.user, permission_code='reports.export').filter(
        start_date__lte=month_end, end_date__gte=month_start
    ).select_related('employee', 'employee__branch', 'employee__branch__schedule', 'employee__master_employee__branch__schedule', 'leave_type')
    leave_requests = list(base_leave_requests)

    branch_holidays, global_holidays, schedule_map = _build_leave_holiday_context(
        leave_requests, employees=employees_list, d_from=month_start, d_to=month_end
    )
    from apps.attendance.schedule_utils import count_employee_working_days

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = f"Leave_{year}_{month:02d}"

    ws.merge_cells('A1:H1')
    ws['A1'] = f"FieldTrack Monthly Leave Summary — {cal_mod.month_name[month]} {year}"
    ws['A1'].font = Font(name='Calibri', size=14, bold=True, color='1F2937')

    headers = ['SN', 'Employee Name', 'Emp ID', 'Branch'] + [lt.name for lt in leave_types] + ['Approved Days', 'Pending Requests']
    ws.append([])
    ws.append(headers)

    header_row_idx = 3
    for col_num in range(1, len(headers) + 1):
        cell = ws.cell(row=header_row_idx, column=col_num)
        cell.font = Font(name='Calibri', size=10, bold=True, color='FFFFFF')
        cell.fill = PatternFill(start_color='4F46E5', end_color='4F46E5', fill_type='solid')
        cell.alignment = Alignment(horizontal='center', vertical='center')

    for idx, emp in enumerate(employees_list, 1):
        emp_reqs = [r for r in leave_requests if r.employee_id == emp.id]
        approved_reqs = [r for r in emp_reqs if r.status == 'approved']
        pending_reqs = [r for r in emp_reqs if r.status in ['pending', 'manager_approved']]
        emp_sched = schedule_map.get(emp.id)

        row_data = [idx, emp.full_name, emp.employee_id, emp.branch.name if emp.branch else '—']
        emp_approved_days = 0
        for lt in leave_types:
            type_reqs = [r for r in approved_reqs if r.leave_type_id == lt.id]
            days = sum(
                count_employee_working_days(
                    emp,
                    max(r.start_date, month_start),
                    min(r.end_date, month_end),
                    schedule=emp_sched,
                    branch_holidays=branch_holidays,
                    global_holidays=global_holidays,
                )
                for r in type_reqs
            )
            row_data.append(days)
            emp_approved_days += days

        row_data.append(emp_approved_days)
        row_data.append(len(pending_reqs))
        ws.append(row_data)

    response = HttpResponse(
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = f'attachment; filename="monthly_leave_report_{year}_{month:02d}.xlsx"'
    save_workbook(wb, response)
    return response


class ExportReportCSVView(AdminRequiredMixin, View):
    required_permission = 'reports.export'
    action_type = 'export'
    def get(self, request):
        eval_export = PermissionEngine.evaluate(request.user, 'reports.export', action_type='export')
        if not (request.user.is_superuser or request.user.role in ('admin', 'system_owner', 'super_admin') or eval_export.allowed):
            raise PermissionDenied("You do not have permission to export reports.")

        date_single = request.GET.get('date')
        date_from = request.GET.get('date_from') or date_single
        date_to = request.GET.get('date_to') or date_single
        emp_id = request.GET.get('employee')
        branch_id = request.GET.get('branch')
        att_type = request.GET.get('type') or request.GET.get('attendance_type')
        status = request.GET.get('status')

        today = timezone.localdate()
        try:
            date_from_obj = datetime.strptime(date_from, '%Y-%m-%d').date() if date_from else today
        except (ValueError, TypeError):
            date_from_obj = today
        try:
            date_to_obj = datetime.strptime(date_to, '%Y-%m-%d').date() if date_to else date_from_obj
        except (ValueError, TypeError):
            date_to_obj = date_from_obj

        scoped_employees = get_historical_scoped_employee_queryset(
            request.user, start_date=date_from_obj, end_date=date_to_obj, permission_code='reports.export', action='export'
        )

        from apps.attendance import reporting_service
        data = reporting_service.get_daily_report_data(
            start_date=date_from_obj,
            end_date=date_to_obj,
            employee_id=emp_id or None,
            branch_id=branch_id or None,
            employee_queryset=scoped_employees,
            status=status or None,
            attendance_type=att_type or None,
        )
        records = data['rows']

        response = HttpResponse(content_type='text/csv')
        response['Content-Disposition'] = (
            f'attachment; filename="attendance_report_{date_from_obj}.csv"'
        )
        writer = csv_writer(response)
        writer.writerow([
            'SN', 'Employee', 'Employee ID', 'Date',
            'Check-in', 'Check-out', 'Hours',
            'Type', 'Status', 'Location', 'Notes',
        ])
        for idx, r in enumerate(records, 1):
            ci = r['check_in']
            cis = r['check_in_sessions']
            fvs = r['field_visits']

            if cis and fvs:
                type_display = 'Check In / Field Visit'
            elif cis:
                type_display = ci.get_type_display() if hasattr(ci, 'get_type_display') else 'Check In'
            elif fvs:
                type_display = 'Field Visit'
            elif r['status'] == 'on_leave':
                type_display = 'Leave'
            elif r['status'] == 'holiday':
                type_display = 'Holiday'
            else:
                type_display = '—'

            loc_str = r['location'].address if r['location'] and hasattr(r['location'], 'address') else ''
            notes = r['notes'] or ''
            fv_time_str = r.get('field_visit_time_str', '—')
            if fvs and fv_time_str and fv_time_str != '—':
                fv_note = f"Field Visit: {fv_time_str}"
                notes = f"{fv_note} | {notes}" if notes else fv_note

            in_val = r['check_in_time_str'] if (r.get('check_in_time') and r.get('check_in_time_str')) else '—'
            out_val = '—' if (r.get('is_open_session') or not r.get('check_out_time')) else (
                r['check_out_time_str'] or '—'
            )
            hrs = float(r.get('total_hours') or 0.0)
            is_incomplete = bool(r.get('is_incomplete_total') or r.get('is_open_session') or r.get('needs_review') or r.get('history_unavailable'))
            if is_incomplete:
                hrs_val = f"{hrs:.2f} (Incomplete)"
            else:
                hrs_val = f"{hrs:.2f}" if hrs > 0 else '0.00'

            writer.writerow([
                idx,
                r['employee'].full_name,
                r['employee'].employee_id,
                r['date'],
                in_val,
                out_val,
                hrs_val,
                type_display,
                r['status_display'],
                loc_str,
                notes,
            ])
        return response


class ExportReportPDFView(AdminRequiredMixin, View):
    required_permission = 'reports.export'
    action_type = 'export'
    def get(self, request):
        eval_export = PermissionEngine.evaluate(request.user, 'reports.export', action_type='export')
        if not (request.user.is_superuser or request.user.role in ('admin', 'system_owner', 'super_admin') or eval_export.allowed):
            raise PermissionDenied("You do not have permission to export reports.")

        with _bounded_heavy_export() as admitted:
            if not admitted:
                return _export_busy_response()
            return self._get_impl(request)

    def _get_impl(self, request):

        # ── Filter (same logic as CSV export) ──────────────────────────
        date_single = request.GET.get('date')
        date_from = request.GET.get('date_from') or date_single
        date_to = request.GET.get('date_to') or date_single
        emp_id = request.GET.get('employee')
        branch_id = request.GET.get('branch')
        att_type = request.GET.get('type') or request.GET.get('attendance_type')
        status = request.GET.get('status')

        today = timezone.localdate()
        try:
            date_from_obj = datetime.strptime(date_from, '%Y-%m-%d').date() if date_from else today
        except (ValueError, TypeError):
            date_from_obj = today
        try:
            date_to_obj = datetime.strptime(date_to, '%Y-%m-%d').date() if date_to else date_from_obj
        except (ValueError, TypeError):
            date_to_obj = date_from_obj

        scoped_employees = get_historical_scoped_employee_queryset(
            request.user, start_date=date_from_obj, end_date=date_to_obj, permission_code='reports.export', action='export'
        )

        from apps.attendance import reporting_service
        data = reporting_service.get_daily_report_data(
            start_date=date_from_obj,
            end_date=date_to_obj,
            employee_id=emp_id or None,
            branch_id=branch_id or None,
            employee_queryset=scoped_employees,
            status=status or None,
            attendance_type=att_type or None,
        )
        records = data['rows']

        filters = {
            'branch_name': (Branch.objects.filter(id=branch_id).values_list('name', flat=True).first() if branch_id else 'All Branches'),
            'department_name': 'All Departments',
            'status': status or 'All Statuses',
            'attendance_type': att_type or 'All Types',
        }

        from apps.attendance.pdf_export import render_daily_attendance_pdf
        pdf_bytes = render_daily_attendance_pdf(data, filters=filters, user=request.user)

        response = HttpResponse(pdf_bytes, content_type='application/pdf')
        response['Content-Disposition'] = (
            f'attachment; filename="attendance_report_{date_from_obj}.pdf"'
        )
        response['Cache-Control'] = 'private, no-store'
        return response


class ExportReportExcelView(AdminRequiredMixin, View):
    required_permission = 'reports.export'
    action_type = 'export'
    def get(self, request):
        eval_export = PermissionEngine.evaluate(request.user, 'reports.export', action_type='export')
        if not (request.user.is_superuser or request.user.role in ('admin', 'system_owner', 'super_admin') or eval_export.allowed):
            raise PermissionDenied("You do not have permission to export reports.")

        with _bounded_heavy_export() as admitted:
            if not admitted:
                return _export_busy_response()
            return self._get_impl(request)

    def _get_impl(self, request):

        date_single = request.GET.get('date')
        date_from = request.GET.get('date_from') or date_single
        date_to = request.GET.get('date_to') or date_single
        emp_id = request.GET.get('employee')
        branch_id = request.GET.get('branch')
        att_type = request.GET.get('type') or request.GET.get('attendance_type')
        status = request.GET.get('status')

        today = timezone.localdate()
        try:
            date_from_obj = datetime.strptime(date_from, '%Y-%m-%d').date() if date_from else today
        except (ValueError, TypeError):
            date_from_obj = today
        try:
            date_to_obj = datetime.strptime(date_to, '%Y-%m-%d').date() if date_to else date_from_obj
        except (ValueError, TypeError):
            date_to_obj = date_from_obj

        scoped_employees = get_historical_scoped_employee_queryset(
            request.user, start_date=date_from_obj, end_date=date_to_obj, permission_code='reports.export', action='export'
        )

        from apps.attendance import reporting_service
        from apps.attendance.pdf_export import format_time_with_seconds, get_employee_department_name, BD_TZ

        data = reporting_service.get_daily_report_data(
            start_date=date_from_obj,
            end_date=date_to_obj,
            employee_id=emp_id or None,
            branch_id=branch_id or None,
            employee_queryset=scoped_employees,
            status=status or None,
            attendance_type=att_type or None,
        )
        records = data['rows']

        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
        from openpyxl.utils import get_column_letter

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Daily Attendance"
        ws.views.sheetView[0].showGridLines = True

        title_font = Font(name="Calibri", size=14, bold=True, color="1E293B")
        subtitle_font = Font(name="Calibri", size=10, italic=True, color="64748B")
        header_font = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
        regular_font = Font(name="Calibri", size=9)
        center_align = Alignment(horizontal="center", vertical="center")
        left_align = Alignment(horizontal="left", vertical="center")
        right_align = Alignment(horizontal="right", vertical="center")
        header_fill = PatternFill(start_color="1F4E79", end_color="1F4E79", fill_type="solid")
        thin_side = Side(style='thin', color='E5E7EB')
        thin_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

        ws.merge_cells('A1:J1')
        ws['A1'] = "FieldTrack — Daily Attendance Report"
        ws['A1'].font = title_font
        ws['A1'].alignment = left_align

        ws.merge_cells('A2:J2')
        filter_str = f"Date: {date_from_obj}" if date_from_obj == date_to_obj else f"Date: {date_from_obj} to {date_to_obj}"
        ws['A2'] = f"Generated: {timezone.localtime(timezone.now(), BD_TZ).strftime('%d %B %Y, %I:%M:%S %p')} | Timezone: Asia/Dhaka | {filter_str}"
        ws['A2'].font = subtitle_font
        ws['A2'].alignment = left_align

        headers = [
            'SN', 'Employee + Department', 'Employee ID', 'Date',
            'In', 'Out', 'Hours',
            'Type', 'Status', 'Remarks'
        ]
        ws.row_dimensions[4].height = 24
        for col_num, header_title in enumerate(headers, 1):
            cell = ws.cell(row=4, column=col_num, value=header_title)
            cell.fill = header_fill
            cell.font = header_font
            cell.alignment = center_align if col_num not in (2, 10) else left_align
            cell.border = thin_border

        row_idx = 5
        for idx, r in enumerate(records, 1):
            emp = r['employee']
            ci = r['check_in']
            cis = r['check_in_sessions'] or []
            fvs = r['field_visits'] or []

            # Authoritative office In/Out only (never mix field-visit timestamps or recompute raw checkouts)
            earliest_ci = r.get('check_in_time') or r.get('first_arrival')
            has_open_session = bool(r.get('is_open_session'))
            latest_co = None if has_open_session else r.get('check_out_time')
            is_incomplete = bool(r.get('is_incomplete_total') or has_open_session or r.get('needs_review') or r.get('history_unavailable'))

            if cis and fvs:
                type_display = 'Check In / Field Visit'
            elif len(cis) > 1:
                type_display = f"Check In ({len(cis)} Sessions)"
            elif cis:
                type_display = ci.get_type_display() if hasattr(ci, 'get_type_display') else 'Check In'
            elif fvs:
                type_display = 'Field Visit'
            elif r['status'] == 'on_leave':
                type_display = 'Leave'
            elif r['status'] == 'holiday':
                type_display = 'Holiday'
            else:
                type_display = '—'

            # In/Out: verified office timestamps or '—' only
            in_str = format_time_with_seconds(earliest_ci) if earliest_ci else '—'
            out_str = format_time_with_seconds(latest_co) if (latest_co and not has_open_session) else '—'

            hrs = float(r.get('total_hours') or 0.0)
            if is_incomplete:
                hrs_str = f"{hrs:.2f}h (Incomplete)"
            else:
                hrs_str = f"{hrs:.2f}h" if hrs > 0 else "0.00h"

            dept_name = get_employee_department_name(emp)
            emp_display = f"{emp.full_name} ({dept_name})" if dept_name else emp.full_name

            raw_notes = (r.get('notes') or '').strip()
            fv_times = [
                format_time_with_seconds(fv.check_in_time)
                for fv in fvs
                if fv and getattr(fv, 'check_in_time', None)
            ]
            fv_label = f"Field Visit: {', '.join(fv_times)}" if fv_times else ''
            loc_str = r['location'].address.strip() if r.get('location') and hasattr(r['location'], 'address') and r['location'].address else ''
            full_remarks = raw_notes
            if fv_label:
                full_remarks = f"{fv_label} | {full_remarks}" if full_remarks else fv_label
            if loc_str and loc_str not in full_remarks:
                full_remarks = f"{full_remarks} ({loc_str})" if full_remarks else loc_str

            ws.row_dimensions[row_idx].height = 20
            row_vals = [
                (idx, center_align),
                (emp_display, left_align),
                (emp.employee_id or '—', center_align),
                (str(r['date']), center_align),
                (in_str, center_align),
                (out_str, center_align),
                (hrs_str, right_align),
                (type_display, center_align),
                (r['status_display'], center_align),
                (full_remarks or '—', left_align),
            ]
            for col_num, (val, align) in enumerate(row_vals, 1):
                cell = ws.cell(row=row_idx, column=col_num, value=val)
                cell.font = regular_font
                cell.alignment = align
                cell.border = thin_border

            row_idx += 1

        for col in ws.columns:
            max_len = 0
            col_letter = get_column_letter(col[0].column)
            for cell in col:
                if cell.row < 4:
                    continue
                val_str = str(cell.value or '')
                if len(val_str) > max_len:
                    max_len = len(val_str)
            ws.column_dimensions[col_letter].width = max(max_len + 4, 11)

        response = HttpResponse(
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )
        response['Content-Disposition'] = (
            f'attachment; filename="attendance_report_{date_from_obj}.xlsx"'
        )
        save_workbook(wb, response)
        return response


# ─────────────────────────────────────────────────────────────────
# SCHEDULE SETTINGS
# ─────────────────────────────────────────────────────────────────
class OfficeScheduleView(AdminRequiredMixin, View):
    required_permission = 'schedule.view'
    required_scope = DataScope.BRANCH  # self-service readers of the calendar have no business in the policies
    action_type = 'view'
    template_name = 'admin_panel/settings/schedule.html'

    @staticmethod
    def branches_for(user, permission, action):
        """The whole company, or the user's own branch."""
        scope = permission_scope(user, permission, action)
        if is_company_wide(scope):
            return Branch.objects.all()
        profile = getattr(user, 'employee_profile', None)
        if scope != DataScope.BRANCH or profile is None:
            return Branch.objects.none()
        return Branch.objects.filter(pk=_get_canonical_branch_id(profile))

    def get(self, request):
        from apps.attendance.models import AttendancePolicy
        branches = self.branches_for(request.user, 'schedule.view', 'view')
        schedules = []
        for branch in branches:
            schedule, created = OfficeSchedule.objects.get_or_create(
                branch=branch,
                defaults={
                    'working_days': [
                        'saturday', 'sunday', 'monday',
                        'tuesday', 'wednesday', 'thursday'
                    ]
                }
            )
            policy, _ = AttendancePolicy.objects.get_or_create(
                branch=branch,
                defaults={
                    'photo_required': True,
                    'gps_required': 'required',
                    'max_gps_accuracy_meters': 100,
                    'allow_holiday_attendance': True,
                    'allow_outside_geofence': True,
                    'late_grace_minutes': 15,
                }
            )
            schedules.append({
                'branch': branch,
                'schedule': schedule,
                'policy': policy
            })

        global_policy, _ = AttendancePolicy.objects.get_or_create(
            branch=None,
            defaults={
                'photo_required': True,
                'gps_required': 'required',
                'max_gps_accuracy_meters': 100,
                'allow_holiday_attendance': True,
                'allow_outside_geofence': True,
                'late_grace_minutes': 15,
            }
        )

        TRACKING_CHOICES = [
            (1,   '1 minute'),
            (2,   '2 minutes'),
            (3,   '3 minutes'),
            (5,   '5 minutes'),
            (10,  '10 minutes'),
            (15,  '15 minutes'),
            (20,  '20 minutes'),
            (30,  '30 minutes'),
            (45,  '45 minutes'),
            (60,  '1 hour'),
            (90,  '1.5 hours'),
            (120, '2 hours'),
            (150, '2.5 hours'),
            (180, '3 hours'),
            (210, '3.5 hours'),
            (240, '4 hours'),
            (0,   'Disabled'),
        ]
        from apps.leave.models import LeaveType
        leave_types = LeaveType.objects.all().order_by('category', 'name')
        asked = request.GET.get('branch', '')
        return render(request, self.template_name, {
            'schedules': schedules,
            # One branch is open at a time: with every form written out the page grew by 14 KB for each branch.
            'open_branch': next((item['branch'].pk for item in schedules if str(item['branch'].pk) == asked), schedules[0]['branch'].pk if schedules else None),
            'week': ('saturday', 'sunday', 'monday', 'tuesday', 'wednesday', 'thursday', 'friday'),
            'global_policy': global_policy,
            'can_edit_global': is_company_wide(permission_scope(request.user, 'schedule.edit', 'edit')),
            'editable_branches': set(self.branches_for(request.user, 'schedule.edit', 'edit').values_list('pk', flat=True)),
            'tracking_choices': TRACKING_CHOICES,
            'leave_types': leave_types
        })

    def post(self, request):
        from apps.attendance.models import AttendancePolicy
        branch_id = request.POST.get('branch_id')
        if not is_company_wide(permission_scope(request.user, 'schedule.edit', 'edit')) and (
                branch_id == 'global' or not self.branches_for(request.user, 'schedule.edit', 'edit').filter(pk=branch_id).exists()):
            return self.handle_no_permission()
        if branch_id == 'global':
            policy, _ = AttendancePolicy.objects.get_or_create(branch=None)
            policy.photo_required = request.POST.get('photo_required') == 'true'
            policy.gps_required = request.POST.get('gps_required', 'required')
            policy.max_gps_accuracy_meters = int(request.POST.get('max_gps_accuracy_meters', 100))
            policy.allow_holiday_attendance = request.POST.get('allow_holiday_attendance') == 'true'
            policy.allow_outside_geofence = request.POST.get('allow_outside_geofence') == 'true'
            policy.late_grace_minutes = int(request.POST.get('late_grace_minutes', 15))
            policy.save()
            messages.success(request, "Global Attendance Policy updated successfully.")
            return redirect('admin_panel:schedule_settings')

        branch = get_object_or_404(Branch, id=branch_id)
        schedule = get_object_or_404(OfficeSchedule, branch=branch)
        policy, _ = AttendancePolicy.objects.get_or_create(branch=branch)

        schedule.office_start_time = request.POST.get('office_start_time', schedule.office_start_time)
        schedule.office_end_time = request.POST.get('office_end_time', schedule.office_end_time)
        schedule.late_after_minutes = int(request.POST.get('late_after_minutes', schedule.late_after_minutes))
        schedule.early_checkout_before_minutes = int(request.POST.get('early_checkout_before_minutes', schedule.early_checkout_before_minutes))
        schedule.overtime_after_minutes = int(request.POST.get('overtime_after_minutes', schedule.overtime_after_minutes))
        schedule.tracking_interval_minutes = int(request.POST.get('tracking_interval_minutes', schedule.tracking_interval_minutes))

        # Working days
        # A form without the day boxes keeps the days: it used to wipe them.
        if 'has_working_days' in request.POST:
            days = request.POST.getlist('working_days')
            schedule.working_days = [day for day in ('saturday', 'sunday', 'monday', 'tuesday', 'wednesday', 'thursday', 'friday') if day in days]

        schedule.save()

        # Update policy fields
        policy.photo_required = request.POST.get('photo_required') == 'true'
        policy.gps_required = request.POST.get('gps_required', 'required')
        policy.max_gps_accuracy_meters = int(request.POST.get('max_gps_accuracy_meters', 100))
        policy.allow_holiday_attendance = request.POST.get('allow_holiday_attendance') == 'true'
        policy.allow_outside_geofence = request.POST.get('allow_outside_geofence') == 'true'
        policy.late_grace_minutes = int(request.POST.get('late_grace_minutes', 15))
        policy.save()

        messages.success(request, f"Schedule and Policy for {branch.name} updated successfully.")
        return redirect(f"{reverse('admin_panel:schedule_settings')}?branch={branch.pk}")

import openpyxl
from openpyxl.styles import (
    Font, PatternFill, Alignment,
    Border, Side
)
from openpyxl.utils import get_column_letter

def _validate_export_params(request):
    """
    Validate export query parameters before running expensive queries or PDF rendering.
    Returns (validated_dict, error_response_or_none).
    """
    raw_format = (request.GET.get('format') or 'xlsx').strip().lower()
    if raw_format not in ('xlsx', 'excel', 'csv', 'pdf'):
        return None, HttpResponse('Invalid export format.', status=400)

    raw_year = (request.GET.get('year') or '').strip()
    raw_month = (request.GET.get('month') or '').strip()
    year_int = None
    month_int = None
    if raw_year or raw_month:
        if not (raw_year and raw_month):
            return None, HttpResponse('Both year and month are required together.', status=400)
        try:
            year_int = int(raw_year)
            month_int = int(raw_month)
        except (TypeError, ValueError):
            return None, HttpResponse('Invalid year or month.', status=400)
        if not (1900 <= year_int <= 2100) or not (1 <= month_int <= 12):
            return None, HttpResponse('Year or month out of valid range.', status=400)

    raw_date = (request.GET.get('date') or '').strip()
    raw_from = (request.GET.get('date_from') or '').strip()
    raw_to = (request.GET.get('date_to') or '').strip()
    date_from_obj = None
    date_to_obj = None
    for label, val in (('date', raw_date), ('date_from', raw_from), ('date_to', raw_to)):
        if val:
            try:
                parsed = datetime.strptime(val, '%Y-%m-%d').date()
            except ValueError:
                return None, HttpResponse(f'Invalid {label} format. Use YYYY-MM-DD.', status=400)
            if label == 'date' and not raw_from:
                date_from_obj = parsed
                if not raw_to:
                    date_to_obj = parsed
            elif label == 'date_from':
                date_from_obj = parsed
            elif label == 'date_to':
                date_to_obj = parsed
    if date_from_obj and not date_to_obj:
        date_to_obj = date_from_obj
    if date_from_obj and date_to_obj and date_from_obj > date_to_obj:
        return None, HttpResponse('date_from cannot be after date_to.', status=400)

    raw_emp = (request.GET.get('employee') or '').strip()
    emp_id = None
    if raw_emp:
        if not raw_emp.isdigit() or int(raw_emp) <= 0:
            return None, HttpResponse('Invalid employee filter.', status=400)
        emp_id = int(raw_emp)

    raw_branch = (request.GET.get('branch') or request.GET.get('branch_id') or '').strip()
    branch_id = None
    if raw_branch:
        if not raw_branch.isdigit() or int(raw_branch) <= 0:
            return None, HttpResponse('Invalid branch filter.', status=400)
        branch_id = int(raw_branch)

    return {
        'format': raw_format,
        'year': year_int,
        'month': month_int,
        'date_from': date_from_obj,
        'date_to': date_to_obj,
        'employee_id': emp_id,
        'branch_id': branch_id,
        'status': (request.GET.get('status') or '').strip() or None,
        'attendance_type': (request.GET.get('type') or request.GET.get('attendance_type') or '').strip() or None,
    }, None


@admin_required
def export_attendance(request):
    if not request.user.is_superuser:
        eval_export = PermissionEngine.evaluate(request.user, 'reports.export', action_type='export')
        if not eval_export.allowed:
            raise PermissionDenied("You do not have permission to export reports.")

    validated, err_resp = _validate_export_params(request)
    if err_resp is not None:
        return err_resp

    format_type = validated['format']
    year = validated['year']
    month = validated['month']
    emp_id = validated['employee_id']

    if emp_id and (year and month):
        if format_type == 'pdf':
            return export_individual_pdf(request, emp_id, year, month)
        elif format_type in ('xlsx', 'excel'):
            return export_individual_xlsx(request, emp_id, year, month)
        elif format_type == 'csv':
            return export_monthly_csv(request)

    if year and month:
        if format_type in ('xlsx', 'excel'):
            return export_monthly_xlsx(request)
        elif format_type == 'csv':
            return export_monthly_csv(request)
        elif format_type == 'pdf':
            return export_monthly_pdf(request)
    else:
        if format_type in ('xlsx', 'excel'):
            return ExportReportExcelView.as_view()(request)
        elif format_type == 'csv':
            return ExportReportCSVView.as_view()(request)
        elif format_type == 'pdf':
            return ExportReportPDFView.as_view()(request)


@admin_required
def export_individual_pdf(request, emp_id, year, month):
    if not request.user.is_superuser:
        eval_export = PermissionEngine.evaluate(request.user, 'reports.export', action_type='export')
        if not eval_export.allowed:
            raise PermissionDenied("You do not have permission to export reports.")

    employee = get_scoped_employee_or_404(request.user, pk=emp_id, permission_code='reports.export', action='export')
    from apps.attendance import reporting_service
    monthly_data = reporting_service.get_monthly_report_data(
        year=year,
        month=month,
        employee_id=employee.id,
        allowed_employee_ids={employee.id}
    )
    from apps.attendance.pdf_export import render_individual_attendance_pdf
    pdf_bytes = render_individual_attendance_pdf(employee, year, month, monthly_data, user=request.user)

    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    month_slug = _date(year, month, 1).strftime('%b_%Y')
    import re
    raw_emp_slug = str(employee.employee_id or employee.id)
    emp_slug = re.sub(r'[^A-Za-z0-9._-]+', '_', raw_emp_slug).strip('_') or str(employee.id)
    response['Content-Disposition'] = f'attachment; filename="attendance_{emp_slug}_{month_slug}.pdf"'
    response['Cache-Control'] = 'private, no-store'
    return response


@admin_required
def export_individual_xlsx(request, emp_id, year, month):
    if not request.user.is_superuser:
        eval_export = PermissionEngine.evaluate(request.user, 'reports.export', action_type='export')
        if not eval_export.allowed:
            raise PermissionDenied("You do not have permission to export reports.")

    employee = get_scoped_employee_or_404(request.user, pk=emp_id, permission_code='reports.export', action='export')
    from datetime import date
    from apps.attendance import reporting_service
    from apps.attendance.pdf_export import format_time_with_seconds, get_employee_department_name, BD_TZ

    monthly_data = reporting_service.get_monthly_report_data(
        year=year,
        month=month,
        employee_id=employee.id,
        allowed_employee_ids={employee.id}
    )

    import openpyxl
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter

    wb = openpyxl.Workbook()
    ws = wb.active
    month_name = date(year, month, 1).strftime('%B-%y')
    ws.title = f"Attendance {month_name}"
    ws.views.sheetView[0].showGridLines = True

    title_font = Font(name="Calibri", size=14, bold=True, color="1E293B")
    subtitle_font = Font(name="Calibri", size=10, italic=True, color="64748B")
    header_font = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
    regular_font = Font(name="Calibri", size=9)
    center_align = Alignment(horizontal="center", vertical="center")
    left_align = Alignment(horizontal="left", vertical="center")
    right_align = Alignment(horizontal="right", vertical="center")
    header_fill = PatternFill(start_color="1F4E79", end_color="1F4E79", fill_type="solid")
    weekend_fill = PatternFill(start_color="F2F2F2", end_color="F2F2F2", fill_type="solid")
    thin_side = Side(style='thin', color='E5E7EB')
    thin_border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

    ws.merge_cells('A1:H1')
    ws['A1'] = f"FieldTrack — Individual Attendance Statement — {date(year, month, 1).strftime('%B %Y')}"
    ws['A1'].font = title_font
    ws['A1'].alignment = left_align

    ws.merge_cells('A2:H2')
    dept_name = get_employee_department_name(employee)
    branch_name = employee.branch.name if employee.branch else 'Main Branch'
    gen_time_str = timezone.localtime(timezone.now(), BD_TZ).strftime('%d %B %Y, %I:%M:%S %p')
    ws['A2'] = (
        f"Employee: {employee.full_name} | ID: {employee.employee_id or '—'} | "
        f"Dept: {dept_name or '—'} | Branch: {branch_name} | Timezone: Asia/Dhaka | Generated: {gen_time_str}"
    )
    ws['A2'].font = subtitle_font
    ws['A2'].alignment = left_align

    headers = ['Date', 'Day', 'In', 'Out', 'Hours', 'Type', 'Status', 'Remarks']
    ws.row_dimensions[4].height = 24
    for col_num, h_title in enumerate(headers, 1):
        c = ws.cell(row=4, column=col_num, value=h_title)
        c.fill = header_fill
        c.font = header_font
        c.alignment = center_align if col_num != 8 else left_align
        c.border = thin_border

    emp_row = monthly_data['rows'][0] if monthly_data.get('rows') else {}
    all_days = monthly_data.get('all_days', [])
    day_calcs = emp_row.get('day_calcs', {})

    row_idx = 5
    for d in all_days:
        dc = day_calcs.get(d, {})
        ci = dc.get('check_in')
        cis = dc.get('check_in_sessions') or []
        fvs = dc.get('field_visits') or []

        # Authoritative office In/Out only (never mix field-visit timestamps or recompute raw checkouts)
        earliest_ci = dc.get('check_in_time') or dc.get('first_arrival')
        has_open = bool(dc.get('is_open_session'))
        latest_co = None if has_open else dc.get('check_out_time')
        is_incomplete = bool(dc.get('is_incomplete_total') or has_open or dc.get('needs_review') or dc.get('history_unavailable'))

        in_str = format_time_with_seconds(earliest_ci) if earliest_ci else '—'
        out_str = format_time_with_seconds(latest_co) if (latest_co and not has_open) else '—'

        hrs = float(dc.get('total_hours') or 0.0)
        if is_incomplete:
            hrs_str = f"{hrs:.2f}h (Incomplete)"
        else:
            hrs_str = f"{hrs:.2f}h" if hrs > 0 else "0.00h"

        if len(cis) > 0 and len(fvs) > 0:
            type_str = f"Office / Field ({len(cis)}+{len(fvs)})"
        elif len(cis) > 1:
            type_str = f"Office ({len(cis)} Sessions)"
        elif len(cis) == 1:
            type_str = 'Office'
        elif len(fvs) > 0:
            type_str = f"Field Visit ({len(fvs)})" if len(fvs) > 1 else "Field Visit"
        elif dc.get('is_on_leave'):
            type_str = 'Leave'
        elif dc.get('is_holiday'):
            type_str = 'Holiday'
        else:
            type_str = '—'

        raw_notes = (ci.note if ci and ci.note else (fvs[0].note if fvs and fvs[0].note else '')).strip()
        fv_times = [
            format_time_with_seconds(fv.check_in_time)
            for fv in fvs
            if fv and getattr(fv, 'check_in_time', None)
        ]
        if fv_times:
            fv_label = f"Field Visit: {', '.join(fv_times)}"
            raw_notes = f"{fv_label} | {raw_notes}" if raw_notes else fv_label
        is_wknd = dc.get('is_holiday', False)

        row_vals = [
            (d.strftime('%Y-%m-%d'), center_align),
            (d.strftime('%a'), center_align),
            (in_str, center_align),
            (out_str, center_align),
            (hrs_str, right_align),
            (type_str, center_align),
            (dc.get('status_display', 'Present'), center_align),
            (raw_notes or '—', left_align),
        ]
        ws.row_dimensions[row_idx].height = 20
        for col_num, (val, align) in enumerate(row_vals, 1):
            cell = ws.cell(row=row_idx, column=col_num, value=val)
            cell.font = regular_font
            cell.alignment = align
            cell.border = thin_border
            if is_wknd:
                cell.fill = weekend_fill

        row_idx += 1

    for col in ws.columns:
        max_len = 0
        col_letter = get_column_letter(col[0].column)
        for cell in col:
            if cell.row < 4:
                continue
            v = str(cell.value or '')
            if len(v) > max_len:
                max_len = len(v)
        ws.column_dimensions[col_letter].width = max(max_len + 4, 11)

    response = HttpResponse(
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    month_slug = date(year, month, 1).strftime('%b_%Y')
    emp_slug = (employee.employee_id or str(employee.id)).replace(' ', '_')
    response['Content-Disposition'] = f'attachment; filename="attendance_{emp_slug}_{month_slug}.xlsx"'
    save_workbook(wb, response)
    return response

def get_monthly_grid_data(request):
    from datetime import date, datetime
    from apps.attendance import reporting_service

    if not request.user.is_superuser:
        eval_export = PermissionEngine.evaluate(request.user, 'reports.export', action_type='export')
        if not eval_export.allowed:
            raise PermissionDenied("You do not have permission to export reports.")

    today = timezone.localdate()
    date_param = request.GET.get('date')
    if date_param and not (request.GET.get('year') and request.GET.get('month')):
        try:
            parsed_d = datetime.strptime(date_param, '%Y-%m-%d').date()
            year = parsed_d.year
            month = parsed_d.month
        except (ValueError, TypeError):
            year = today.year
            month = today.month
    else:
        try:
            year = int(request.GET.get('year', today.year))
            month = int(request.GET.get('month', today.month))
        except (ValueError, TypeError):
            year = today.year
            month = today.month

    month = max(1, min(12, month))

    branch_id = request.GET.get('branch') or request.GET.get('branch_id')
    employee_id = request.GET.get('employee')
    status_param = request.GET.get('status')
    type_param = request.GET.get('type') or request.GET.get('attendance_type')

    import calendar as cal_mod
    scoped_employees = get_historical_scoped_employee_queryset(
        request.user,
        start_date=date(year, month, 1),
        end_date=date(year, month, cal_mod.monthrange(year, month)[1]),
        permission_code='reports.export',
        action='export',
    )
    if employee_id:
        scoped_employees = scoped_employees.filter(id=employee_id)
    if branch_id:
        scoped_employees = filter_employees_by_canonical_branch(scoped_employees, branch_id)

    return reporting_service.get_monthly_report_data(
        year=year,
        month=month,
        employee_id=employee_id or None,
        branch_id=branch_id or None,
        employee_queryset=scoped_employees,
        status=status_param or None,
        attendance_type=type_param or None,
    )

import threading
from contextlib import contextmanager

_HEAVY_EXPORT_SEMAPHORE = threading.BoundedSemaphore(1)
_HEAVY_EXPORT_RETRY_AFTER_SECONDS = 5


def _export_busy_response():
    """Return a truthful 503 retry response when this worker's heavy-export slot is occupied."""
    response = HttpResponse(
        'Export service is currently busy processing another report. Please retry shortly.',
        status=503,
    )
    response['Retry-After'] = str(_HEAVY_EXPORT_RETRY_AFTER_SECONDS)
    response['Cache-Control'] = 'private, no-store'
    return response


@contextmanager
def _bounded_heavy_export():
    """Try non-blocking admission to the per-worker heavy export slot; never block request threads."""
    acquired = _HEAVY_EXPORT_SEMAPHORE.acquire(blocking=False)
    try:
        yield acquired
    finally:
        if acquired:
            _HEAVY_EXPORT_SEMAPHORE.release()


@admin_required
def export_monthly_xlsx(request):
    if not request.user.is_superuser:
        eval_export = PermissionEngine.evaluate(request.user, 'reports.export', action_type='export')
        if not eval_export.allowed:
            raise PermissionDenied("You do not have permission to export reports.")
    with _bounded_heavy_export() as admitted:
        if not admitted:
            return _export_busy_response()
        return _export_monthly_xlsx_impl(request)


def _export_monthly_xlsx_impl(request):
    from datetime import date
    from apps.attendance.reporting_service import format_bd_time_12h
    from apps.attendance.schedule_utils import schedule_request_cache
    with schedule_request_cache():
        data = get_monthly_grid_data(request)
    year = data['year']
    month = data['month']
    all_days = data['all_days']
    rows = data['rows']
    num_days = len(all_days)

    wb = openpyxl.Workbook()
    ws = wb.active
    month_name = date(year, month, 1).strftime('%B-%y')
    ws.title = month_name

    from openpyxl.styles import NamedStyle

    company_font = Font(name='Calibri', bold=True, size=14)
    header_font = Font(name='Calibri', bold=True, size=10, color='FFFFFF')
    subheader_font = Font(name='Calibri', bold=True, size=9, color='FFFFFF')
    normal_font = Font(name='Calibri', size=9)
    bold_font = Font(name='Calibri', bold=True, size=9)
    muted_font = Font(name='Calibri', size=9, color='595959')
    late_font = Font(name='Calibri', bold=True, size=9, color='C00000')
    absent_font = Font(name='Calibri', bold=True, size=9, color='9C0006')
    leave_font = Font(name='Calibri', bold=True, size=9, color='0070C0')

    header_fill = PatternFill('solid', fgColor='1F4E79')
    subheader_fill = PatternFill('solid', fgColor='2F5597')
    footer_fill = PatternFill('solid', fgColor='D9E1F2')
    holiday_fill = PatternFill('solid', fgColor='F2F2F2')
    late_fill = PatternFill('solid', fgColor='FFF2CC')
    absent_fill = PatternFill('solid', fgColor='FFC7CE')
    leave_fill = PatternFill('solid', fgColor='D9E1F2')

    center = Alignment(horizontal='center', vertical='center', wrap_text=True)
    left = Alignment(horizontal='left', vertical='center')

    thin = Side(style='thin', color='D9D9D9')
    border = Border(left=thin, right=thin, top=thin, bottom=thin)

    for ns in (
        NamedStyle(name='ft_hdr_c', font=header_font, fill=header_fill, alignment=center, border=border),
        NamedStyle(name='ft_hdr_l', font=header_font, fill=header_fill, alignment=left, border=border),
        NamedStyle(name='ft_sub_c', font=subheader_font, fill=subheader_fill, alignment=center, border=border),
        NamedStyle(name='ft_norm_c', font=normal_font, alignment=center, border=border),
        NamedStyle(name='ft_norm_l', font=normal_font, alignment=left, border=border),
        NamedStyle(name='ft_late_c', font=late_font, fill=late_fill, alignment=center, border=border),
        NamedStyle(name='ft_hol_c', font=muted_font, fill=holiday_fill, alignment=center, border=border),
        NamedStyle(name='ft_leave_c', font=leave_font, fill=leave_fill, alignment=center, border=border),
        NamedStyle(name='ft_abs_c', font=absent_font, fill=absent_fill, alignment=center, border=border),
        NamedStyle(name='ft_foot_c', font=bold_font, fill=footer_fill, alignment=center, border=border),
        NamedStyle(name='ft_foot_l', font=bold_font, fill=footer_fill, alignment=left, border=border),
    ):
        wb.add_named_style(ns)

    start_sum_col = 3 + (num_days * 2)
    total_cols = start_sum_col + 7

    # Row 1: Title
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=total_cols)
    title_cell = ws.cell(row=1, column=1)
    title_cell.value = f"Monthly Attendance Matrix — {date(year, month, 1).strftime('%B %Y')} (In/Out: Verified Timestamps or '—' | See 'Daily Status' sheet)"
    title_cell.font = company_font
    title_cell.alignment = left
    ws.row_dimensions[1].height = 28

    # Row 2 & 3: Headers
    ws.row_dimensions[2].height = 22
    ws.row_dimensions[3].height = 18

    # Col 1: SN
    ws.merge_cells(start_row=2, start_column=1, end_row=3, end_column=1)
    c1_2 = ws.cell(row=2, column=1, value='SN')
    c1_2.font = header_font
    c1_2.fill = header_fill
    c1_2.alignment = center
    c1_2.border = border
    c1_3 = ws.cell(row=3, column=1)
    c1_3.fill = header_fill
    c1_3.border = border

    # Col 2: Employee Name + Department
    ws.merge_cells(start_row=2, start_column=2, end_row=3, end_column=2)
    c2_2 = ws.cell(row=2, column=2, value='Employee Name + Department')
    c2_2.font = header_font
    c2_2.fill = header_fill
    c2_2.alignment = left
    c2_2.border = border
    c2_3 = ws.cell(row=3, column=2)
    c2_3.fill = header_fill
    c2_3.border = border

    # Date Columns (each date has 2 cols: In, Out)
    for d_idx, d in enumerate(all_days):
        col_in = 3 + (d_idx * 2)
        col_out = col_in + 1

        # Date header on row 2 merged across In and Out
        ws.merge_cells(start_row=2, start_column=col_in, end_row=2, end_column=col_out)
        cd = ws.cell(row=2, column=col_in, value=d.day)
        cd.font = header_font
        cd.fill = header_fill
        cd.alignment = center
        cd.border = border

        cd_out = ws.cell(row=2, column=col_out)
        cd_out.border = border
        cd_out.fill = header_fill

        # Row 3: In & Out subheaders
        ci = ws.cell(row=3, column=col_in, value='In')
        ci.font = subheader_font
        ci.fill = subheader_fill
        ci.alignment = center
        ci.border = border

        co = ws.cell(row=3, column=col_out, value='Out')
        co.font = subheader_font
        co.fill = subheader_fill
        co.alignment = center
        co.border = border

    # Summary Headers (merged rows 2 and 3)
    summary_headers = [
        'Present', 'Absent', 'On Leave', 'Late', 'Field Visits', 'Total Hours', 'Overtime', 'Attendance %'
    ]
    for s_idx, s_text in enumerate(summary_headers):
        col_s = start_sum_col + s_idx
        ws.merge_cells(start_row=2, start_column=col_s, end_row=3, end_column=col_s)
        cs_2 = ws.cell(row=2, column=col_s, value=s_text)
        cs_2.font = header_font
        cs_2.fill = header_fill
        cs_2.alignment = center
        cs_2.border = border

        cs_3 = ws.cell(row=3, column=col_s)
        cs_3.fill = header_fill
        cs_3.border = border

    # Row 4+: Employee rows
    curr_row = 4
    for idx, row in enumerate(rows, 1):
        ws.row_dimensions[curr_row].height = 20
        emp = row['employee']
        dept = emp.canonical_department if hasattr(emp, 'canonical_department') else (getattr(emp, 'department', '') or '')
        if callable(dept):
            dept = dept()
        emp_display = f"{emp.full_name} ({dept})" if dept else emp.full_name

        c_idx_cell = ws.cell(row=curr_row, column=1, value=idx)
        c_idx_cell.style = 'ft_norm_c'

        c_name_cell = ws.cell(row=curr_row, column=2, value=emp_display)
        c_name_cell.style = 'ft_norm_l'

        day_calcs = row.get('day_calcs', {})

        for d_idx, d in enumerate(all_days):
            col_in = 3 + (d_idx * 2)
            col_out = col_in + 1
            calc = day_calcs.get(d, {})
            is_present = calc.get('is_present', False)
            monthly_status = calc.get('monthly_status', '—')
            is_late = calc.get('is_late', False)

            in_time_str = calc.get('check_in_time_str') if calc.get('check_in_time') else '—'
            out_time_str = '—' if (calc.get('is_open_session') or not calc.get('check_out_time')) else (calc.get('check_out_time_str') or '—')

            c_in = ws.cell(row=curr_row, column=col_in, value=in_time_str)
            c_out = ws.cell(row=curr_row, column=col_out, value=out_time_str)

            if is_present:
                c_in.style = 'ft_late_c' if is_late else 'ft_norm_c'
                c_out.style = 'ft_norm_c'
            elif monthly_status in ('Holiday', 'Weekend'):
                c_in.style = 'ft_hol_c'
                c_out.style = 'ft_hol_c'
            elif monthly_status == 'On Leave':
                c_in.style = 'ft_leave_c'
                c_out.style = 'ft_leave_c'
            elif monthly_status == 'Absent':
                c_in.style = 'ft_abs_c'
                c_out.style = 'ft_abs_c'
            else:
                c_in.style = 'ft_norm_c'
                c_out.style = 'ft_norm_c'

        # Summary values (preserve numeric Total Hours; flag incomplete via number_format)
        ot_mins = row.get('total_ot_minutes', 0)
        ot_val = f"{ot_mins // 60}h {ot_mins % 60}m" if ot_mins > 0 else "—"
        has_incomplete_days = any(
            c.get('is_incomplete_total') or c.get('is_open_session') or c.get('needs_review') or c.get('history_unavailable')
            for c in day_calcs.values()
        )
        num_hours = round(float(row['total_hours'] or 0.0), 2)

        summary_values = [
            row['present'],
            row['absent'],
            row['on_leave'],
            row['late'],
            row['field_visits'],
            num_hours,
            ot_val,
            row.get('att_pct_display') if row.get('att_pct') is None else f"{row['att_pct']}%"
        ]
        for s_idx, val in enumerate(summary_values):
            cell = ws.cell(row=curr_row, column=start_sum_col + s_idx, value=val)
            cell.style = 'ft_norm_c'
            if s_idx == 5:
                cell.number_format = '0.00"h (Incomplete)"' if has_incomplete_days else '0.00"h"'

        curr_row += 1

    # Footer Row: Totals
    ws.row_dimensions[curr_row].height = 22
    f1 = ws.cell(row=curr_row, column=1, value='')
    f1.border = border
    f1.fill = footer_fill

    f2 = ws.cell(row=curr_row, column=2, value='Monthly Totals')
    f2.font = bold_font
    f2.alignment = left
    f2.border = border
    f2.fill = footer_fill

    for c in range(3, start_sum_col):
        fc = ws.cell(row=curr_row, column=c, value='')
        fc.border = border
        fc.fill = footer_fill

    total_ot_all = sum(r.get('total_ot_minutes', 0) for r in rows)
    total_ot_val = f"{total_ot_all // 60}h {total_ot_all % 60}m" if total_ot_all > 0 else "0h"
    any_incomplete_rows = any(
        any(
            c.get('is_incomplete_total') or c.get('is_open_session') or c.get('needs_review') or c.get('history_unavailable')
            for c in (r.get('day_calcs') or {}).values()
        )
        for r in rows
    )
    total_hours_all = round(sum(float(r['total_hours'] or 0.0) for r in rows), 2)

    footer_values = [
        data['total_present'],
        data['total_absent'],
        data['total_on_leave'],
        data['total_late'],
        data['total_field'],
        total_hours_all,
        total_ot_val,
        data.get('avg_att_pct_display') if data.get('avg_att_pct') is None else f"{data['avg_att_pct']}%"
    ]
    for s_idx, val in enumerate(footer_values):
        cell = ws.cell(row=curr_row, column=start_sum_col + s_idx, value=val)
        cell.font = bold_font
        cell.alignment = center
        cell.border = border
        cell.fill = footer_fill
        if s_idx == 5:
            cell.number_format = '0.00"h (Incomplete)"' if any_incomplete_rows else '0.00"h"'

    # Column Widths
    ws.column_dimensions['A'].width = 6
    ws.column_dimensions['B'].width = 28
    for d_idx in range(num_days):
        col_in_letter = get_column_letter(3 + (d_idx * 2))
        col_out_letter = get_column_letter(4 + (d_idx * 2))
        ws.column_dimensions[col_in_letter].width = 13
        ws.column_dimensions[col_out_letter].width = 13

    for s_idx in range(8):
        col_letter = get_column_letter(start_sum_col + s_idx)
        ws.column_dimensions[col_letter].width = 20 if s_idx in (5, 7) else 12

    # Freeze Panes at C4 (Row 1-3 and Cols A-B locked)
    ws.freeze_panes = 'C4'

    # Linked "Daily Status" sheet for per-day statuses (Holiday/Leave/Absent/Provenance)
    ws_status = wb.create_sheet(title="Daily Status")
    st_total_cols = 3 + num_days + len(summary_headers)
    ws_status.merge_cells(start_row=1, start_column=1, end_row=1, end_column=st_total_cols)
    st_title = ws_status.cell(
        row=1,
        column=1,
        value=f"Daily Status Matrix — {date(year, month, 1).strftime('%B %Y')} (Linked by SN & Employee ID to '{ws.title}')",
    )
    st_title.font = company_font
    st_title.alignment = left
    ws_status.row_dimensions[1].height = 26

    st_headers = ['SN', 'Employee Name + Department', 'Employee ID'] + [d.day for d in all_days] + summary_headers
    ws_status.row_dimensions[2].height = 22
    for col_i, h_val in enumerate(st_headers, 1):
        hc = ws_status.cell(row=2, column=col_i, value=h_val)
        hc.font = header_font
        hc.fill = header_fill
        hc.alignment = left if col_i == 2 else center
        hc.border = border

    st_row = 3
    for idx, row in enumerate(rows, 1):
        emp = row['employee']
        dept = emp.canonical_department if hasattr(emp, 'canonical_department') else (getattr(emp, 'department', '') or '')
        if callable(dept):
            dept = dept()
        emp_display = f"{emp.full_name} ({dept})" if dept else emp.full_name
        ws_status.row_dimensions[st_row].height = 20

        for col_i, st_name in enumerate([
            (idx, 'ft_norm_c'),
            (emp_display, 'ft_norm_l'),
            (emp.employee_id or '—', 'ft_norm_c'),
        ], 1):
            c = ws_status.cell(row=st_row, column=col_i, value=st_name[0])
            c.style = st_name[1]

        day_calcs = row.get('day_calcs', {})
        for d_idx, d in enumerate(all_days):
            calc = day_calcs.get(d, {})
            st_val = calc.get('status_display') or calc.get('monthly_status') or '—'
            sc = ws_status.cell(row=st_row, column=4 + d_idx, value=st_val)
            st_lower = (calc.get('status') or '').lower()
            if st_lower == 'holiday':
                sc.style = 'ft_hol_c'
            elif st_lower == 'on_leave':
                sc.style = 'ft_leave_c'
            elif st_lower == 'absent':
                sc.style = 'ft_abs_c'
            elif calc.get('is_late') or calc.get('needs_review') or calc.get('is_missing_checkout'):
                sc.style = 'ft_late_c'
            else:
                sc.style = 'ft_norm_c'

        ot_mins = row.get('total_ot_minutes', 0)
        ot_val = f"{ot_mins // 60}h {ot_mins % 60}m" if ot_mins > 0 else "—"
        has_incomplete_days = any(
            c.get('is_incomplete_total') or c.get('is_open_session') or c.get('needs_review') or c.get('history_unavailable')
            for c in day_calcs.values()
        )
        num_hours = round(float(row['total_hours'] or 0.0), 2)
        st_summary = [
            row['present'],
            row['absent'],
            row['on_leave'],
            row['late'],
            row['field_visits'],
            num_hours,
            ot_val,
            row.get('att_pct_display') if row.get('att_pct') is None else f"{row['att_pct']}%",
        ]
        for s_idx, val in enumerate(st_summary):
            sc = ws_status.cell(row=st_row, column=4 + num_days + s_idx, value=val)
            sc.style = 'ft_norm_c'
            if s_idx == 5:
                sc.number_format = '0.00"h (Incomplete)"' if has_incomplete_days else '0.00"h"'

        st_row += 1

    ws_status.column_dimensions['A'].width = 6
    ws_status.column_dimensions['B'].width = 28
    ws_status.column_dimensions['C'].width = 14
    for d_idx in range(num_days):
        ws_status.column_dimensions[get_column_letter(4 + d_idx)].width = 18
    for s_idx in range(len(summary_headers)):
        ws_status.column_dimensions[get_column_letter(4 + num_days + s_idx)].width = 20 if s_idx in (5, 7) else 12
    ws_status.freeze_panes = 'D3'

    filename = f"attendance_{month_name}.xlsx"
    response = HttpResponse(
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    save_workbook(wb, response)
    return response

@admin_required
def export_monthly_csv(request):
    with _bounded_heavy_export() as admitted:
        if not admitted:
            return _export_busy_response()
        return _export_monthly_csv_impl(request)


def _export_monthly_csv_impl(request):
    from datetime import date
    from apps.attendance.reporting_service import format_bd_time_12h
    from apps.attendance.schedule_utils import schedule_request_cache
    with schedule_request_cache():
        data = get_monthly_grid_data(request)
    year = data['year']
    month = data['month']
    all_days = data['all_days']
    rows = data['rows']

    month_name = date(year, month, 1).strftime('%B-%y')

    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = (
        f'attachment; filename="attendance_{month_name}.csv"'
    )

    writer = csv_writer(response)

    headers = ['SN', 'Employee Name + Department']
    for d in all_days:
        headers.extend([f"Day {d.day} In", f"Day {d.day} Out", f"Day {d.day} Status"])
    headers.extend([
        'Present', 'Absent', 'On Leave', 'Late', 'Field Visits', 'Total Hours', 'Overtime', 'Attendance %'
    ])
    writer.writerow(headers)

    for idx, row in enumerate(rows, 1):
        emp = row['employee']
        dept = emp.canonical_department if hasattr(emp, 'canonical_department') else (getattr(emp, 'department', '') or '')
        if callable(dept):
            dept = dept()
        emp_display = f"{emp.full_name} ({dept})" if dept else emp.full_name

        daily_vals = []
        day_calcs = row.get('day_calcs', {})
        for d in all_days:
            calc = day_calcs.get(d, {})
            is_present = calc.get('is_present', False)
            status_val = calc.get('status_display') or calc.get('monthly_status', '—')

            if is_present:
                in_t = calc.get('check_in_time_str') if calc.get('check_in_time') else '—'
                out_t = '—' if (calc.get('is_open_session') or not calc.get('check_out_time')) else (calc.get('check_out_time_str') or '—')
                daily_vals.extend([in_t or '—', out_t or '—', status_val])
            else:
                daily_vals.extend(['—', '—', status_val])

        ot_mins = row.get('total_ot_minutes', 0)
        ot_val = f"{ot_mins // 60}h {ot_mins % 60}m" if ot_mins > 0 else "0h"

        row_vals = [
            idx,
            emp_display,
            *daily_vals,
            row['present'],
            row['absent'],
            row['on_leave'],
            row['late'],
            row['field_visits'],
            f"{row['total_hours']}h",
            ot_val,
            row.get('att_pct_display') if row.get('att_pct') is None else f"{row['att_pct']}%"
        ]
        writer.writerow(row_vals)

    total_ot_all = sum(r.get('total_ot_minutes', 0) for r in rows)
    total_ot_val = f"{total_ot_all // 60}h {total_ot_all % 60}m" if total_ot_all > 0 else "0h"

    footer_row = [
        '',
        'Monthly Totals',
        *['' for _ in range(len(all_days) * 3)],
        data['total_present'],
        data['total_absent'],
        data['total_on_leave'],
        data['total_late'],
        data['total_field'],
        f"{round(sum(r['total_hours'] for r in rows), 1)}h",
        total_ot_val,
        data.get('avg_att_pct_display') if data.get('avg_att_pct') is None else f"{data['avg_att_pct']}%"
    ]
    writer.writerow(footer_row)

    return response


@admin_required
def export_monthly_pdf(request):
    with _bounded_heavy_export() as admitted:
        if not admitted:
            return _export_busy_response()
        return _export_monthly_pdf_impl(request)


def _export_monthly_pdf_impl(request):
    validated, err_resp = _validate_export_params(request)
    if err_resp is not None:
        return err_resp

    from apps.attendance.schedule_utils import schedule_request_cache
    with schedule_request_cache():
        data = get_monthly_grid_data(request)
    year = data['year']
    month = data['month']

    branch_id = validated['branch_id']
    branch_name = 'All Branches'
    if branch_id:
        b = Branch.objects.filter(id=branch_id).first()
        if b:
            branch_name = b.name

    filters = {
        'branch_name': branch_name,
        'department_name': 'All Departments',
        'status': validated['status'] or 'All Statuses',
        'attendance_type': validated['attendance_type'] or 'All Types',
    }

    from apps.attendance.pdf_export import render_monthly_attendance_pdf
    try:
        pdf_bytes = render_monthly_attendance_pdf(data, filters=filters, user=request.user)
    except Exception:
        import logging
        logging.getLogger(__name__).exception("Monthly PDF export rendering failed for user %s", getattr(request.user, 'id', None))
        return HttpResponse('Export rendering failed. Please try again later.', status=500)

    month_name = _date(year, month, 1).strftime('%B-%y')
    response = HttpResponse(pdf_bytes, content_type='application/pdf')
    response['Content-Disposition'] = f'attachment; filename="attendance_{month_name}.pdf"'
    response['Cache-Control'] = 'private, no-store'
    return response

# ─────────────────────────────────────────────────────────────────
# EXPIRED DATA MANAGEMENT
# ─────────────────────────────────────────────────────────────────
from apps.attendance.retention import get_retention_stats
from apps.attendance.models import AttendanceLocation

class ExpiredDataView(AdminRequiredMixin, ListView):
    required_permission = 'dashboard.view'
    action_type = 'view'
    model = Attendance
    template_name = 'admin_panel/expired_data.html'
    context_object_name = 'attendances'
    paginate_by = 25

    def get_queryset(self):
        queryset = super().get_queryset().filter(is_expired=True).select_related('employee', 'employee__branch')

        date_from = self.request.GET.get('date_from')
        date_to = self.request.GET.get('date_to')
        emp_id = self.request.GET.get('employee')
        branch_id = self.request.GET.get('branch')

        if date_from:
            queryset = queryset.filter(date__gte=date_from)
        if date_to:
            queryset = queryset.filter(date__lte=date_to)
        if emp_id:
            queryset = queryset.filter(employee_id=emp_id)
        if branch_id:
            queryset = filter_employees_by_canonical_branch(queryset, branch_id, prefix='employee__')

        return queryset.order_by('-expired_at', '-date')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        stats = get_retention_stats()
        now = timezone.now()
        auto_delete_threshold = now + timedelta(days=30)

        for att in context['attendances']:
            if att.expired_at:
                auto_delete_on = att.expired_at + relativedelta(months=2)
                att.auto_delete_on = auto_delete_on
                att.auto_delete_soon = now <= auto_delete_on <= auto_delete_threshold
            else:
                att.auto_delete_on = None
                att.auto_delete_soon = False

        context['stats'] = stats
        context['employees'] = EmployeeProfile.objects.all()
        context['branches'] = Branch.objects.all()
        context['selected_employee'] = self.request.GET.get('employee', '')
        context['selected_branch'] = self.request.GET.get('branch', '')
        context['date_from'] = self.request.GET.get('date_from', '')
        context['date_to'] = self.request.GET.get('date_to', '')
        get_copy = self.request.GET.copy()
        if 'page' in get_copy:
            del get_copy['page']
        context['query_string'] = get_copy.urlencode()
        return context

@admin_required
@require_POST
def delete_expired_selected(request):
    from apps.accounts.engine import PermissionEngine
    if not (request.user.is_superuser or PermissionEngine.evaluate(request.user, 'attendance.delete', action_type='delete').allowed):
        return HttpResponseForbidden('You do not have permission to delete expired attendance records.')
    ids = [i for i in request.POST.getlist('record_ids') if str(i).isdigit()]
    if ids:
        AttendanceLocation.objects.filter(
            attendance_id__in=ids,
            attendance__is_expired=True
        ).delete()
        Attendance.objects.filter(
            id__in=ids,
            is_expired=True
        ).delete()
        messages.success(request, f"Deleted {len(ids)} selected records.")
    return redirect('admin_panel:expired_data')

@admin_required
@require_POST
def delete_all_expired(request):
    from apps.accounts.engine import PermissionEngine
    if not (request.user.is_superuser or PermissionEngine.evaluate(request.user, 'attendance.delete', action_type='delete').allowed):
        return HttpResponseForbidden('You do not have permission to delete expired attendance records.')
    AttendanceLocation.objects.filter(
        attendance__is_expired=True
    ).delete()
    count, _ = Attendance.objects.filter(
        is_expired=True).delete()
    messages.success(request, f"Deleted all {count} expired records.")
    return redirect('admin_panel:expired_data')


class AbsentReportView(AdminRequiredMixin, ListView):
    required_permission = 'reports.view'
    action_type = 'view'
    template_name = 'admin_panel/reports/absent_report.html'
    context_object_name = 'absences'
    paginate_by = 25

    def get_queryset(self):
        date_from = self.request.GET.get('date_from')
        date_to = self.request.GET.get('date_to')
        emp_id = self.request.GET.get('employee')
        branch_id = self.request.GET.get('branch')
        lt_id = self.request.GET.get('leave_type')

        scoped_employees = get_scoped_employee_queryset(self.request.user, permission_code='reports.view', action='view')

        return get_unified_deductions(
            date_from=date_from,
            date_to=date_to,
            employee_id=emp_id,
            branch_id=branch_id,
            leave_type_id=lt_id,
            employee_queryset=scoped_employees
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from apps.employees.models import EmployeeProfile
        from apps.branches.models import Branch
        from apps.leave.models import LeaveType, LeaveBalance

        # Populate live snapshot of LeaveBalance remaining days in bulk
        absences = context['absences']
        emp_ids = {a['employee'].id for a in absences if a.get('employee')}
        lt_ids = {a['leave_type_deducted'].id for a in absences if a.get('leave_type_deducted')}
        years = {a['date'].year for a in absences if a.get('date')}

        if emp_ids and lt_ids:
            balances = LeaveBalance.objects.filter(
                employee_id__in=emp_ids,
                leave_type_id__in=lt_ids,
                year__in=years
            )
            bal_map = {(b.employee_id, b.leave_type_id, b.year): b.remaining_days for b in balances}

            from apps.employees.models import EmployeeLeaveRule
            rules = EmployeeLeaveRule.objects.filter(
                employee_id__in=emp_ids,
                leave_type_id__in=lt_ids
            )
            rule_map = {(r.employee_id, r.leave_type_id): r.days_per_year for r in rules}

            for absence in absences:
                year = absence['date'].year
                lt = absence.get('leave_type_deducted')
                if lt:
                    emp = absence['employee']
                    key = (emp.id, lt.id, year)
                    if key in bal_map:
                        absence['remaining_days'] = bal_map[key]
                    else:
                        rule_limit = rule_map.get((emp.id, lt.id))
                        absence['remaining_days'] = rule_limit if rule_limit is not None else lt.default_days_per_year
                else:
                    absence['remaining_days'] = None
        else:
            for absence in absences:
                absence['remaining_days'] = None

        scoped_employees = get_scoped_employee_queryset(self.request.user, permission_code='reports.view', action='view')
        eval_res = PermissionEngine.evaluate(self.request.user, 'reports.view', action_type='view')
        if eval_res.data_scope in (DataScope.GLOBAL, DataScope.COMPANY):
            branches = Branch.objects.all().only('id', 'name').order_by('name')
        else:
            auth_branch_ids = scoped_employees.filter(branch_id__isnull=False).values_list('branch_id', flat=True).distinct()
            branches = Branch.objects.filter(id__in=auth_branch_ids).only('id', 'name').order_by('name')

        context.update({
            'employees': scoped_employees.only('id', 'full_name').order_by('full_name'),
            'branches': branches,
            'leave_types': LeaveType.objects.all().only('id', 'name', 'default_days_per_year').order_by('name'),
            'selected_employee': self.request.GET.get('employee', ''),
            'selected_branch': self.request.GET.get('branch', ''),
            'selected_leave_type': self.request.GET.get('leave_type', ''),
            'date_from': self.request.GET.get('date_from', ''),
            'date_to': self.request.GET.get('date_to', ''),
        })

        # Build query string for pagination links
        get_copy = self.request.GET.copy()
        if 'page' in get_copy:
            del get_copy['page']
        context['query_string'] = get_copy.urlencode()

        return context


def _day_or_none(text):
    try:
        return datetime.strptime(text or '', '%Y-%m-%d').date()
    except ValueError:
        return None


class ExportAbsentReportExcelView(AdminRequiredMixin, View):
    required_permission = 'reports.export'
    action_type = 'export'
    def get(self, request):
        eval_export = PermissionEngine.evaluate(request.user, 'reports.export', action_type='export')
        if not (request.user.is_superuser or eval_export.allowed):
            raise PermissionDenied("You do not have permission to export reports.")

        from apps.leave.models import LeaveBalance
        from django.utils import timezone
        import openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment, Border, Side

        date_from = _day_or_none(request.GET.get('date_from'))
        date_to = _day_or_none(request.GET.get('date_to'))
        emp_id = request.GET.get('employee')
        branch_id = request.GET.get('branch')
        lt_id = request.GET.get('leave_type')

        scoped_employees = get_historical_scoped_employee_queryset(
            request.user, start_date=date_from, end_date=date_to, permission_code='reports.export', action='export'
        )

        deductions = get_unified_deductions(
            date_from=date_from,
            date_to=date_to,
            employee_id=emp_id,
            branch_id=branch_id,
            leave_type_id=lt_id,
            employee_queryset=scoped_employees
        )

        wb = openpyxl.Workbook()
        ws = wb.active
        ws.title = "Absence & Leave Deductions"

        company_font = Font(name='Calibri', bold=True, size=14)
        header_font = Font(name='Calibri', bold=True, size=10, color='FFFFFF')
        normal_font = Font(name='Calibri', size=9)

        header_fill = PatternFill('solid', fgColor='1F4E79')  # dark blue
        center = Alignment(horizontal='center', vertical='center')
        left = Alignment(horizontal='left', vertical='center')

        thin = Side(style='thin', color='E5E7EB')
        border = Border(left=thin, right=thin, top=thin, bottom=thin)

        ws.merge_cells('A1:G1')
        ws['A1'] = 'Absence & Leave Deductions Report'
        ws['A1'].font = company_font
        ws['A1'].alignment = center
        ws.row_dimensions[1].height = 30

        headers = ['SN', 'Employee Name', 'Employee ID', 'Date', 'Leave Type Deducted', 'Remaining Balance', 'Branch']
        ws.row_dimensions[2].height = 20
        for col_num, header in enumerate(headers, 1):
            cell = ws.cell(row=2, column=col_num, value=header)
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = center
            cell.border = border

        data_row = 3
        for idx, item in enumerate(deductions, 1):
            emp = item['employee']
            dt = item['date']
            lt = item['leave_type_deducted']

            if lt:
                bal = LeaveBalance.objects.filter(employee=emp, leave_type=lt, year=dt.year).first()
                if bal:
                    remaining = bal.remaining_days
                else:
                    from apps.employees.models import EmployeeLeaveRule
                    rule = EmployeeLeaveRule.objects.filter(employee=emp, leave_type=lt).first()
                    remaining = rule.days_per_year if rule else lt.default_days_per_year
                remaining_str = f"{remaining} days"
                lt_name = lt.name
            else:
                remaining_str = "—"
                lt_name = "—"

            branch_name = emp.branch.name if emp.branch else '—'

            ws.cell(row=data_row, column=1, value=idx).alignment = center
            ws.cell(row=data_row, column=2, value=emp.full_name).alignment = left
            ws.cell(row=data_row, column=3, value=emp.employee_id).alignment = center
            ws.cell(row=data_row, column=4, value=str(dt)).alignment = center
            ws.cell(row=data_row, column=5, value=lt_name).alignment = center
            ws.cell(row=data_row, column=6, value=remaining_str).alignment = center
            ws.cell(row=data_row, column=7, value=branch_name).alignment = left

            for c in range(1, 8):
                cell = ws.cell(row=data_row, column=c)
                cell.font = normal_font
                cell.border = border

            ws.row_dimensions[data_row].height = 18
            data_row += 1

        ws.column_dimensions['A'].width = 8
        ws.column_dimensions['B'].width = 25
        ws.column_dimensions['C'].width = 15
        ws.column_dimensions['D'].width = 15
        ws.column_dimensions['E'].width = 20
        ws.column_dimensions['F'].width = 20
        ws.column_dimensions['G'].width = 20

        filename = f"absence_report_{timezone.localdate()}.xlsx"
        response = HttpResponse(
            content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
        )
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        save_workbook(wb, response)
        return response


class ExportAbsentReportPDFView(AdminRequiredMixin, View):
    required_permission = 'reports.export'
    action_type = 'export'
    def get(self, request):
        eval_export = PermissionEngine.evaluate(request.user, 'reports.export', action_type='export')
        if not (request.user.is_superuser or eval_export.allowed):
            raise PermissionDenied("You do not have permission to export reports.")

        from reportlab.lib.pagesizes import A4
        from reportlab.platypus import SimpleDocTemplate, Table, TableStyle, Paragraph, Spacer
        from reportlab.lib import colors
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from apps.leave.models import LeaveBalance
        from django.utils import timezone

        date_from = _day_or_none(request.GET.get('date_from'))
        date_to = _day_or_none(request.GET.get('date_to'))
        emp_id = request.GET.get('employee')
        branch_id = request.GET.get('branch')
        lt_id = request.GET.get('leave_type')

        scoped_employees = get_historical_scoped_employee_queryset(
            request.user, start_date=date_from, end_date=date_to, permission_code='reports.export', action='export'
        )

        deductions = get_unified_deductions(
            date_from=date_from,
            date_to=date_to,
            employee_id=emp_id,
            branch_id=branch_id,
            leave_type_id=lt_id,
            employee_queryset=scoped_employees
        )

        response = HttpResponse(content_type='application/pdf')
        response['Content-Disposition'] = f'attachment; filename="absence_report_{timezone.localdate()}.pdf"'

        doc = SimpleDocTemplate(
            response,
            pagesize=A4,
            rightMargin=30,
            leftMargin=30,
            topMargin=30,
            bottomMargin=30,
        )

        styles = getSampleStyleSheet()
        elements = []

        # Minimal styles
        cell_style = ParagraphStyle(
            'GridCell',
            parent=styles['Normal'],
            fontName='Helvetica',
            fontSize=8,
            leading=10,
            alignment=1  # Center
        )
        cell_style_left = ParagraphStyle(
            'GridCellLeft',
            parent=styles['Normal'],
            fontName='Helvetica',
            fontSize=8,
            leading=10,
            alignment=0  # Left
        )
        header_cell_style = ParagraphStyle(
            'HeaderCell',
            parent=styles['Normal'],
            fontName='Helvetica-Bold',
            fontSize=8,
            leading=10,
            textColor=colors.HexColor('#374151'),
            alignment=1
        )
        header_cell_style_left = ParagraphStyle(
            'HeaderCellLeft',
            parent=styles['Normal'],
            fontName='Helvetica-Bold',
            fontSize=8,
            leading=10,
            textColor=colors.HexColor('#374151'),
            alignment=0
        )

        title_style = ParagraphStyle(
            'TitleStyle',
            parent=styles['Heading1'],
            fontName='Helvetica-Bold',
            fontSize=14,
            leading=16,
            textColor=colors.HexColor('#111827'),
            alignment=0
        )

        subtitle_style = ParagraphStyle(
            'SubtitleStyle',
            parent=styles['Normal'],
            fontName='Helvetica',
            fontSize=8,
            leading=10,
            textColor=colors.HexColor('#6B7280')
        )

        elements.append(Paragraph('Signtech Track — Absence & Leave Deductions Report', title_style))
        elements.append(Paragraph(
            f'Generated: {timezone.localtime(timezone.now()).strftime("%d %b %Y, %I:%M %p")}',
            subtitle_style,
        ))
        elements.append(Spacer(1, 16))

        headers = [
            Paragraph('SN', header_cell_style),
            Paragraph('Employee', header_cell_style_left),
            Paragraph('Emp ID', header_cell_style),
            Paragraph('Date', header_cell_style),
            Paragraph('Leave Type Deducted', header_cell_style),
            Paragraph('Remaining Balance', header_cell_style),
            Paragraph('Branch', header_cell_style_left)
        ]
        data = [headers]

        for idx, item in enumerate(deductions, 1):
            emp = item['employee']
            dt = item['date']
            lt = item['leave_type_deducted']

            if lt:
                bal = LeaveBalance.objects.filter(employee=emp, leave_type=lt, year=dt.year).first()
                if bal:
                    remaining = bal.remaining_days
                else:
                    from apps.employees.models import EmployeeLeaveRule
                    rule = EmployeeLeaveRule.objects.filter(employee=emp, leave_type=lt).first()
                    remaining = rule.days_per_year if rule else lt.default_days_per_year
                remaining_str = f"{remaining} days"
                lt_name = lt.name
            else:
                remaining_str = "—"
                lt_name = "—"

            branch_name = emp.branch.name if emp.branch else '—'

            data.append([
                Paragraph(str(idx), cell_style),
                Paragraph(emp.full_name, cell_style_left),
                Paragraph(emp.employee_id, cell_style),
                Paragraph(str(dt), cell_style),
                Paragraph(lt_name, cell_style),
                Paragraph(remaining_str, cell_style),
                Paragraph(branch_name, cell_style_left),
            ])

        col_widths = [30, 130, 60, 70, 95, 75, 75]
        table = Table(data, colWidths=col_widths, repeatRows=1)
        table.setStyle(TableStyle([
            ('BACKGROUND',    (0, 0), (-1, 0), colors.HexColor('#F3F4F6')),
            ('BOTTOMPADDING', (0, 0), (-1, 0), 6),
            ('TOPPADDING',    (0, 0), (-1, 0), 6),
            ('ALIGN',         (0, 0), (-1, -1), 'CENTER'),
            ('VALIGN',        (0, 0), (-1, -1), 'MIDDLE'),
            ('BOTTOMPADDING', (0, 1), (-1, -1), 6),
            ('TOPPADDING',    (0, 1), (-1, -1), 6),
            ('LINEBELOW',     (0, 0), (-1, -1), 0.5, colors.HexColor('#E5E7EB')),
        ]))

        elements.append(table)
        elements.append(Spacer(1, 20))

        footer_style = ParagraphStyle(
            'FooterStyle',
            parent=styles['Normal'],
            fontName='Helvetica',
            fontSize=7,
            textColor=colors.HexColor('#9CA3AF'),
            alignment=1
        )
        elements.append(Paragraph('Signtech Track Attendance Management System', footer_style))

        doc.build(elements)
        return response


class AdminAddLeaveView(AdminRequiredMixin, ManageRecordsMixin, CreateView):
    required_permission = 'leave.add'
    action_type = 'add'
    template_name = 'admin_panel/reports/add_leave.html'
    success_url = '/admin-panel/reports/absent/'

    def get_form_class(self):
        from apps.leave.forms import AdminAddLeaveForm
        return AdminAddLeaveForm

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        from apps.leave.models import LeaveType
        context['employees'] = context['form'].fields['employee'].queryset.select_related('branch')
        context['leave_types'] = LeaveType.objects.all().order_by('name')
        return context

    def form_valid(self, form):
        form.instance.reviewed_by = self.request.user
        form.instance.reviewed_at = timezone.now()

        response = super().form_valid(form)

        messages.success(
            self.request,
            f"Leave record for {form.instance.employee.full_name} added successfully."
        )
        return response


class EmployeeKPIWidgetView(RoleRequiredMixin, View):
    required_permission = 'employees.view'
    action_type = 'view'

    def get(self, request):
        from apps.employees.models import Employee, Department, EmployeeStatus, WORKING_STATUSES
        from django.db.models import Count

        master_stats = {
            'total': Employee.objects.count(),
            'active': Employee.objects.filter(status__in=WORKING_STATUSES, is_suspended=False, is_trashed=False).count(),
            'probation': Employee.objects.filter(status=EmployeeStatus.PROBATION).count(),
            'notice': Employee.objects.filter(status=EmployeeStatus.NOTICE_PERIOD).count(),
        }
        dept_summary = Department.objects.annotate(emp_count=Count('employees')).filter(is_active=True)
        recent_joiners = Employee.objects.select_related('department', 'branch', 'designation').order_by('-created_at')[:5]

        return render(request, 'admin_panel/partials/employee_kpis.html', {
            'master_stats': master_stats,
            'dept_summary': dept_summary,
            'recent_joiners': recent_joiners,
        })


class GlobalSearchView(RoleRequiredMixin, View):
    required_permission = 'dashboard.view'
    action_type = 'view'

    def get(self, request):
        from apps.employees.models import Asset, AssetAssignment
        from apps.employees.scoping import get_scoped_employee_queryset as get_scoped_master_queryset
        from django.db.models import Q

        # Each kind of result needs its own view permission and stays inside the scope of that permission.
        user = request.user
        query = (request.GET.get('query') or request.GET.get('q') or '').strip()
        employee_results = []
        asset_results = []
        attendance_results = []
        expense_results = []
        leave_results = []

        if query:
            from django.db.models.functions import Concat
            from django.db.models import Value
            employees = get_scoped_master_queryset(user, 'employees.view', 'view')
            employee_results = employees.select_related(
                'branch', 'department', 'designation', 'reporting_manager', 'user'
            ).annotate(
                full_name_concat=Concat('first_name', Value(' '), 'last_name')
            ).filter(
                Q(first_name__icontains=query) |
                Q(last_name__icontains=query) |
                Q(full_name_concat__icontains=query) |
                Q(employee_number__icontains=query) |
                Q(personal_email__icontains=query) |
                Q(phone__icontains=query) |
                Q(department__name__icontains=query) |
                Q(designation__name__icontains=query) |
                Q(branch__name__icontains=query) |
                Q(status__icontains=query)
            )[:10]

            assets = Asset.objects.none()
            if permission_scope(user, 'employees.view') is not None:
                held_by_others = AssetAssignment.objects.filter(returned_date__isnull=True).exclude(employee__in=employees)
                assets = Asset.objects.exclude(pk__in=held_by_others.values('asset_id'))
            asset_results = assets.prefetch_related('assignments__employee').filter(
                Q(asset_tag__icontains=query) |
                Q(name__icontains=query) |
                Q(serial_number__icontains=query)
            )[:5]

            from apps.attendance.models import Attendance
            attendance_results = Attendance.objects.filter(
                employee__in=get_scoped_employee_queryset(user, 'attendance.view', 'view', include_inactive=True)
            ).select_related('employee', 'employee__branch').filter(
                Q(employee__full_name__icontains=query) |
                Q(note__icontains=query) |
                Q(site_address__icontains=query)
            ).order_by('-date', '-check_in_time')[:5]

            from apps.expense.views import get_scoped_expense_queryset
            expense_results = get_scoped_expense_queryset(user, 'expense.view', 'view').select_related('employee', 'project', 'category').filter(
                Q(description__icontains=query) |
                Q(employee__full_name__icontains=query) |
                Q(category__name__icontains=query)
            ).order_by('-requested_at')[:5]

            from apps.leave.models import LeaveRequest
            leave_results = LeaveRequest.objects.filter(
                employee__in=get_scoped_employee_queryset(user, 'leave.view', 'view', include_inactive=True)
            ).select_related('employee', 'leave_type').filter(
                Q(employee__full_name__icontains=query) |
                Q(reason__icontains=query) |
                Q(leave_type__name__icontains=query)
            ).order_by('-start_date')[:5]

        nav_results = []
        if query:
            from apps.accounts.search_service import GlobalSearchService
            try:
                raw_nav = GlobalSearchService.search(request.user, query)
                # Filter out operational data since admin_panel shows employees/attendance/expenses separately
                nav_results = [
                    item for item in raw_nav
                    if item.get('group') in ('Roles', 'Roles & Access', 'Permissions', 'Modules', 'Navigation', 'System', 'Operations', 'Account', 'Overview', 'Work', 'Administration')
                ][:10]
            except Exception as e:
                import logging
                logging.getLogger(__name__).warning("Error getting navigation results in admin_panel: %s", e)
                nav_results = []

        if request.headers.get('HX-Request'):
            return render(request, 'admin_panel/partials/global_search_results.html', {
                'query': query,
                'results': employee_results,
                'asset_results': asset_results,
                'attendance_results': attendance_results,
                'expense_results': expense_results,
                'leave_results': leave_results,
                'nav_results': nav_results,
            })

        return JsonResponse({
            'query': query,
            'nav_results': nav_results,
            'results': [
                {
                    'id': emp.pk,
                    'employee_number': emp.employee_number,
                    'name': emp.get_full_name(),
                    'department': emp.department.name if emp.department else '',
                    'designation': emp.designation.name if emp.designation else '',
                    'branch': emp.branch.name if emp.branch else '',
                    'status': emp.get_status_display(),
                    'url': f"/employees/master/{emp.pk}/"
                } for emp in employee_results
            ],
            'asset_results': [
                {
                    'id': ast.pk,
                    'tag': ast.asset_tag,
                    'name': ast.name,
                    'type': ast.get_asset_type_display(),
                } for ast in asset_results
            ],
            'attendance_results': [
                {
                    'id': att.pk,
                    'employee': att.employee.full_name,
                    'date': str(att.date),
                    'status': att.status,
                    'url': f"/admin-panel/attendance/{att.pk}/"
                } for att in attendance_results
            ],
            'expense_results': [
                {
                    'id': exp.pk,
                    'employee': exp.employee.full_name,
                    'amount': str(exp.amount),
                    'category': exp.get_category_display(),
                    'status': exp.get_status_display(),
                    'url': f"/expense/staff/{exp.pk}/"
                } for exp in expense_results
            ]
        })


from django.contrib.auth.mixins import LoginRequiredMixin
from apps.admin_panel.dashboard_services import (
    determine_user_role_variant,
    get_employee_dashboard_data,
    get_manager_dashboard_data,
    get_hr_dashboard_data,
    get_admin_dashboard_data,
)

class RoleBasedDashboardView(LoginRequiredMixin, TemplateView):
    required_permission = 'dashboard.view'
    action_type = 'view'
    ALLOWED_WIDGETS = {
        'attendance_analytics',
        'analytics_people_leave',
        'analytics_work',
        'analytics_finance',
        'admin_security',
        'hr_org_analytics',
        'hr_headcount',
        'hr_lifecycle',
        'hr_incomplete_profiles',
        'hr_doc_expiry',
        'manager_attendance',
        'manager_approvals',
        'employee_attendance',
        'employee_leaves',
        'employee_expenses',
        'employee_tasks',
    }

    def cached_analytics(self, analyse, variant):
        """The figures of one widget for this person and these filters. ``analyse`` checks the rights whenever they are counted anew."""
        from hashlib import sha1
        from .dashboard_cache import cached_dashboard_data
        filters = sha1('&'.join(sorted(f'{key}={value}' for key, values in self.request.GET.lists() if key not in ('widget', 'partial', '_')
                                       for value in values)).encode()).hexdigest()
        return cached_dashboard_data(self.request.user, f'{variant}-{analyse.__name__}',
                                     lambda: analyse(self.request.user, self.request.GET, role_variant=variant), extra=filters)

    def _resolve_variant(self, request):
        role_override = request.GET.get('role_view')
        if role_override in ('admin', 'hr', 'manager', 'employee') and request.user.is_superuser:
            return role_override
        return determine_user_role_variant(request.user)

    def get_template_names(self):
        variant = self._resolve_variant(self.request)

        if self.request.headers.get('HX-Request') and self.request.GET.get('partial') == 'true':
            if variant == 'admin':
                return ['dashboard/partials/admin_dashboard_content.html']
            elif variant == 'hr':
                return ['dashboard/partials/hr_dashboard_content.html']
            elif variant == 'manager':
                return ['dashboard/partials/manager_dashboard_content.html']
            else:
                return ['dashboard/partials/employee_dashboard_content.html']

        if variant == 'admin':
            return ['dashboard/admin_dashboard.html']
        elif variant == 'hr':
            return ['dashboard/hr_dashboard.html']
        elif variant == 'manager':
            return ['dashboard/manager_dashboard.html']
        else:
            return ['dashboard/employee_dashboard.html']

    def get(self, request, *args, **kwargs):
        widget = request.GET.get('widget')
        variant = self._resolve_variant(request)

        if widget:
            if widget not in self.ALLOWED_WIDGETS:
                return HttpResponse("Invalid widget", status=400)
            if request.headers.get('HX-Request'):
                template_path = f"dashboard/widgets/widget_{widget}.html"
                if widget == 'attendance_analytics':
                    from .analytics_service import get_attendance_analytics
                    context = {
                        'role_variant': variant,
                        'user_employee': getattr(request.user, 'employee_master', None),
                    }
                    context.update(self.cached_analytics(get_attendance_analytics, variant))
                    return render(request, template_path, context)
                if widget == 'analytics_people_leave':
                    from .analytics_service import get_people_leave_analytics
                    context = {
                        'role_variant': variant,
                        'user_employee': getattr(request.user, 'employee_master', None),
                    }
                    context.update(self.cached_analytics(get_people_leave_analytics, variant))
                    return render(request, template_path, context)
                if widget == 'analytics_work':
                    from .analytics_service import get_work_analytics
                    context = {
                        'role_variant': variant,
                        'user_employee': getattr(request.user, 'employee_master', None),
                    }
                    context.update(self.cached_analytics(get_work_analytics, variant))
                    return render(request, template_path, context)
                if widget == 'analytics_finance':
                    from .analytics_service import get_finance_analytics, has_finance_analytics_permission
                    if not has_finance_analytics_permission(request.user):
                        return HttpResponse("Forbidden", status=403)
                    context = {
                        'role_variant': variant,
                        'user_employee': getattr(request.user, 'employee_master', None),
                    }
                    context.update(self.cached_analytics(get_finance_analytics, variant))
                    return render(request, template_path, context)
                if widget == 'admin_security':
                    from apps.accounts.models import TrustedDevice, UserSession
                    context = {
                        'role_variant': variant,
                        'user_employee': getattr(request.user, 'employee_master', None),
                        'active_sessions_count': UserSession.objects.filter(is_active=True).count(),
                        'trusted_devices_count': TrustedDevice.objects.count(),
                    }
                    return render(request, template_path, context)
                context = self.get_context_data(skip_analytics=True, **kwargs)
                return render(request, template_path, context)

        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        skip_analytics = kwargs.pop('skip_analytics', False)
        context = super().get_context_data(**kwargs)
        variant = self._resolve_variant(self.request)

        context['role_variant'] = variant
        context['user_employee'] = getattr(self.request.user, 'employee_master', None)

        from .dashboard_cache import cached_dashboard_data
        user = self.request.user
        if variant == 'employee':
            context.update(get_employee_dashboard_data(user))  # check-in state must be live
        else:
            build = {
                'admin': lambda: get_admin_dashboard_data(user, request=self.request),
                'hr': lambda: get_hr_dashboard_data(user),
                'manager': lambda: get_manager_dashboard_data(user),
            }[variant]
            context.update(cached_dashboard_data(user, variant, build))

        if not skip_analytics and variant in ('admin', 'hr', 'manager'):
            from .analytics_service import get_attendance_analytics
            context.update(self.cached_analytics(get_attendance_analytics, variant))

        return context


# ==============================================================================
# Admin Leave & Attendance CRUD Views
# ==============================================================================
from django.views.generic import CreateView, UpdateView, View
from apps.accounts.mixins import AdminRequiredMixin
from apps.accounts.engine import PermissionEngine
from django.core.exceptions import PermissionDenied
from django.shortcuts import get_object_or_404, redirect
from django.http import HttpResponse
from django.utils import timezone
from apps.leave.models import LeaveRequest, LeaveBalance
from apps.attendance.models import Attendance
from apps.notifications.models import log_audit
from .forms import AdminLeaveBalanceForm, AdminAttendanceForm

class AdminLeaveRequestCreateView(AdminRequiredMixin, ManageRecordsMixin, CreateView):
    required_permission = 'leave.add'
    action_type = 'add'
    model = LeaveRequest
    template_name = 'admin_panel/leave/crud/create_modal.html'

    def get_form_class(self):
        from apps.leave.forms import AdminAddLeaveForm
        return AdminAddLeaveForm

    def form_valid(self, form):
        instance = form.save(commit=False)
        instance.reviewed_by = self.request.user
        instance.reviewed_at = timezone.now()
        instance.save()
        log_audit(
            actor=self.request.user,
            action='leave_request_create',
            target=instance,
            summary=f"Admin created LeaveRequest for {instance.employee.full_name}: {instance.start_date} to {instance.end_date} status {instance.status}",
            ip=get_trusted_client_ip(self.request) or None
        )
        if self.request.headers.get('HX-Request') == 'true':
            return hx(refresh=True, close_modal=True)
        return redirect('leave:admin_dashboard')


class AdminLeaveRequestUpdateView(AdminRequiredMixin, ManageRecordsMixin, UpdateView):
    required_permission = 'leave.edit'
    action_type = 'edit'
    model = LeaveRequest
    template_name = 'admin_panel/leave/crud/edit_modal.html'

    def get_form_class(self):
        from apps.leave.forms import AdminAddLeaveForm
        return AdminAddLeaveForm

    def form_valid(self, form):
        instance = form.save(commit=False)
        instance.reviewed_by = self.request.user
        instance.reviewed_at = timezone.now()
        instance.save()
        log_audit(
            actor=self.request.user,
            action='leave_request_edit',
            target=instance,
            summary=f"Admin updated LeaveRequest for {instance.employee.full_name}: {instance.start_date} to {instance.end_date} status {instance.status}",
            ip=get_trusted_client_ip(self.request) or None
        )
        if self.request.headers.get('HX-Request') == 'true':
            return hx(refresh=True, close_modal=True)
        return redirect('leave:admin_dashboard')


class AdminLeaveRequestDeleteView(AdminRequiredMixin, ManageRecordsMixin, View):
    required_permission = 'leave.delete'
    action_type = 'delete'

    def post(self, request, pk):
        instance = self.get_managed_object_or_403(LeaveRequest.objects.all(), pk)
        log_audit(
            actor=request.user,
            action='leave_request_delete',
            target=instance,
            summary=f"Admin deleted LeaveRequest for {instance.employee.full_name}: {instance.start_date} to {instance.end_date}",
            ip=get_trusted_client_ip(request) or None
        )
        instance.delete()
        if request.headers.get('HX-Request') == 'true':
            return hx(refresh=True, close_modal=True)
        return redirect('leave:admin_dashboard')


class AdminLeaveBalanceUpdateView(AdminRequiredMixin, ManageRecordsMixin, UpdateView):
    required_permission = 'leave.edit'
    action_type = 'edit'
    model = LeaveBalance
    template_name = 'admin_panel/leave/crud/balance_edit_modal.html'

    def get_form_class(self):
        return AdminLeaveBalanceForm

    def form_valid(self, form):
        instance = form.save()
        log_audit(
            actor=self.request.user,
            action='leave_balance_edit',
            target=instance,
            summary=f"Admin adjusted LeaveBalance for {instance.employee.full_name} ({instance.leave_type.name}): Total={instance.total_days}, Used={instance.used_days}",
            ip=get_trusted_client_ip(self.request) or None
        )
        if self.request.headers.get('HX-Request') == 'true':
            return hx(refresh=True, close_modal=True)
        return redirect('leave:admin_balances')


class AdminAttendanceCreateView(AdminRequiredMixin, ManageRecordsMixin, CreateView):
    required_permission = 'attendance.add'
    action_type = 'add'
    model = Attendance
    template_name = 'admin_panel/attendance/crud/create_modal.html'

    def get_form_class(self):
        return AdminAttendanceForm

    def form_valid(self, form):
        from apps.attendance.models import AttendanceAuditLog
        from apps.attendance.services import recalculate_session

        instance = form.save(commit=False)
        if not instance.attendance_type:
            instance.attendance_type = 'check_in'
        recalculate_session(instance)
        instance.save()

        AttendanceAuditLog.objects.create(
            attendance=instance,
            action='admin_create',
            old_check_in_time=None,
            old_check_out_time=None,
            old_status='',
            new_check_in_time=instance.check_in_time,
            new_check_out_time=instance.check_out_time,
            new_status=instance.status,
            reason=f"Admin created Attendance #{instance.pk}",
            changed_by=self.request.user,
        )

        log_audit(
            actor=self.request.user,
            action='attendance_create',
            target=instance,
            summary=f"Admin created Attendance for {instance.employee.full_name} on {instance.date}",
            ip=get_trusted_client_ip(self.request) or None
        )
        if self.request.headers.get('HX-Request') == 'true':
            response = HttpResponse()
            response['HX-Refresh'] = 'true'
            return response
        return redirect('admin_panel:attendance_list')

    def form_invalid(self, form):
        if self.request.headers.get('HX-Request') == 'true':
            return self.render_to_response(self.get_context_data(form=form), status=422)
        return super().form_invalid(form)


class AdminAttendanceUpdateView(AdminRequiredMixin, ManageRecordsMixin, UpdateView):
    required_permission = 'attendance.edit'
    action_type = 'edit'
    model = Attendance
    template_name = 'admin_panel/attendance/crud/edit_modal.html'

    def get_form_class(self):
        return AdminAttendanceForm

    def form_valid(self, form):
        from apps.attendance.models import AttendanceAuditLog
        from apps.attendance.services import recalculate_session

        old_obj = Attendance.objects.get(pk=self.object.pk)
        old_ci = old_obj.check_in_time
        old_co = old_obj.check_out_time
        old_status = old_obj.status

        instance = form.save(commit=False)
        recalculate_session(instance)
        instance.needs_time_review = False
        instance.save()

        AttendanceAuditLog.objects.create(
            attendance=instance,
            action='admin_edit',
            old_check_in_time=old_ci,
            old_check_out_time=old_co,
            old_status=old_status,
            new_check_in_time=instance.check_in_time,
            new_check_out_time=instance.check_out_time,
            new_status=instance.status,
            reason=f"Admin updated Attendance #{instance.pk}",
            changed_by=self.request.user,
        )

        log_audit(
            actor=self.request.user,
            action='attendance_edit',
            target=instance,
            summary=f"Admin updated Attendance for {instance.employee.full_name} on {instance.date}",
            ip=get_trusted_client_ip(self.request) or None
        )
        if self.request.headers.get('HX-Request') == 'true':
            response = HttpResponse()
            response['HX-Refresh'] = 'true'
            return response
        return redirect('admin_panel:attendance_list')

    def form_invalid(self, form):
        if self.request.headers.get('HX-Request') == 'true':
            return self.render_to_response(self.get_context_data(form=form), status=422)
        return super().form_invalid(form)


class ApproveTimeCheckView(AdminRequiredMixin, ManageRecordsMixin, View):
    required_permission = 'attendance.edit'
    action_type = 'edit'

    def post(self, request, pk):
        from apps.attendance.models import AttendanceActivityLog, AttendanceAuditLog

        attendance = self.get_managed_object_or_403(Attendance.objects.all(), pk)
        attendance.needs_time_review = False
        attendance.save(update_fields=['needs_time_review'])

        AttendanceAuditLog.objects.create(
            attendance=attendance,
            action='time_check_approved',
            old_check_in_time=attendance.check_in_time,
            old_check_out_time=attendance.check_out_time,
            old_status=attendance.status,
            new_check_in_time=attendance.check_in_time,
            new_check_out_time=attendance.check_out_time,
            new_status=attendance.status,
            reason=f"HR approved Time Check flag for Attendance #{attendance.pk}",
            changed_by=request.user,
        )
        AttendanceActivityLog.objects.create(
            employee=attendance.employee,
            action='time_check_approved',
            description=f"Time Check approved by HR for {attendance.date.strftime('%d/%m/%Y')}",
        )
        log_audit(
            actor=request.user,
            action='attendance_time_check_approved',
            target=attendance,
            summary=f"Approved Time Check for {attendance.employee.full_name} on {attendance.date}",
            ip=get_trusted_client_ip(request) or None,
        )
        if request.headers.get('HX-Request') == 'true':
            response = HttpResponse()
            response['HX-Refresh'] = 'true'
            return response
        return redirect(came_from(request) or 'admin_panel:reports_daily')


class AdminAttendanceDeleteView(AdminRequiredMixin, ManageRecordsMixin, View):
    required_permission = 'attendance.delete'
    action_type = 'delete'

    def post(self, request, pk):
        instance = self.get_managed_object_or_403(Attendance.objects.all(), pk)
        log_audit(
            actor=request.user,
            action='attendance_delete',
            target=instance,
            summary=f"Admin deleted Attendance for {instance.employee.full_name} on {instance.date}",
            ip=get_trusted_client_ip(request) or None
        )
        instance.delete()
        if request.headers.get('HX-Request') == 'true':
            return hx(refresh=True, close_modal=True)
        return redirect('admin_panel:attendance_list')


class AIPanelView(LoginRequiredMixin, TemplateView):
    """Chat window of the assistant, fetched when somebody opens it."""
    template_name = 'partials/ai_panel.html'

    def get_context_data(self, **kwargs):
        from apps.crm.scoping import can
        from .ai_service import GeminiClientService
        return super().get_context_data(provider=GeminiClientService.active_provider(), sees_crm=can(self.request.user, 'crm.view'), **kwargs)


class AIWorkspaceView(RoleRequiredMixin, TemplateView):
    required_permission = 'dashboard.view'
    action_type = 'view'
    """
    AI Workspace view for AI submodules.
    Fully responsive Cotton template with zero raw controls and zero inline styles.
    """
    template_name = 'admin_panel/ai_workspace.html'
    SECTIONS = {
        'attendance-insights': ('attendance', 'leave'), 'project-insights': ('projects_and_tasks',), 'payroll-insights': ('payroll', 'expenses'),
        'smart-reports': None, 'assistant': ()}
    QUESTIONS = {
        'assistant': ('Who is on leave today?', 'Today attendance summary', 'Which tasks are open?'),
        'attendance-insights': ('How many people were late today?', 'Who is on leave today?'),
        'project-insights': ('How many tasks are open?', 'Which projects are active?'),
        'payroll-insights': ('How much are pending expenses?', 'What is the status of payroll?')}

    def figures(self, submodule):
        """The real data behind the assistant, as label and value."""
        from apps.tenants.app_settings import get_setting
        from .ai_service import GeminiClientService, OperationalContextService, resolve_user_role
        wanted = self.SECTIONS.get(submodule, ())
        groups = []
        if wanted != ():
            data = OperationalContextService.get_scoped_context(self.request.user, resolve_user_role(self.request.user), wanted)
            for name, section in data.items():
                if isinstance(section, dict) and (wanted is None or name in wanted):
                    facts = [(key.replace('_', ' ').capitalize(), self.readable(value)) for key, value in section.items() if value not in (None, '', [], {})]
                    if facts:
                        groups.append((name.replace('_', ' ').capitalize(), facts))
        else:
            groups.append(('What you can ask about', [
                ('Attendance', 'who came, who was late'), ('Leave', 'balances and who is away'), ('Projects', 'open and late tasks'),
                ('Customers', 'leads, follow-ups and deals'), ('Expenses', 'pending claims'), ('Schedule', 'events and holidays')]))
        return {'fact_groups': groups, 'questions': self.QUESTIONS.get(submodule, ()), 'provider': GeminiClientService.active_provider(),
                'masks_contacts': get_setting('crm.ai_mask_contacts')}

    @classmethod
    def readable(cls, value):
        if isinstance(value, bool):
            return 'Yes' if value else 'No'
        if isinstance(value, dict):
            return ', '.join(f"{str(key).replace('_', ' ')} {cls.readable(item)}" for key, item in value.items() if item not in (None, '', [], {}))
        if isinstance(value, (list, tuple)):
            return '; '.join(cls.readable(item) for item in value[:8])
        return value


    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        submodule = self.kwargs.get('submodule', 'assistant')
        titles = {
            'assistant': 'AI Assistant',
            'attendance-insights': 'Attendance Insights',
            'project-insights': 'Project Insights',
            'payroll-insights': 'HR & Payroll Insights',
            'smart-reports': 'Smart Reports',
            'settings': 'AI Settings',
        }
        descriptions = {
            'assistant': 'Ask about your company in English, Bangla or Hindi.',
            'attendance-insights': 'Attendance and leave of the last 30 days.',
            'project-insights': 'Projects and tasks as they stand now.',
            'payroll-insights': 'Payroll and expenses you may see.',
            'smart-reports': 'All figures the assistant works with.',
            'settings': 'Configure AI behavior, custom instructions, primary model, and fallback API keys.',
        }
        context['submodule_key'] = submodule
        context['page_title'] = titles.get(submodule, 'AI Intelligence Workspace')
        context['submodule_title'] = titles.get(submodule, 'AI Workspace')
        context['submodule_description'] = descriptions.get(submodule, '')

        if submodule != 'settings':
            context.update(self.figures(submodule))

        # If on settings submodule, provide active AISetting data
        if submodule == 'settings':
            if not has_perm_cached(self.request.user, 'settings.view') and not has_perm_cached(self.request.user, 'settings.edit'):
                raise PermissionDenied
            from .models import AISetting
            ai_setting = AISetting.get_settings()
            context['ai_setting'] = ai_setting
            context['provider_choices'] = AISetting.PROVIDER_CHOICES
            # Keys stay on the server; key_ref tells the save view which stored key to keep.
            context['fallback_configs_json'] = json.dumps([
                {
                    'provider': fb.get('provider', ''), 'model': fb.get('model', ''), 'label': fb.get('label', ''),
                    'is_active': bool(fb.get('is_active', True)), 'api_key': '', 'key_ref': index,
                }
                for index, fb in enumerate(ai_setting.fallback_configs or [])
            ])

        return context


class AISettingsSaveView(RoleRequiredMixin, View):
    required_permission = 'settings.edit'
    action_type = 'edit'
    """
    Saves AI behavior configuration (system instructions, temperature, tokens, context toggle)
    and primary + multiple fallback API keys.
    """

    def post(self, request, *args, **kwargs):
        import json
        from .models import AISetting
        from apps.audit.models import AuditEvent

        ai_setting = AISetting.get_settings()

        # Update behavior
        system_prompt = request.POST.get('system_prompt', '').strip()
        if system_prompt:
            ai_setting.system_prompt = system_prompt

        temperature_val = request.POST.get('temperature', '').strip()
        if temperature_val:
            try:
                ai_setting.temperature = max(0.0, min(1.0, float(temperature_val)))
            except ValueError:
                pass

        max_tokens_val = request.POST.get('max_tokens', '').strip()
        if max_tokens_val:
            try:
                ai_setting.max_tokens = max(100, min(4096, int(max_tokens_val)))
            except ValueError:
                pass

        ai_setting.include_operational_context = (request.POST.get('include_operational_context') == 'on' or request.POST.get('include_operational_context') == 'true')

        # Update primary provider
        primary_provider = request.POST.get('primary_provider', 'gemini').strip()
        if primary_provider:
            ai_setting.primary_provider = primary_provider

        primary_model = request.POST.get('primary_model', '').strip()
        if primary_model:
            ai_setting.primary_model = primary_model

        primary_api_key = request.POST.get('primary_api_key', '').strip()
        # Only overwrite key if user provided a non-masked value
        if primary_api_key and not primary_api_key.startswith('••••'):
            ai_setting.primary_api_key = primary_api_key

        # Process fallback configs
        fallback_json = request.POST.get('fallback_configs_json', '').strip()
        if fallback_json:
            try:
                parsed_fallbacks = json.loads(fallback_json)
                if isinstance(parsed_fallbacks, list):
                    clean_fallbacks = []
                    stored = ai_setting.fallback_configs or []
                    for idx, fb in enumerate(parsed_fallbacks):
                        fb_key = str(fb.get('api_key') or '').strip()
                        key_ref = fb.get('key_ref')
                        if not fb_key and isinstance(key_ref, int) and 0 <= key_ref < len(stored):
                            # Keep the stored key only for the provider it was issued for.
                            if stored[key_ref].get('provider') == fb.get('provider'):
                                fb_key = stored[key_ref].get('api_key', '')

                        clean_fallbacks.append({
                            'provider': fb.get('provider', 'groq'),
                            'model': fb.get('model', ''),
                            'api_key': fb_key,
                            'label': fb.get('label', f"Fallback #{idx + 1}"),
                            'is_active': fb.get('is_active', True)
                        })
                    ai_setting.fallback_configs = clean_fallbacks
            except Exception as e:
                logger.warning(f"Error parsing fallback configs JSON: {e}")

        ai_setting.updated_by = request.user
        ai_setting.save()

        # Audit event
        try:
            AuditEvent.objects.create(
                actor_user=request.user,
                actor_role='admin',
                module='ai_settings',
                object_type='ai_configuration',
                object_id=str(ai_setting.id),
                object_label='AI Settings Updated',
                action='update',
                after_data={
                    'primary_provider': ai_setting.primary_provider,
                    'fallback_count': len(ai_setting.fallback_configs),
                    'include_operational_context': ai_setting.include_operational_context,
                }
            )
        except Exception:
            pass

        messages.success(request, "AI configuration & fallback API keys saved successfully.")
        return redirect('admin_panel:ai_settings')


class AIChatbotResponseView(RoleRequiredMixin, View):
    required_permission = 'dashboard.view'
    action_type = 'view'
    """
    Production-grade AI endpoint for the FieldTrack Assistant.
    - Connects via FieldTrackAIService with automatic multi-provider fallback
    - Allowlisted, read-only ORM operational data extraction
    - Strict RBAC: admin (company aggregates), manager (branch/team), staff/employee (self only)
    - Prompt injection defense & confidentiality protection
    - Rate-limited, bounded retries, timeout, truthful errors
    - Renders via safe Cotton partial (cotton/ai-chat-response.html) with CSRF protection
    """

    def post(self, request, *args, **kwargs):
        from .ai_service import FieldTrackAIService

        user_message = request.POST.get('message', '').strip()
        if not user_message:
            return render(request, 'cotton/ai-chat-response.html', {
                'user_message': '',
                'ai_message': 'Please enter a message to begin inquiry.',
                'is_error': True,
                'error_type': 'Input Required',
                'provider_info': 'Validation',
            })

        # Query FieldTrack AI with scoped operational context & fallback chain
        from .ai_service import GeminiClientService
        ai_reply, is_error, error_type, provider_info = GeminiClientService.query_ai(request.user, user_message)

        return render(request, 'cotton/ai-chat-response.html', {
            'user_message': user_message,
            'ai_message': ai_reply,
            'is_error': is_error,
            'error_type': error_type,
            'provider_info': provider_info,
        })


# Backward-compatibility alias for URL patterns

from apps.tenants.views import CompanyConfigurationView
